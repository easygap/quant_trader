"""
바스켓 포트폴리오 리밸런싱 모듈

fintics의 BasketRebalanceTask 개념을 차용하여 Python으로 구현.
- 종목별 목표 비중과 실제 비중의 드리프트를 계산
- 드리프트 기반(threshold) 또는 주기 기반(weekly/monthly) 리밸런싱 트리거
- 신호 가중 모드: 전략 점수에 따라 목표 비중을 동적 조정
- 리밸런싱 주문 생성 (매수/매도 목록)
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import yaml
from loguru import logger

_KST = ZoneInfo("Asia/Seoul")
# 추세 필터 지수 → 그 지수를 따라가는 ETF(지수 자료가 멈췄을 때 대신 쓴다)
_INDEX_PROXY = {"KS200": "069500"}


def _is_protective_exit(reason: str) -> bool:
    """손실 방어 청산(손절·트레일링)인가. 익절은 여기에 들지 않는다."""
    text = str(reason or "").upper()
    return "RISK_EXIT" in text and ("STOP_LOSS" in text or "TRAILING_STOP" in text)

from config.config_loader import Config
from core.basket_risk import (
    RISK_EXIT_TAG,
    basket_risk_levels,
    evaluate_basket_stops,
    skips_earnings_filter,
    symbols_in_reentry_cooldown,
)
from core.portfolio_manager import PortfolioManager
from core.data_collector import DataCollector
from core.krx_session import krx_session_hours
from database.repositories import get_all_positions


def rebalance_live_strategy_id(basket_name: str) -> str:
    """live rebalance의 gate/account/order tag를 묶는 승인 단위."""
    return f"basket_rebalance:{basket_name}"


def check_basket_account_isolation(basket_names, config, mode: str) -> list[str]:
    """여러 enabled 바스켓이 같은 계좌(자본 풀)를 공유하는지 검사한다. fail-closed.

    각 BasketRebalancer는 자기 목표 비중을 '총자산 × stock_fraction'에 독립적으로
    배분한다. 두 바스켓이 같은 자본(계좌)을 공유하면 예컨대 80% + 80% = 160%를
    배분하려 들어 과배분·상호 간섭이 생긴다.

    paper: 바스켓별 가상 계정 키(basket_rebalance:<name>)로 DB가 격리되고 각자
    initial_capital 기준으로 독립 집계되므로 자연 격리 — 통과.
    live: 같은 KIS 실계좌(잔고)를 공유하면 차단. 다중 바스켓 live 운영은
    kis_api.accounts에 basket_rebalance:<name>별 계좌를 분리 지정해야 한다.

    반환: 이슈 문자열 리스트 (빈 리스트 = 통과).
    """
    names = list(basket_names or [])
    if len(names) <= 1 or str(mode).lower() != "live":
        return []

    by_account: dict[str, list[str]] = {}
    for name in names:
        try:
            acct = config.get_account_no(rebalance_live_strategy_id(name)) or "(기본 계좌)"
        except Exception as exc:
            return [f"'{name}'에 쓸 계좌번호를 찾지 못했습니다: {exc}"]
        by_account.setdefault(acct, []).append(name)

    return [
        f"{', '.join(ns)}의 실계좌가 '{acct}'로 같습니다. 이대로 실행하면 같은 돈으로 두 번 사게 되니 "
        "kis_api.accounts에 계좌를 따로 지정하세요."
        for acct, ns in by_account.items()
        if len(ns) > 1
    ]


class RebalanceOrder:
    """리밸런싱 개별 주문 정보."""

    def __init__(self, symbol: str, action: str, quantity: int, price: float, reason: str = ""):
        self.symbol = symbol
        self.action = action        # BUY / SELL
        self.quantity = quantity
        self.price = price
        self.reason = reason
        # Capture when this plan chose its price; never reconstruct from old trades.
        self.decision_price = price
        self.decision_at = datetime.now(_KST).isoformat()

    def __repr__(self):
        return f"<RebalanceOrder({self.symbol} {self.action} {self.quantity}주 @{self.price:,.0f} | {self.reason})>"


class BasketRebalancer:
    """
    바스켓 포트폴리오 리밸런서.

    사용법:
        rebalancer = BasketRebalancer(basket_name="kr_blue_chip")
        orders = rebalancer.plan_rebalance()
        result = rebalancer.execute(orders)
    """

    def __init__(
        self,
        basket_name: str,
        config: Config = None,
        account_key: str = "",
        execution_strategy: str = "",
    ):
        self.config = config or Config.get()
        # 계정·귀속 키 기본값: paper/live 공통으로 바스켓 전용 키(basket_rebalance:<name>).
        # 기본 계정("")은 전 계정 합산 뷰라서 다른 전략의 paper 거래 한 건에도 NAV·드리프트·
        # 평가가 오염되고, 이름 없는 strategy("basket_rebalance")로는 어느 바스켓의 트랙레코드
        # 인지 귀속이 불가능하다(다른 바스켓 기록으로 승격되는 구멍). 키로 격리·귀속한다.
        default_key = rebalance_live_strategy_id(basket_name)
        self.account_key = account_key or default_key
        self.execution_strategy = execution_strategy or default_key
        self.basket_name = basket_name

        baskets_cfg = self._load_baskets_config()
        if basket_name not in baskets_cfg:
            available = ", ".join(baskets_cfg.keys())
            raise ValueError(f"바스켓 '{basket_name}' 없음. 사용 가능: {available}")

        self.basket = baskets_cfg[basket_name]
        self.holdings: dict[str, float] = self.basket.get("holdings", {})
        self.rebalance_cfg = self.basket.get("rebalance", {})

        # 바스켓별 자본: baskets.yaml의 initial_capital이 있으면 이 바스켓 계정의
        # 초기 자본으로 사용(전역 risk_params 값 대신). 고가 종목 슬롯(1주 가격 >
        # 목표 거래금액)을 채우려면 자본 규모가 설계의 일부여야 한다 — 운영자 레버.
        basket_capital = self.basket.get("initial_capital")
        # self.account_key(기본 키 적용 후)를 전달한다 — 원시 파라미터(account_key)를
        # 그대로 넘기면 인자 생략 시 portfolio_mgr가 ''(전 계정 합산 뷰)를 보게 되는
        # 잠재 버그(호출부들이 항상 명시 전달해 와서 가려져 있었다).
        self.portfolio_mgr = PortfolioManager(
            self.config,
            account_key=self.account_key,
            initial_capital=float(basket_capital) if basket_capital is not None else None,
        )
        self.data_collector = DataCollector(self.config)

        self._risk_params = self.config.risk_params
        # target_stock_weight: 바스켓이 명시하는 주식 목표 비중(총자산 대비). 나머지는 현금으로
        # 보유한다. 미지정(None)이면 기존 동작(min_cash_ratio만 현금 유보)을 유지한다.
        # 정적 자산배분(docs/STATIC_ALLOCATION.md) 결론을 실행 기능으로 구현: 예) 0.5면 주식 50%
        # 보유 + 50% 현금 → 낙폭을 절반으로 줄인다. min_cash_ratio가 더 큰 현금을 요구하면 그쪽을
        # 따르되, 하한 자체는 바스켓별 오버라이드 가능(effective_stock_fraction 참고).
        tsw = self.basket.get("target_stock_weight")
        self._target_stock_weight = float(tsw) if tsw is not None else None

        # 리스크 오버레이(추세 필터·낙폭 제어·변동성 목표): 설계 주식 비중에 곱할 배수.
        # 판단은 인스턴스당 한 번만 계산해 plan→execute 한 사이클 안에서 같은 값을 쓴다.
        from core.risk_overlays import parse_overlay_config
        self._overlay_cfg = parse_overlay_config(self.basket)
        self._overlay_decision = None

        logger.info(
            "BasketRebalancer 초기화: {} ({}종목, trigger={}, target_stock_weight={}, overlays={})",
            basket_name, len(self.holdings), self.rebalance_cfg.get("trigger", "drift"),
            self._target_stock_weight if self._target_stock_weight is not None else "기본",
            "on" if self._overlay_cfg.any_enabled else "off",
        )

    def base_stock_fraction(self) -> float:
        """설계 주식 비중(오버레이 적용 전) — 규칙은 effective_stock_fraction 한 곳에만 둔다
        (리밸런서·평가·헬스가 각자 계산하면 '설계 비중'이 서로 어긋난다)."""
        from core.basket_deploy import effective_stock_fraction
        return effective_stock_fraction(self.basket, self._risk_params)

    def _stock_fraction(self) -> float:
        """총자산 중 주식에 배정할 비중 = 설계 비중 × 리스크 오버레이 배수.

        오버레이는 설계를 대체하지 않고 위임한다(설계 60% × 배수 0.5 = 목표 30%).
        배치 진단·트리거·주문 계획이 전부 이 값을 쓰므로, 오버레이가 비중을 줄인 날
        '현금 래칫' 감시가 설계 비중을 향해 되사는 일은 생기지 않는다.
        """
        from core.risk_overlays import overlay_target_weights
        return sum(overlay_target_weights(
            self.holdings, self.base_stock_fraction(), self._overlay_scale(),
            (self.basket.get("overlays") or {}).get("defensive_symbol"),
        ).values())

    def _has_drawdown_rule(self) -> bool:
        """계좌 낙폭·일일 손실 매수 차단을 이 바스켓의 규칙에 맡기는지.

        자기 낙폭 규칙(overlays.drawdown_guard)을 켰거나, risk.account_drawdown_guard:
        delegate로 '선언 비중까지만 되산다'고 정한 바스켓이다. 판단 규칙은
        core.basket_risk.delegates_account_drawdown_guard 한 곳에 둔다(평가·화면도 같은 함수).
        """
        from core.basket_risk import delegates_account_drawdown_guard

        return delegates_account_drawdown_guard(getattr(self, "basket", None) or {})

    def _overlay_scale(self) -> float:
        decision = self.overlay_decision()
        return float(decision.scale) if decision is not None else 1.0

    def overlay_decision(self):
        """오버레이 판단(인스턴스당 1회 계산·캐시). 켜진 오버레이가 없으면 None.

        - 추세 필터: 지수 종가는 전일까지만 쓴다(장중 미확정 봉 제외).
        - 낙폭 제어·변동성 목표: 이 바스켓 계정의 NAV 스냅샷(시간가중 누적수익률)으로 잰다.
        - 데이터가 없으면 직전 상태를 유지하고 data_issues에 남긴다(헬스가 표면화).
        - 판단은 상태 파일로 이어져 다음 실행의 히스테리시스 입력이 된다.
        """
        from core.risk_overlays import compute_decision, load_overlay_state, parse_overlay_config, save_overlay_state

        # __init__을 거치지 않고 만든 인스턴스(일부 테스트의 object.__new__ 경로)도 설정에서 복원한다.
        if getattr(self, "_overlay_cfg", None) is None:
            self._overlay_cfg = parse_overlay_config(getattr(self, "basket", None) or {})
            self._overlay_decision = None
        if not self._overlay_cfg.any_enabled:
            return None
        evaluation_date = datetime.now(_KST).date()
        if (getattr(self, "_overlay_decision", None) is not None
                and getattr(self, "_overlay_evaluation_date", None) == evaluation_date):
            return self._overlay_decision

        self._overlay_input_issues = []
        self._overlay_source_dates = {}
        prev = load_overlay_state(self.basket_name, mode=self._ledger_mode())
        index_closes = None
        if self._overlay_cfg.trend.enabled:
            index_closes = self._fetch_index_closes(
                self._overlay_cfg.trend.index_symbol, self._overlay_cfg.trend.ma_days,
            )
        cumulative = None
        daily = None
        self._overlay_peak_eligible = None
        if self._overlay_cfg.drawdown.enabled or self._overlay_cfg.volatility.enabled:
            cumulative, daily = self._nav_series_for_overlay()
        decision = compute_decision(
            self._overlay_cfg,
            index_closes=index_closes,
            cumulative_returns_pct=cumulative,
            daily_returns=daily,
            prev_state=prev,
            peak_eligible=getattr(self, "_overlay_peak_eligible", None),
        )
        decision.data_issues.extend(self._overlay_input_issues)
        decision.source_dates = dict(self._overlay_source_dates)
        try:
            save_overlay_state(self.basket_name, decision, mode=self._ledger_mode())
        except OSError as exc:
            logger.warning("바스켓 '{}' 오버레이 상태 저장 실패: {}", self.basket_name, exc)
        # Source dates advance every session; that alone is not a new incident.
        import re
        def issue_key(issues):
            return sorted(re.sub(r"\d{4}-\d{2}-\d{2}", "<date>", str(i)) for i in issues)
        previous_issues = (prev or {}).get("data_issues") or []
        issue_changed = issue_key(previous_issues) != issue_key(decision.data_issues)
        if decision.data_issues:
            logger.warning("바스켓 '{}' 오버레이 데이터 문제: {}", self.basket_name, "; ".join(decision.data_issues))
            # 로그만으로는 헬스·주간 리포트가 못 센다(9/17 이후 추세 필터 동결이 로그에만
            # 남아 있었다). 원인 변경·발생·복구 때만 이벤트를 남긴다.
            try:
                from core.cycle_observability import record_cycle_event

                if issue_changed:
                    record_cycle_event(
                        "OVERLAY_DATA_ISSUE",
                        f"{self.basket_name}: 비중 판단에 쓸 데이터 문제. " + "; ".join(decision.data_issues),
                        severity="warning",
                        strategy=getattr(self, "account_key", None) or None,
                        mode=self._ledger_mode(),
                    )
            except Exception as exc:
                logger.warning("오버레이 데이터 문제 이벤트 기록 실패: {}", exc)
        elif previous_issues:
            from core.cycle_observability import record_cycle_event
            record_cycle_event("OVERLAY_DATA_RECOVERED", f"{self.basket_name}: 비중 판단에 쓸 데이터가 다시 들어옴",
                               strategy=self.account_key, mode=self._ledger_mode())
        if decision.reasons:
            logger.info("바스켓 '{}' 리스크 오버레이 발동: {} (배수 {})", self.basket_name, " · ".join(decision.reasons), decision.scale)
        else:
            logger.info("바스켓 '{}' 리스크 오버레이 계산 완료 (배수 {})", self.basket_name, decision.scale)
        self._overlay_decision = decision
        self._overlay_evaluation_date = evaluation_date
        return decision

    def _overlay_previous_session(self):
        """한국 거래일 기준 직전 완료 일봉. 주말·설정된 휴장일은 건너뛴다."""
        from core.trading_hours import TradingHours

        calendar = TradingHours(self.config)
        day = datetime.now(_KST) - timedelta(days=1)
        for _ in range(31):
            if calendar.is_trading_day(day):
                return day.date()
            day -= timedelta(days=1)
        raise ValueError("직전 거래일을 확인할 수 없습니다")

    def _overlay_data_issue(self, message: str):
        if not hasattr(self, "_overlay_input_issues"):
            self._overlay_input_issues = []
        self._overlay_input_issues.append(message)

    def _overlay_dated_frame(self, frame, source: str):
        """날짜 오류·중복·오래된 자료는 버림 없이 전체 입력을 보류한다."""
        import pandas as pd

        try:
            values = frame["date"] if "date" in frame.columns else frame.index
            if "date" not in frame.columns and not isinstance(frame.index, pd.DatetimeIndex):
                raise ValueError("날짜 열 없음")
            dates = pd.to_datetime(values, errors="coerce")
            parsed = [
                (value.tz_convert(_KST) if value.tzinfo is not None else value).date()
                if not pd.isna(value) else None
                for value in dates
            ]
            if any(value is None for value in parsed):
                raise ValueError("날짜를 읽지 못한 행 있음")
            today = datetime.now(_KST).date()
            keep = [value < today for value in parsed]
            result = frame.loc[keep].copy()
            result["_overlay_date"] = [value for value in parsed if value < today]
            result = result.sort_values("_overlay_date")
            if result["_overlay_date"].duplicated().any():
                raise ValueError("같은 날짜의 기록이 둘 이상 있음")
            expected = self._overlay_previous_session()
            latest = result["_overlay_date"].iloc[-1] if not result.empty else None
            if not hasattr(self, "_overlay_source_dates"):
                self._overlay_source_dates = {}
            self._overlay_source_dates[source] = str(latest) if latest else None
            if latest != expected:
                raise ValueError(f"마지막 기록 {latest or '없음'}, {expected} 기록이 필요함")
            return result
        except (ValueError, TypeError, OverflowError) as exc:
            self._overlay_data_issue(f"{source}: {exc}. 확인할 때까지 비중을 늘리지 않음")
            return None

    def _fetch_index_closes(self, symbol: str, ma_days: int) -> list[float] | None:
        """추세 판단용 지수 종가(오래된 순). 오늘 날짜 봉은 제외 — 전일까지의 정보만."""
        start, end = self._recent_range(int(ma_days * 1.7) + 30)
        try:
            df = self.data_collector.fetch_korean_stock(symbol, start, end)
        except Exception as exc:
            logger.warning("오버레이 지수 조회 실패 {}: {}", symbol, exc)
            return None
        frame = None
        if df is not None and not df.empty and "close" in df.columns:
            frame = self._overlay_dated_frame(df, "지수 종가")
        if frame is None:
            frame = self._index_proxy_frame(symbol, start, end)
        if frame is None:
            return None
        # 누락 봉을 삭제하면 이동평균 창이 과거로 밀려 잘못 복귀할 수 있다.
        try:
            closes = [float(c) if c is not None else float("nan") for c in frame["close"].tolist()]
        except (TypeError, ValueError):
            return None
        return closes or None

    def _index_proxy_frame(self, symbol: str, start, end):
        """지수 자료가 없거나 늦을 때 그 지수를 추종하는 ETF 종가로 대신 판단한다.

        2026-09-17 이후 FDR의 KS200 자료가 멈춰 kr_pocket 추세 필터가 '직전 상태
        유지'로 동결됐다. 추종 ETF(069500)는 같은 날에도 정상이었다. ETF 가격은 분배락
        날 조금 내려가 이동평균 대비 위치가 약간 보수적으로(아래쪽으로) 잡힐 수 있다.
        ETF로 대신 봤다는 사실은 data_issues와 source_dates에 남긴다 — 지수 자료가 다시
        들어오는지는 따로 확인할 것.
        """
        proxy = _INDEX_PROXY.get(str(symbol).upper())
        if not proxy:
            return None
        try:
            pdf = self.data_collector.fetch_korean_stock(proxy, start, end)
        except Exception as exc:
            logger.warning("지수 대신 쓸 {} 조회 실패: {}", proxy, exc)
            return None
        if pdf is None or pdf.empty or "close" not in pdf.columns:
            return None
        issues_before = len(getattr(self, "_overlay_input_issues", []) or [])
        frame = self._overlay_dated_frame(pdf, f"{proxy} 종가(지수 대신)")
        if frame is None:
            return None
        # ETF로 판단할 수 있게 됐으니 '비중 확대 보류' 문구는 빼고 대신 썼다는 사실만 남긴다
        issues = getattr(self, "_overlay_input_issues", []) or []
        self._overlay_input_issues = [
            i for i in issues[:issues_before] if not i.startswith("지수 종가:")
        ]
        self._overlay_data_issue(
            f"{symbol} 지수가 늦게 들어와 {proxy} 종가로 추세를 판단함. 지수가 다시 들어오는지 확인 필요"
        )
        logger.warning("바스켓 '{}' 추세 필터: {} 대신 {} 종가 사용", self.basket_name, symbol, proxy)
        return frame

    def _nav_series_for_overlay(self) -> tuple[list[float] | None, list[float] | None]:
        """이 바스켓 계정의 시간가중 누적수익률(%)과 일간 수익률."""
        try:
            from database.repositories import get_portfolio_snapshots
            snaps = get_portfolio_snapshots(
                days=3650, account_key=self.account_key, mode=self._ledger_mode(),
            )
        except Exception as exc:
            logger.warning("오버레이 NAV 조회 실패 {}: {}", self.basket_name, exc)
            return None, None
        if snaps is None or getattr(snaps, "empty", True) or "cumulative_return" not in snaps.columns:
            return None, None
        snaps = self._overlay_dated_frame(snaps, "계좌 기록")
        if snaps is None:
            return None, None
        try:
            cumulative = [float(v) if v is not None else float("nan") for v in snaps["cumulative_return"].tolist()]
        except (TypeError, ValueError):
            return None, None
        # 나중에 채운 추정 기록은 낙폭 고점 후보에서 뺀다(값 자체는 흐름을 잇는 데 쓴다).
        if "reconstructed" in snaps.columns:
            self._overlay_peak_eligible = [not bool(v) for v in snaps["reconstructed"].tolist()]
        index = [1.0 + c / 100.0 for c in cumulative]
        daily = [index[i] / index[i - 1] - 1.0 if index[i - 1] > 0 else float("nan") for i in range(1, len(index))]
        return cumulative, daily

    def _is_live(self) -> bool:
        """실전(live) 모드 여부."""
        return str(self.config.trading.get("mode", "paper")).lower() == "live"

    def _ledger_mode(self) -> str:
        """schedule 등 비실전 런타임은 paper 장부로 정규화한다."""
        return "live" if self._is_live() else "paper"

    def save_daily_nav_snapshot(self) -> bool:
        """바스켓 계정의 일일 NAV 스냅샷 저장. 트랙레코드 시계열의 1행.

        보유 종목 가격이 전부 확보됐을 때만 저장한다 — 가격 미확보 시
        avg_price 폴백으로 평가된 가짜 NAV가 '커버된 영업일'로 집계되는 것보다,
        스킵하고 health의 끊김 감지에 노출되는 편이 정직하다.

        귀속 날짜는 NAV의 가격 기준일이다: 비거래일(주말·휴장일) 보충 실행에서
        조회되는 가격은 직전 거래일 종가이므로 그 거래일로 귀속한다 — PC가 꺼져
        있던 거래일을 다음날 보충 실행이 정당하게 커버한다(주말 날짜 스냅샷은
        커버리지에 영원히 안 잡히는 낭비였다). (account_key, date) upsert 멱등.
        """
        try:
            from core.trading_hours import TradingHours
            from core.basket_observability import valuation_context
            now = datetime.now(_KST).replace(tzinfo=None)
            th = TradingHours(self.config)
            hours = krx_session_hours(now, regular_open=th.market_open, regular_close=th.market_close)
            if th.is_trading_day(now) and now < hours.open_at:
                logger.info("바스켓 '{}' 장전 — 오늘 NAV 측정 보류", self.basket_name)
                return False
            snapshot = getattr(self, "_market_snapshot", None) or self._fetch_market_snapshot()
            prices = {s: v["price"] for s, v in snapshot.items()}
            positions = get_all_positions(
                account_key=self.account_key,
                mode=self._ledger_mode(),
            )
            missing = [p.symbol for p in positions if p.symbol not in prices]
            if missing:
                logger.warning(
                    "바스켓 '{}' NAV 스냅샷 스킵 — 가격 미확보 종목: {} (가짜 NAV 방지)",
                    self.basket_name, missing,
                )
                return False
            day = self._nav_attribution_date()
            # 모의 계좌의 확정 종가는 마감 시점의 원장을 대조하는 수집기가 기록한다.
            context = valuation_context(snapshot, positions, now, day, hours.close_at.time(),
                                        allow_snapshot_close=self._is_live())
            context["allocation"] = self.diagnose_deployment(prices).get("allocation")
            context["plan_diagnostics"] = getattr(self, "_plan_diagnostics", [])
            ok = self.portfolio_mgr.save_daily_snapshot(
                current_prices=prices or None,
                snapshot_date=day,
                valuation_context=context,
            )
            # 저장 실패(예: DB 제약 충돌)를 성공으로 보고하면 관측성이 거짓
            # SNAPSHOT_SAVED를 남긴다 — 반환값을 그대로 전파한다.
            return bool(ok)
        except Exception as e:
            logger.warning("바스켓 '{}' NAV 스냅샷 저장 실패: {}", self.basket_name, e)
            return False

    def _nav_attribution_date(self) -> datetime:
        """NAV 스냅샷 귀속 날짜: 오늘이 거래일이면 오늘, 아니면 직전 거래일.

        조회 가격이 직전 거래일 종가이므로 그 날짜가 정직한 귀속일이다.
        거래일 판정 실패 시 오늘로 폴백(보수적 — 기존 동작).
        """
        now = datetime.now(_KST).replace(tzinfo=None)
        try:
            from core.trading_hours import TradingHours

            th = TradingHours(self.config)
            d = now
            if th.is_trading_day(d) and d < krx_session_hours(d, regular_open=th.market_open).open_at:
                d -= timedelta(days=1)
            for _ in range(15):  # 최장 연휴 커버
                if th.is_trading_day(d):
                    return d
                d -= timedelta(days=1)
        except Exception as e:
            logger.debug("거래일 판정 실패 — 오늘로 귀속: {}", e)
        return now

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    @staticmethod
    def _load_baskets_config() -> dict:
        """config/baskets.yaml 로드."""
        path = os.path.join(os.path.dirname(__file__), "..", "config", "baskets.yaml")
        path = os.path.normpath(path)
        if not os.path.exists(path):
            logger.warning("baskets.yaml 없음: {}", path)
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data.get("baskets", {})

    @staticmethod
    def get_enabled_baskets() -> list[str]:
        """enabled: true인 바스켓 이름 목록."""
        baskets = BasketRebalancer._load_baskets_config()
        return [name for name, cfg in baskets.items() if cfg.get("enabled", False)]

    # ------------------------------------------------------------------
    # 비중 계산
    # ------------------------------------------------------------------

    def get_target_weights(self) -> dict[str, float]:
        """
        목표 비중 반환. signal_weighted 모드 시 전략 점수로 조정.
        합이 1.0을 초과하면 정규화합니다.
        """
        base = dict(self.holdings)

        if self.basket.get("signal_weighted", False):
            base = self._apply_signal_weights(base)

        total = sum(base.values())
        if total > 0 and abs(total - 1.0) > 0.001:
            base = {s: w / total for s, w in base.items()}

        from core.risk_overlays import overlay_target_weights
        targets = overlay_target_weights(
            base, self.base_stock_fraction(), self._overlay_scale(),
            (self.basket.get("overlays") or {}).get("defensive_symbol"),
        )
        invested = sum(targets.values())
        return {s: w / invested for s, w in targets.items()} if invested > 0 else base

    def get_current_weights(self, prices: dict[str, float] = None) -> dict[str, float]:
        """
        현재 포트폴리오 내 바스켓 종목의 실제 비중 계산.
        바스켓 외 종목은 무시합니다.
        """
        prices = prices or self._fetch_current_prices()
        summary = self.portfolio_mgr.get_portfolio_summary(current_prices=prices)
        total_value = summary.get("total_value", 0)
        if total_value <= 0:
            return {s: 0.0 for s in self.holdings}

        investable = total_value * self._stock_fraction()

        positions = get_all_positions(
            account_key=self.account_key if self.account_key else None,
            mode=self._ledger_mode(),
        )
        pos_map = {p.symbol: p for p in positions}

        weights = {}
        for symbol in self.holdings:
            pos = pos_map.get(symbol)
            if pos:
                price = prices.get(symbol, pos.avg_price)
                value = price * pos.quantity
                weights[symbol] = value / investable if investable > 0 else 0.0
            else:
                weights[symbol] = 0.0

        return weights

    def calculate_drift(self, prices: dict[str, float] = None) -> dict[str, dict]:
        """
        종목별 드리프트(목표 비중 - 실제 비중) 계산.

        Returns:
            {symbol: {"target": 0.25, "actual": 0.20, "drift": 0.05, "drift_pct": 20.0}}
        """
        targets = self.get_target_weights()
        actuals = self.get_current_weights(prices)

        result = {}
        for symbol in targets:
            t = targets[symbol]
            a = actuals.get(symbol, 0.0)
            drift = t - a
            drift_pct = (drift / t * 100) if t > 0 else 0
            result[symbol] = {
                "target": round(t, 4),
                "actual": round(a, 4),
                "drift": round(drift, 4),
                "drift_pct": round(drift_pct, 1),
            }

        return result

    def diagnose_deployment(self, prices: dict[str, float] = None) -> dict:
        """읽기전용 배치 진단 — 일일 리포트 v2용. 주문을 만들지 않는다.

        한 달 운영 리뷰(docs/PAPER_MONTH1_REVIEW_AND_PLAN.md)에서 드러난 문제:
        종목별 드리프트 트리거는 '집계 배치율' 이탈(예: 실효 61% vs 설계 80%)을
        영영 못 본다. 이 진단은 총자산 대비 실제 주식 비중과, 현재 자본으로는
        영원히 못 채우는 슬롯(#422)을 함께 드러낸다.

        반환: {total_value, stock_value, cash, deployment_ratio(실제 주식비중),
               design_fraction(설계 주식비중), unfilled_slots(list[dict])}
        unfilled_slots 각 항목: {symbol, price, slot_amount, target_weight}
        """
        prices = prices or self._fetch_current_prices()
        summary = self.portfolio_mgr.get_portfolio_summary(current_prices=prices)
        total_value = float(summary.get("total_value", 0) or 0)
        cash = float(summary.get("cash", 0) or 0)
        stock_value = max(0.0, total_value - cash)
        deployment_ratio = (stock_value / total_value) if total_value > 0 else 0.0
        design_fraction = self._stock_fraction()

        investable = total_value * design_fraction
        targets = self.get_target_weights()
        actuals = self.get_current_weights(prices)
        min_trade = self.rebalance_cfg.get("min_trade_amount", 100000)

        unfilled: list[dict] = []
        for symbol, target_w in targets.items():
            if actuals.get(symbol, 0.0) > 0:
                continue  # 이미 보유 — 슬롯 채워짐
            price = prices.get(symbol, 0)
            if price <= 0:
                continue  # 가격 미확보는 별도 문제(스냅샷 스킵) — 여기선 판정 보류
            slot_amount = investable * target_w
            # plan_rebalance와 같은 판정: 슬롯 목표금액이 최소 거래금액 미만이거나
            # 1주 가격이 슬롯 목표금액을 초과하면 현재 자본으론 못 채운다.
            if slot_amount < min_trade or price > slot_amount:
                unfilled.append({
                    "symbol": symbol,
                    "name": (self.basket.get("holding_names") or {}).get(symbol),
                    "price": float(price),
                    "slot_amount": float(slot_amount),
                    "target_weight": float(target_w),
                })

        overlay = self.overlay_decision()
        from core.basket_observability import allocation_diagnostics
        positions = get_all_positions(account_key=self.account_key, mode=self._ledger_mode())
        measured = [{"symbol": p.symbol, "quantity": p.quantity, "price": prices.get(p.symbol)} for p in positions]
        allocation = allocation_diagnostics(
            total_value, cash, measured,
            {s: w * design_fraction for s, w in targets.items()},
            (self.basket.get("overlays") or {}).get("defensive_symbol"),
            float(self.rebalance_cfg.get("drift_threshold", 0.05)),
        )
        return {
            "total_value": total_value,
            "stock_value": stock_value,
            "cash": cash,
            "deployment_ratio": deployment_ratio,
            "design_fraction": design_fraction,          # 오버레이 적용 후 '그날의 목표'
            "base_stock_fraction": self.base_stock_fraction(),
            "overlay": overlay.to_dict() if overlay is not None else None,
            "unfilled_slots": unfilled,
            "allocation": allocation,
        }

    # ------------------------------------------------------------------
    # 트리거 판단
    # ------------------------------------------------------------------

    def should_rebalance(self, prices: dict[str, float] = None) -> tuple[bool, str]:
        """리밸런싱 실행 여부 판단. (실행 여부, 사유) 반환."""
        trigger = self.rebalance_cfg.get("trigger", "drift")

        if trigger == "drift":
            threshold = self.rebalance_cfg.get("drift_threshold", 0.05)
            drifts = self.calculate_drift(prices)
            # 재매수 차단(손절 쿨다운) 종목은 트리거에서 뺀다. 못 사는 빈 슬롯이
            # 드리프트 11%로 매일 트리거를 켜 두면, 전체 비중 조정이 매일 돌면서 보충으로 산
            # 종목을 다음 날 '비중 초과'로 되파는 왕복매매가 난다(2026-09-22 035720
            # 6주 매수 → 9-23 같은 6주 매도, 012330 손절 쿨다운 중). 집계 배치율
            # 트리거는 그대로 둔다.
            try:
                blocked = symbols_in_reentry_cooldown(
                    self.basket, self.account_key, self._ledger_mode(),
                ) or {}
            except Exception as exc:
                logger.warning("재매수 차단 종목 조회 실패 — 트리거에 전 종목 반영: {}", exc)
                blocked = {}
            max_drift = max(
                (abs(d["drift"]) for s, d in drifts.items() if s not in blocked),
                default=0,
            )
            if max_drift >= threshold:
                return True, f"목표와 가장 벌어진 종목의 차이가 {max_drift * 100:.1f}%p (기준 {threshold * 100:.1f}%p)"
            # 종목별 드리프트가 전부 임계값 아래여도, 그 얇은 미달분의 합이 설계 배치율에서
            # 크게 벗어나 있으면 리밸런싱이 필요하다. 종목별 트리거만 보면 '현금이 새는'
            # 상태를 영영 못 본다 — 매도는 min_trade를 넘겨 집행되는데 그 대금을 되돌리는
            # 매수는 9종목에 얇게 퍼져 전부 미달이라 집행되지 않기 때문이다(2026-08 실측:
            # 배치율 61.0% → 54.9% 단조 감소, 19거래일간 재투자 0건).
            gap = self._deployment_gap(prices)
            band = float(self.rebalance_cfg.get("deployment_band", 0.03))
            if gap is not None and abs(gap) >= band:
                return True, (
                    f"주식 비중이 목표보다 {abs(gap) * 100:.1f}%p {'많음' if gap > 0 else '적음'} (허용 ±{band * 100:.1f}%p), "
                    f"종목별로는 {max_drift * 100:.1f}%p까지만 벌어짐"
                )
            return False, f"목표와 가장 벌어진 종목도 {max_drift * 100:.1f}%p 차이 (기준 {threshold * 100:.1f}%p)"

        elif trigger == "weekly":
            weekday = self.rebalance_cfg.get("weekday", 0)
            # 한국 거래일 기준(KST). 호스트 TZ가 UTC면 자정 부근에 요일이 어긋날 수 있다.
            today = datetime.now(_KST).weekday()
            if today == weekday:
                return True, f"주간 리밸런싱 (요일: {today})"
            return False, f"리밸런싱 요일 아님 (오늘: {today}, 대상: {weekday})"

        elif trigger == "monthly":
            day = self.rebalance_cfg.get("day", 1)
            today = datetime.now(_KST).day
            if today == day:
                return True, f"월간 리밸런싱 (일: {day})"
            return False, f"리밸런싱 일 아님 (오늘: {today}, 대상: {day})"

        return False, f"알 수 없는 트리거: {trigger}"

    def _deployment_gap(self, prices: dict[str, float] = None) -> float | None:
        """설계 대비 집계 배치율 격차. 음수면 미달(현금 과다), 양수면 초과.

        총자산 대비 비율로 반환한다(예: -0.05 = 설계보다 5%p 덜 투자된 상태).
        계산 불가 시 None.
        """
        try:
            prices = prices or self._fetch_current_prices()
            summary = self.portfolio_mgr.get_portfolio_summary(current_prices=prices)
            total_value = float(summary.get("total_value", 0) or 0)
            if total_value <= 0:
                return None
            positions = get_all_positions(
                account_key=self.account_key, mode=self._ledger_mode(),
            )
            stock_value = sum(
                prices.get(p.symbol, p.avg_price) * p.quantity
                for p in positions if p.symbol in self.holdings
            )
            return stock_value / total_value - self._stock_fraction()
        except Exception as exc:
            logger.debug("배치율 격차 계산 실패: {}", exc)
            return None

    def _policy_exposure_limits(self, symbol: str) -> dict | None:
        """이 바스켓이 선언한 비중에서 파생한 노출 상한. 선언이 없으면 None(전역 사용).

        전역 상한(max_position_ratio 20%, max_investment_ratio 70%)은 재량 매매용
        안전판이라, 비중을 명시로 선언한 바스켓에는 설계를 실행 불가능하게 만든다.
        kr_pocket 설계는 종목당 47.5% / 투자 95%인데 전역은 20% / 70%다 — 그래서
        적립금 10만원이 들어와도 매수가 '단일 종목 비중 20% 초과'로 전부 거부됐다
        (2026-08-26 확인). 상한을 없애는 게 아니라 선언한 비중 + 허용 드리프트로
        바꿔 단다. 어떤 경우에도 목표를 드리프트 임계값 이상 넘길 수는 없다.
        """
        targets = self.get_target_weights()
        target_w = targets.get(symbol)
        if target_w is None:
            return None
        stock_fraction = self._stock_fraction()
        drift = float(self.rebalance_cfg.get("drift_threshold", 0.05))
        band = float(self.rebalance_cfg.get("deployment_band", 0.03))
        # 현금 하한도 이 바스켓이 선언한 값을 쓴다. 전역 20%는 개별 주식 바스켓용
        # 안전판인데, 보유분 절반이 현금성(CD 파킹 ETF)인 kr_pocket에는 과잉이라
        # 설계(현금 5%)를 실행 불가능하게 만든다. effective_stock_fraction과 같은
        # 해석 규칙을 쓴다.
        div_cfg = (self._risk_params or {}).get("diversification", {}) or {}
        raw_mcr = self.basket.get("min_cash_ratio", div_cfg.get("min_cash_ratio", 0.20))
        try:
            min_cash = max(0.0, min(1.0, float(raw_mcr)))
        except (TypeError, ValueError):
            min_cash = float(div_cfg.get("min_cash_ratio", 0.20))

        # 슬리브 내 비중 상한을 총자산 기준으로 환산
        position_cap = (float(target_w) + drift) * stock_fraction
        if symbol == (self.basket.get("overlays") or {}).get("defensive_symbol"):
            # 방어 자산(CD 파킹 ETF)은 사실상 현금이다. 오버레이가 주식을 전부 줄이면 투자분
            # 전체가 이 자산이 되는 설계라 종목 상한 대신 투자 비중 상한만 건다 — 계획의
            # 배치율 보충이 파킹 ETF로 유휴 현금을 옮길 때 주문 단계가 막지 않도록
            # 같은 기준을 쓴다(2026-09-23).
            position_cap = stock_fraction
        return {
            "max_position_ratio": min(1.0, position_cap),
            "max_investment_ratio": min(1.0, stock_fraction + band),
            "min_cash_ratio": min_cash,
        }

    # ------------------------------------------------------------------
    # 리스크 청산 (손절/익절/트레일링)
    # ------------------------------------------------------------------

    def plan_risk_exits(self, prices: dict[str, float] = None) -> list[RebalanceOrder]:
        """바스켓 리스크 정책(baskets.yaml `risk:`)에 걸린 포지션의 청산 주문.

        리밸런싱보다 먼저 실행돼야 한다 — 청산 대상을 그대로 둔 채 비중을 맞추면
        손실 종목을 오히려 더 사게 된다.

        정책이 없는 바스켓은 빈 리스트를 반환한다(순수 buy&hold — 기존 동작).
        """
        prices = prices or self._fetch_current_prices()
        positions = get_all_positions(
            account_key=self.account_key,
            mode=self._ledger_mode(),
        )
        relative_context = self._relative_stop_context(positions)
        hits = evaluate_basket_stops(self.basket, positions, prices, relative_context)
        orders: list[RebalanceOrder] = []
        for hit in hits:
            logger.warning(
                "바스켓 '{}' 리스크 청산 대상 — {} {}: {}",
                self.basket_name, hit["action"], hit["symbol"], hit["reason"],
            )
            orders.append(RebalanceOrder(
                symbol=hit["symbol"], action="SELL", quantity=hit["quantity"],
                price=hit["price"],
                # 사유에 RISK_EXIT/액션 표지를 남긴다 — 재진입 차단이 매매 이력에서
                # '리스크 청산으로 나간 종목'을 이 표지로 되찾는다.
                reason=f"{RISK_EXIT_TAG} {hit['action']}: {hit['reason']}",
            ))
        return orders

    def _relative_stop_context(self, positions) -> dict | None:
        """상대 손절에 필요한 비교 종목 가격(지금·매입 시점). 상대 손절이 아니면 None.

        매입 시점 수준은 현재 보유 구간의 매수 기록마다 그날 비교 종목 종가를 수량 가중
        평균해 만든다(평균 매입가와 같은 규칙). 지금 가격은 보유 종목 시세와 같은 날짜여야
        한다 — 날짜가 다르면 하루 치 시장 움직임이 상대 수익률에 섞인다. 맞추지 못하면
        price를 비워 두고(그날 상대 손절 판단 보류) 사유를 남긴다.
        """
        from core.basket_risk import basket_risk_config, relative_stop_basis, stop_basis

        kind, benchmark = stop_basis(self.basket)
        if kind != "relative" or basket_risk_config(self.basket)["stop_loss_pct"] is None:
            return None
        held = {
            str(p.symbol): int(getattr(p, "quantity", 0) or 0)
            for p in positions or [] if int(getattr(p, "quantity", 0) or 0) > 0
        }
        context = {"benchmark": benchmark, "price": None, "basis": {}, "issues": []}
        if not held:
            return context
        try:
            from database.repositories import get_trade_history

            trades = get_trade_history(mode=self._ledger_mode(), account_key=self.account_key)
        except Exception as exc:
            context["issues"].append(f"매매 기록 조회 실패: {exc}")
            trades = []
        buy_days = [
            getattr(t, "executed_at", None) for t in trades
            if str(getattr(t, "symbol", "")) in held and str(getattr(t, "action", "")).upper() == "BUY"
            and getattr(t, "executed_at", None) is not None
        ]
        start_day = (min(buy_days) if buy_days else datetime.now(_KST)) - timedelta(days=14)
        end_day = datetime.now(_KST)
        closes: dict = {}
        latest = None
        try:
            frame = self.data_collector.fetch_korean_stock(
                benchmark, start_day.strftime("%Y-%m-%d"), end_day.strftime("%Y-%m-%d"),
            )
            if frame is not None and not frame.empty and "close" in frame.columns:
                import pandas as pd

                days = pd.to_datetime(frame["date"] if "date" in frame.columns else frame.index, errors="coerce")
                for day, close in zip(days, frame["close"].tolist()):
                    if not pd.isna(day):
                        closes[day.date()] = close
                if closes:
                    latest = max(closes)
        except Exception as exc:
            context["issues"].append(f"{benchmark} 조회 실패: {exc}")

        quote_days = set()
        snapshot = getattr(self, "_market_snapshot", None) or {}
        for symbol in held:
            quote = (snapshot.get(symbol) or {}).get("quote_date")
            if quote:
                quote_days.add(str(quote)[:10])
        if latest is None:
            context["issues"].append(f"{benchmark} 가격이 없어 오늘은 시장 대비 손절을 판단하지 않음")
        elif quote_days and quote_days != {str(latest)}:
            context["issues"].append(
                f"{benchmark} 시세 날짜({latest})가 보유 종목 시세 날짜({', '.join(map(str, sorted(quote_days)))})와 달라 오늘은 시장 대비 손절을 판단하지 않음"
            )
        else:
            context["price"] = closes[latest]

        basis = relative_stop_basis(trades, closes)
        for symbol, quantity in held.items():
            entry = basis.get(symbol)
            if not entry or entry.get("quantity") != quantity:
                context["issues"].append(f"{symbol} 매수 기록과 보유 수량이 달라 매수가 기준으로 판단")
                continue
            context["basis"][symbol] = entry.get("basis")
            if entry.get("missing"):
                context["issues"].append(f"{symbol} 매수일의 {benchmark} 종가 없음({', '.join(entry['missing'])})")
        if context["issues"]:
            logger.warning("바스켓 '{}' 상대 손절 자료 문제: {}", self.basket_name, "; ".join(context["issues"]))
            try:
                from core.cycle_observability import record_event_once_per_day

                record_event_once_per_day(
                    "RELATIVE_STOP_DATA_ISSUE",
                    f"{self.basket_name}: 시장 대비 손절 계산에 쓸 데이터 문제. " + "; ".join(context["issues"]),
                    severity="warning", strategy=self.account_key, mode=self._ledger_mode(),
                )
            except Exception as exc:
                logger.warning("상대 손절 자료 문제 기록 실패: {}", exc)
        return context

    # ------------------------------------------------------------------
    # 리밸런싱 주문 계획
    # ------------------------------------------------------------------

    def plan_rebalance(self, prices: dict[str, float] = None) -> list[RebalanceOrder]:
        """
        리밸런싱 주문 목록 생성 (실행 전 미리보기).

        SELL 주문을 먼저 배치하여 현금 확보 후 BUY 주문을 실행할 수 있도록 합니다.
        max_turnover_ratio를 초과하는 리밸런싱은 부분 실행합니다.
        """
        self._plan_diagnostics = []
        prices = prices or self._fetch_current_prices()
        summary = self.portfolio_mgr.get_portfolio_summary(current_prices=prices)
        # live에서 KIS 잔고가 확인되지 않으면(broker_balance_ok=False) stale DB 자본으로
        # 주문 수량을 사이징하지 않는다 — get_current_capital/get_available_cash의 fail-closed와 동일 기조.
        if self._is_live() and summary.get("broker_balance_ok") is False:
            logger.error("live 리밸런싱 중단: KIS 잔고 미확인 — stale 자본으로 주문 사이징 금지(fail-closed)")
            return []
        total_value = summary.get("total_value", 0)
        if total_value <= 0:
            logger.warning("총 자산이 0 — 리밸런싱 불가")
            return []

        investable = total_value * self._stock_fraction()
        targets = self.get_target_weights()
        actuals = self.get_current_weights(prices)

        min_trade = self.rebalance_cfg.get("min_trade_amount", 100000)
        max_turnover = self.rebalance_cfg.get("max_turnover_ratio", 0.30)
        max_turnover_amount = total_value * max_turnover

        positions = get_all_positions(
            account_key=self.account_key if self.account_key else None,
            mode=self._ledger_mode(),
        )
        pos_map = {p.symbol: p for p in positions}

        # 손절/트레일링으로 방금 나간 종목은 매수 후보에서 뺀다. 이게 없으면 청산으로
        # 비워진 슬롯을 같은 사이클의 비중 교정이 곧바로 되사서 손실만 확정하는
        # 왕복매매가 된다(2026-08-07 10:07 실측: 현대차 -25% 손절 4초 뒤 재매수).
        cooldown = symbols_in_reentry_cooldown(
            self.basket, self.account_key, self._ledger_mode(),
        )

        # 소액 ETF 계좌: 종목별 내림 대신 수량 조합을 함께 고른다(core/integer_allocation.py).
        # 적용할 수 없으면(종목 수 초과 등) 아래 기존 계획기를 그대로 쓴다.
        if str(self.rebalance_cfg.get("planner", "") or "").strip().lower() == "integer":
            integer_orders = self._plan_integer(
                summary, prices, positions, targets, min_trade, max_turnover, cooldown,
            )
            if integer_orders is not None:
                return self._finalize_plan(integer_orders, summary, prices, positions, max_turnover_amount)

        # 1) 후보 거래를 먼저 모두 계산(회전율 예산 적용 전). 거래액은 실제 주문 명목금액 기준.
        #
        # band_trading: 허용 범위(drift_threshold)를 벗어난 종목만 목표로 되돌린다. 연기금·
        # 운용사가 자산별 허용 범위를 두고 벗어난 자산만 조정하는 방식과 같다. 이 옵션이 없으면
        # 배치율 미달로 리밸런싱이 켜지는 날 범위 안의 종목까지 전부 목표로 맞추는데, 보충 매수는
        # 1주 단위 때문에 '목표 + 허용 범위'까지 사도록 되어 있어 산 종목을 며칠 뒤 '비중 초과'로
        # 되파는 왕복이 생겼다(2026-10-23 POSCO 1주 매수 → 10-28 매도, 10-21 카카오 7주 매수 →
        # 11-05 매도). 게다가 그때 계좌는 주식 비중이 목표보다 낮았다(49% vs 60%).
        band_mode = bool(self.rebalance_cfg.get("band_trading", False))
        drift_limit = float(self.rebalance_cfg.get("drift_threshold", 0.05))
        candidates: list[tuple[RebalanceOrder, float]] = []
        for symbol in targets:
            target_w = targets[symbol]
            actual_w = actuals.get(symbol, 0.0)
            drift = target_w - actual_w
            if band_mode and abs(drift) < drift_limit:
                if abs(drift) * investable >= min_trade:
                    self._plan_diagnostics.append({
                        "symbol": symbol, "code": "WITHIN_BAND", "gap_amount": abs(drift) * investable,
                        "reason": f"비중 차이 {drift:+.1%}, 허용 범위 ±{drift_limit:.1%} 안",
                    })
                continue
            if drift > 0 and symbol in cooldown:
                self._plan_diagnostics.append({"symbol": symbol, "code": "COOLDOWN", "reason": str(cooldown[symbol])})
                logger.info(
                    "종목 {} 매수 보류 — {} (비중 부족 {:.1%}는 차단 해제 후 교정)",
                    symbol, cooldown[symbol], drift,
                )
                continue
            trade_value = abs(investable * target_w - investable * actual_w)
            if trade_value < min_trade:
                self._plan_diagnostics.append({"symbol": symbol, "code": "MIN_TRADE", "gap_amount": trade_value,
                                               "reason": f"맞출 금액 {trade_value:,.0f}원이 최소 거래금액 {min_trade:,.0f}원보다 적음"})
                if drift > 0 and actual_w <= 0:
                    # 미보유 슬롯의 목표 금액이 min_trade_amount보다 작으면 이 분기에서
                    # 영원히 침묵 스킵된다 — 채움 불가(아래 quantity<=0)와 같은 부류의
                    # 구조 문제이므로 동일하게 드러낸다(작은 비중·낮은 자본 조합에서 발생).
                    logger.warning(
                        "종목 {} 채움 불가: 목표 거래금액 {:,.0f}원 < 최소 거래금액 {:,.0f}원 "
                        "— 비중/자본/min_trade_amount 조정 필요 (현재 미보유 비중 {:.1%})",
                        symbol, trade_value, min_trade, drift,
                    )
                continue
            price = prices.get(symbol, 0)
            if price <= 0:
                self._plan_diagnostics.append({"symbol": symbol, "code": "MISSING_PRICE", "reason": "현재가를 못 받음"})
                logger.warning("종목 {} 가격 조회 불가 — 스킵", symbol)
                continue
            quantity = int(trade_value / price)
            if quantity <= 0:
                self._plan_diagnostics.append({"symbol": symbol, "code": "MIN_LOT", "gap_amount": trade_value,
                                               "price": price, "reason": f"맞출 금액 {trade_value:,.0f}원이 1주 가격 {price:,.0f}원보다 적음"})
                if drift > 0 and actual_w <= 0:
                    # 미보유 슬롯인데 1주 가격이 목표 거래금액을 초과 — 현재 자본
                    # 규모로는 이 슬롯을 영원히 채울 수 없다(예: 자본 1,000만·목표
                    # 8%=80만 < SK하이닉스 1주 213만). 침묵 스킵하면 운영자가 모른 채
                    # 배분이 설계와 달라진다 — 자본 증액/비중 조정이 필요한 결정 사항.
                    # (보유 중 종목의 소폭 드리프트 교정 불가는 자연 상태라 debug만)
                    logger.warning(
                        "종목 {} 채움 불가: 1주 가격 {:,.0f}원 > 목표 거래금액 {:,.0f}원 "
                        "— 자본 증액 또는 baskets.yaml 비중 조정 필요 (현재 미보유 비중 {:.1%})",
                        symbol, price, trade_value, drift,
                    )
                elif drift > 0:
                    logger.debug(
                        "종목 {} 드리프트 교정 보류: 교정 거래액 {:,.0f}원 < 1주 가격 {:,.0f}원",
                        symbol, trade_value, price,
                    )
                continue
            if drift > 0:
                candidates.append((RebalanceOrder(
                    symbol=symbol, action="BUY", quantity=quantity, price=price,
                    reason=f"비중 부족 ({actual_w:.1%} → {target_w:.1%}, +{drift:.1%})",
                ), quantity * price))
            elif drift < 0:
                pos = pos_map.get(symbol)
                if not pos:
                    continue
                sell_qty = min(quantity, pos.quantity)
                if sell_qty <= 0:
                    continue
                candidates.append((RebalanceOrder(
                    symbol=symbol, action="SELL", quantity=sell_qty, price=price,
                    reason=f"비중 초과 ({actual_w:.1%} → {target_w:.1%}, {drift:.1%})",
                ), sell_qty * price))

        # 2) 매도부터 회전 한도를 배정한다. 정수 주로 줄인 실제 주문금액에
        # 최소 거래금액을 적용해야 소액 주문이 기준을 우회하지 않는다.
        candidates.sort(key=lambda c: (0 if c[0].action == "SELL" else 1, -c[1]))
        orders: list[RebalanceOrder] = []
        total_trade_amount = 0.0
        # 주문 단계는 '보유 전체 시가 + 이번 주문(슬리피지 포함)'이 총자산의 (주식 비중 +
        # 허용 범위)를 넘으면 거부한다(_policy_exposure_limits → check_diversification).
        # 계획이 같은 선을 지키지 않으면 거부될 주문을 매일 다시 낸다. 2026-12-14 대형주
        # 계좌: 범위를 벗어난 삼성전자·현대차를 둘 다 목표까지 채우려 했는데, 범위 안의 비중
        # 초과 종목(LG화학·신한지주·NAVER)은 팔지 않으니 합계가 63.9%가 돼 삼성전자가
        # '전체 투자 비중 63% 초과'로 거부됐다. 상한까지만 사고, 나머지는 다음 리밸런싱에 맡긴다.
        invest_cap_value = min(
            1.0, self._stock_fraction() + float(self.rebalance_cfg.get("deployment_band", 0.03)),
        ) * total_value
        projected_invested = sum(prices.get(p.symbol, p.avg_price) * p.quantity for p in positions)
        fill_buffer = 1.005  # 체결가 = 현재가 + 슬리피지(기본 0.05% × 최대 4배, 1틱). 넉넉히 0.5%.
        for order, notional in candidates:
            budget_left = max_turnover_amount - total_trade_amount
            if budget_left < min_trade:
                self._plan_diagnostics.append({"symbol": order.symbol, "code": "TURNOVER_LIMIT", "reason": "하루 매매 한도를 다 씀"})
                break
            if notional > budget_left:
                order.quantity = int(budget_left / order.price)
                notional = order.quantity * order.price
                order.reason += " (회전상한 부분 실행)"
            if order.action == "BUY" and order.quantity > 0:
                room = invest_cap_value - projected_invested
                if notional * fill_buffer > room:
                    order.quantity = max(0, int(room / (order.price * fill_buffer)))
                    notional = order.quantity * order.price
                    if order.quantity <= 0 or notional < min_trade:
                        logger.info(
                            "종목 {} 매수 보류: 투자 비중 상한 {:.1%}까지 남은 금액 {:,.0f}원으로는 최소 거래액 미달",
                            order.symbol, invest_cap_value / total_value, max(0.0, room),
                        )
                        self._plan_diagnostics.append({
                            "symbol": order.symbol, "code": "INVESTMENT_CAP",
                            "reason": f"투자 비중 상한 {invest_cap_value / total_value:.0%}까지 남은 금액 부족",
                        })
                        continue
                    order.reason += " (투자 비중 상한까지만)"
            if order.quantity <= 0 or notional < min_trade:
                self._plan_diagnostics.append({"symbol": order.symbol, "code": "MIN_TRADE_AFTER_ROUNDING", "reason": "1주 단위와 매매 한도에 맞추면 최소 거래금액에 못 미침"})
                continue
            orders.append(order)
            total_trade_amount += notional
            projected_invested += notional if order.action == "BUY" else -notional

        # 3) 집계 배치율 보충: 종목별 드리프트가 전부 min_trade 미만이라 개별로는 아무것도
        #      못 사는데, 그 얇은 미달분을 합치면 설계 배치율에서 크게 벗어나 있는 상태를 채운다.
        #
        #      이게 없으면 리밸런싱은 현금을 늘리기만 하는 한쪽 방향 래칫이 된다: 비중 초과
        #      종목은 min_trade를 넘겨 팔리는데(매도 대금 → 현금), 그 현금을 되돌리는 매수는
        #      9종목에 얇게 퍼져 전부 min_trade 미만이라 영원히 집행되지 않는다.
        #      실측(2026-08-07~08-26): 8/07 리밸런싱이 현금을 +394,700원 늘린 뒤 19거래일간
        #      단 한 건도 재투자되지 않아 배치율이 61.0% → 54.9%로 단조 감소했고, 그 사이
        #      KOSPI는 +8.17% 반등해 유휴 현금이 반등분의 45%를 깎아먹었다.
        #
        #      집행 규칙은 하나다: **그 매수가 집계 격차를 실제로 줄일 때만 산다.**
        #      1주 단위 절사와 min_trade 때문에 딱 맞게 살 수 없으므로, '얼마를 넘기면
        #      안 된다'는 상한을 따로 두는 대신 매수 후 잔여 격차가 지금보다 작아지는지로
        #      판정한다 — 항상 목표에 가까워지고, 과다 매수는 자동으로 걸러진다.
        stock_value = sum(
            prices.get(p.symbol, p.avg_price) * p.quantity
            for p in positions if p.symbol in targets
        )
        # 앞에서 확정한 매수·매도를 먼저 반영한다. 후보 전체를 쓰면 회전 한도로
        # 줄이거나 제외한 주문까지 체결된 것으로 계산해 보충량이 잘못된다.
        projected_stock_value = stock_value + sum(
            (1 if order.action == "BUY" else -1) * order.quantity * order.price
            for order in orders
        )
        shortfall = investable - projected_stock_value
        band = float(self.rebalance_cfg.get("deployment_band", 0.03)) * total_value
        already = {o.symbol for o in orders}
        if band_mode and -shortfall > band and max_turnover_amount - total_trade_amount >= min_trade:
            # 허용 범위 방식에서는 범위 안의 비중 초과 종목을 1)에서 팔지 않으므로, 주식 비중
            # 자체가 목표를 넘은 경우는 여기서 줄인다(보충 매수와 대칭). 가장 많이 넘친 종목부터,
            # 그 종목이 목표 - 허용 범위 밑으로 내려가지 않는 만큼만 판다.
            remaining = -shortfall
            logger.info(
                "바스켓 '{}' 기존 주문 반영 후 투자금 {:,.0f}원 초과 (계획 {:.1%}, 목표 {:.1%}) — 넘친 종목부터 축소",
                self.basket_name, remaining, projected_stock_value / total_value, self._stock_fraction(),
            )
            trims = []
            for symbol, target_w in targets.items():
                pos = pos_map.get(symbol)
                price = prices.get(symbol, 0)
                over_value = investable * (actuals.get(symbol, 0.0) - target_w)
                if symbol in already or not pos or pos.quantity <= 0 or price <= 0 or over_value <= 0:
                    continue
                qty = min(pos.quantity, max(1, int(min_trade // price) + (1 if min_trade % price else 0)))
                notional = qty * price
                if notional < min_trade:
                    continue
                if investable > 0 and (investable * actuals.get(symbol, 0.0) - notional) / investable < target_w - drift_limit:
                    continue
                trims.append((-over_value, notional, symbol, qty, price))
            trims.sort()
            for _over, notional, symbol, qty, price in trims:
                if remaining <= band:
                    break
                if notional > max_turnover_amount - total_trade_amount or abs(remaining - notional) >= abs(remaining):
                    continue
                orders.append(RebalanceOrder(
                    symbol=symbol, action="SELL", quantity=qty, price=price,
                    reason=f"배치율 초과 조정 (집계 {stock_value / total_value:.1%} → 설계 {self._stock_fraction():.1%})",
                ))
                remaining -= notional
                total_trade_amount += notional
                projected_invested -= notional
        if shortfall > band and max_turnover_amount - total_trade_amount >= min_trade:
            logger.info(
                "바스켓 '{}' 기존 주문 반영 후 투자금 {:,.0f}원 부족 "
                "(계획 {:.1%}, 목표 {:.1%}) — 남은 한도에서 보충 매수",
                self.basket_name, shortfall,
                projected_stock_value / total_value,
                self._stock_fraction(),
            )
            remaining = shortfall
            defensive = (self.basket.get("overlays") or {}).get("defensive_symbol")
            topups: list[tuple[float, float, str, int, float]] = []
            for symbol, target_w in targets.items():
                if symbol in already or symbol in cooldown:
                    continue
                price = prices.get(symbol, 0)
                if price <= 0:
                    continue
                if investable * (target_w - actuals.get(symbol, 0.0)) <= 0:
                    continue  # 이미 목표 이상 보유 — 보충 대상 아님
                # min_trade를 넘기는 최소 수량(정수주). 이보다 적게 사면 집행되지 않는다.
                qty = max(1, int(min_trade // price) + (1 if min_trade % price else 0))
                notional = qty * price
                residual = abs(remaining - notional)
                if residual >= abs(remaining):
                    continue  # 격차를 줄이지 못함(과다 매수) — 건너뛴다
                # 집계 격차만 보고 사면 개별 종목이 자기 목표를 크게 넘어설 수 있다
                # (1주 단가가 총자산에 비해 클수록 심하다). 집계를 맞추자고 구성이
                # 무너지면 다음 사이클이 그걸 다시 팔아 왕복매매가 된다 — 종목 드리프트
                # 임계값 안에 들어오는 매수만 허용한다. 어느 종목도 통과 못 하면 주문
                # 없이 두고, 배치율 미달은 헬스 경보로 드러난다(자본 부족 신호).
                projected_w = (
                    (investable * actuals.get(symbol, 0.0) + notional) / investable
                    if investable > 0 else 1.0
                )
                if projected_w > target_w + drift_limit:
                    # 방어 자산(CD 파킹 ETF)은 사실상 현금이다 — 설계가 '이자 없는 현금 대신
                    # 파킹 ETF'인데 종목 상한에 막히면 소액 계좌에서 현금이 그대로 논다
                    # (2026-09-23 kr_pocket: 설계 95%인데 실제 73%, 놀고 있는 현금 10.4만 원이
                    # 두 종목 모두 1주가 상한을 넘어 한 달째 그대로). 다음 사이클의 매도
                    # 규칙이 되팔지 않는 범위(초과분 < max(min_trade, 1주))에서는 허용한다.
                    # 주식 종목에는 적용하지 않는다 — 주식 비중이 설계를 넘게 된다.
                    over_value = investable * (projected_w - target_w)
                    if not (symbol == defensive and over_value < max(min_trade, price)):
                        logger.info(
                            "종목 {} 보충 보류: 매수 후 비중 {:.1%} > 목표 {:.1%} + 허용 {:.1%}",
                            symbol, projected_w, target_w, drift_limit,
                        )
                        continue
                topups.append((residual, notional, symbol, qty, price))
            # 잔여 격차를 가장 많이 줄이는 순서로 집행한다(1주 단가가 낮을수록 정밀).
            topups.sort()
            for _residual, notional, symbol, qty, price in topups:
                # 이미 허용 범위에 들어왔으면 정확한 목표까지 억지로 채우지 않는다.
                if remaining <= band:
                    break
                if notional > max_turnover_amount - total_trade_amount:
                    continue
                if abs(remaining - notional) >= abs(remaining):
                    continue  # 앞선 체결로 격차가 줄어 더는 개선이 아님
                if projected_invested + notional * fill_buffer > invest_cap_value:
                    continue  # 주문 단계의 투자 비중 상한에 걸린다 — 2)와 같은 기준
                orders.append(RebalanceOrder(
                    symbol=symbol, action="BUY", quantity=qty, price=price,
                    reason=(
                        f"배치율 보충 (집계 {stock_value / total_value:.1%} → "
                        f"설계 {self._stock_fraction():.1%})"
                    ),
                ))
                remaining -= notional
                total_trade_amount += notional
                projected_invested += notional

        return self._finalize_plan(orders, summary, prices, positions, max_turnover_amount)

    def _finalize_plan(self, orders, summary, prices, positions, max_turnover_amount):
        """현금·비용 한도로 매수 수량을 맞추고 매도 → 매수 순서로 돌려준다."""
        planned_quantities = {o.symbol: o.quantity for o in orders}
        orders = self._fit_cash_orders(orders, summary, prices, positions)
        funded_quantities = {o.symbol: o.quantity for o in orders}
        for symbol, quantity in planned_quantities.items():
            if funded_quantities.get(symbol, 0) < quantity:
                self._plan_diagnostics.append({"symbol": symbol, "code": "CASH_RESERVE", "reason": "비용과 남겨 둘 현금을 빼고 수량을 줄임"})
        ordered_symbols = {o.symbol for o in orders}
        self._plan_diagnostics = [d for d in self._plan_diagnostics if d["symbol"] not in ordered_symbols or d["code"] == "CASH_RESERVE"]
        total_trade_amount = sum(o.quantity * o.price for o in orders)
        sells = [o for o in orders if o.action == "SELL"]
        buys = [o for o in orders if o.action == "BUY"]
        ordered = sells + buys

        logger.info(
            "리밸런싱 계획: 매도 {}건, 매수 {}건, 총 거래액 {:,.0f}원 (상한 {:,.0f}원)",
            len(sells), len(buys), total_trade_amount, max_turnover_amount,
        )

        return ordered

    def _plan_integer(self, summary, prices, positions, targets, min_trade, max_turnover, cooldown):
        """정수 주 조합 계획. 적용할 수 없으면 None(호출부가 기존 계획기를 쓴다)."""
        from core.integer_allocation import choose_integer_holdings
        from core.risk_manager import RiskManager

        total_value = float(summary.get("total_value", 0) or 0)
        pos_map = {p.symbol: p for p in positions}
        held_value = sum(prices.get(p.symbol, p.avg_price) * p.quantity for p in positions)
        cash = float(summary.get("cash", total_value - held_value))
        div = (self._risk_params or {}).get("diversification", {}) or {}
        try:
            min_cash = float(self.basket.get("min_cash_ratio", div.get("min_cash_ratio", 0.20)))
        except (TypeError, ValueError):
            return None
        stock_fraction = self._stock_fraction()
        total_targets = {s: float(w) * stock_fraction for s, w in targets.items()}
        defensive = (self.basket.get("overlays") or {}).get("defensive_symbol")

        # 1주 매매 비용(슬리피지·수수료·세금 추정)을 실제 비용 모형으로 잰다. CD ETF 매도에는
        # 매매차익 과세 상한이 붙어서, 같은 개선이면 매도 없이 사는 조합이 이기게 된다.
        unit_costs = {}
        try:
            rm = RiskManager(SimpleNamespace(risk_params=self._risk_params))
            snapshot = getattr(self, "_market_snapshot", None) or {}
            for symbol in total_targets:
                price = float(prices.get(symbol, 0) or 0)
                if price <= 0:
                    return None
                pos = pos_map.get(symbol)
                volume = snapshot.get(symbol, {}).get("avg_volume")
                buy = rm.calculate_transaction_costs(price, 1, "BUY", symbol=symbol, avg_daily_volume=volume)
                sell = rm.calculate_transaction_costs(
                    price, 1, "SELL", symbol=symbol, avg_price=pos.avg_price if pos else None,
                    avg_daily_volume=volume,
                )
                unit_costs[symbol] = {
                    "buy": max(0.0, float(buy["execution_price"]) - price) + float(buy.get("commission", 0) or 0),
                    "sell": max(0.0, price - float(sell["execution_price"])) + sum(
                        float(sell.get(k, 0) or 0) for k in ("commission", "tax", "capital_gains_tax")
                    ),
                }
        except Exception as exc:
            logger.warning("정수 배분 비용 추정 실패 — 기본 비용률 사용: {}", exc)
            unit_costs = None

        plan = choose_integer_holdings(
            total_value=total_value,
            cash=cash,
            prices={s: float(prices[s]) for s in total_targets},
            current={s: int(pos_map[s].quantity) if s in pos_map else 0 for s in total_targets},
            targets=total_targets,
            min_cash_ratio=min_cash,
            min_trade=float(min_trade),
            max_turnover=float(max_turnover),
            unit_costs=unit_costs,
            defensive_symbol=defensive,
            blocked_buys=set(cooldown or {}),
        )
        if plan is None:
            return None
        orders: list[RebalanceOrder] = []
        for symbol, delta in plan.trades.items():
            if delta == 0:
                gap = plan.weights_after[symbol] - total_targets[symbol]
                if abs(gap) >= 0.01:
                    code = "COOLDOWN" if symbol in (cooldown or {}) and gap < 0 else "INTEGER_HOLD"
                    self._plan_diagnostics.append({
                        "symbol": symbol, "code": code, "price": float(prices[symbol]),
                        "reason": (
                            f"1주 단위라 지금 수량이 목표에 가장 가까움(현재 "
                            f"{plan.weights_after[symbol]:.1%}, 목표 {total_targets[symbol]:.1%})"
                        ),
                    })
                continue
            reason = (
                f"비중 조정 ({plan.weights_before[symbol]:.1%} → {plan.weights_after[symbol]:.1%}, "
                f"목표 {total_targets[symbol]:.1%}, 1주 단위 조합)"
            )
            orders.append(RebalanceOrder(
                symbol=symbol, action="BUY" if delta > 0 else "SELL",
                quantity=abs(int(delta)), price=float(prices[symbol]), reason=reason,
            ))
        if orders:
            logger.info(
                "바스켓 '{}' 정수 배분: 이탈 {:.5f} → {:.5f}, 거래 {:,.0f}원",
                self.basket_name, plan.loss_before, plan.loss_after, plan.turnover,
            )
        # 매도 대금으로 매수하는 조합이므로 현금 맞춤(_fit_cash_orders)이 매도를 먼저 봐야 한다.
        orders.sort(key=lambda o: 0 if o.action == "SELL" else 1)
        return orders

    def _fit_cash_orders(self, orders, summary, prices, positions):
        """매도 후 남는 현금과 예상 비용 안에서 매수 수량을 정한다.

        계획의 매도가 실제로 체결된다는 보장은 없으므로, 실행부의 잔고·비중 검사는
        그대로 필요하다. 여기서는 계획 시점부터 현금 부족인 주문을 줄인다.
        """
        if not orders:
            return orders
        from core.risk_manager import RiskManager

        total = float(summary["total_value"])
        held_value = sum(prices.get(p.symbol, p.avg_price) * p.quantity for p in positions)
        cash = float(summary.get("cash", total - held_value))
        div = (self._risk_params or {}).get("diversification", {}) or {}
        min_cash = float(self.basket.get("min_cash_ratio", div.get("min_cash_ratio", 0.20)))
        if not all(math.isfinite(v) for v in (total, cash, min_cash)) or not 0 <= min_cash <= 1:
            logger.error("리밸런싱 보류: 잔고 또는 최소 현금 비중을 확인할 수 없습니다")
            return []
        reserve = total * min_cash
        min_trade = self.rebalance_cfg.get("min_trade_amount", 100000)
        rm = RiskManager(SimpleNamespace(risk_params=self._risk_params))
        pos_map = {p.symbol: p for p in positions}
        snapshot = getattr(self, "_market_snapshot", None) or {}
        funded = []
        for order in orders:  # plan_rebalance가 정한 매도 → 매수 순서
            pos = pos_map.get(order.symbol)

            def estimate(qty):
                return rm.calculate_transaction_costs(
                    order.price, qty, order.action, symbol=order.symbol,
                    avg_price=pos.avg_price if pos else None,
                    avg_daily_volume=snapshot.get(order.symbol, {}).get("avg_volume"),
                )

            if order.action == "SELL":
                costs = estimate(order.quantity)
                cash += costs["execution_price"] * order.quantity - sum(
                    costs[k] for k in ("commission", "tax", "capital_gains_tax")
                )
            else:
                # 거래량 구간에 따라 슬리피지 배수가 달라지므로 1주 비용의 단순 배수 대신
                # 후보 수량별 비용을 계산한다. 큰 계좌도 주 수만큼 반복하지 않는다.
                low, high = 0, order.quantity
                budget = max(0.0, cash - reserve)
                while low < high:
                    qty = (low + high + 1) // 2
                    costs = estimate(qty)
                    required = costs["execution_price"] * qty + costs["commission"]
                    if required <= budget:
                        low = qty
                    else:
                        high = qty - 1
                if low <= 0 or low * order.price < min_trade:
                    continue
                if low < order.quantity:
                    order.quantity = low
                    order.reason += " (비용·현금 한도에 맞춰 수량 조정)"
                costs = estimate(order.quantity)
                cash -= costs["execution_price"] * order.quantity + costs["commission"]
            funded.append(order)
        return funded

    def execute(
        self,
        orders: list[RebalanceOrder],
        dry_run: bool = False,
        *,
        live_confirmed: bool = False,
    ) -> dict:
        """
        리밸런싱 주문 실행.

        Args:
            orders: plan_rebalance()가 반환한 주문 목록
            dry_run: True이면 실제 주문 없이 로그만 출력
            live_confirmed: live 주문 경로의 운영자 확인/live gate 통과 여부

        Returns:
            {"executed": int, "skipped": int, "failed": int, "details": list}
        """
        results = {"executed": 0, "skipped": 0, "failed": 0, "details": []}
        mode = str(self.config.trading.get("mode", "paper")).lower()
        if mode != "live" and not dry_run and orders:
            from core.trading_hours import TradingHours
            check = TradingHours(self.config).can_place_order()
            if not check["allowed"]:
                results.update(skipped=len(orders), blocked=True, reason=check["reason"])
                results["details"] = [{"order": repr(o), "status": "blocked", "reason": check["reason"]} for o in orders]
                return results
        if mode == "live" and not dry_run and not live_confirmed and orders:
            reason = "live 리밸런싱은 운영자 확인 및 live gate 통과 후만 실행 가능합니다."
            logger.error(reason)
            results["failed"] = len(orders)
            results["blocked"] = True
            results["reason"] = reason
            results["details"] = [
                {"order": repr(order), "status": "blocked", "reason": reason}
                for order in orders
            ]
            return results
        if mode == "live" and not dry_run and orders:
            if not self.account_key or self.account_key != self.execution_strategy:
                reason = (
                    "live 리밸런싱 승인 단위 불일치: "
                    f"account_key={self.account_key!r}, strategy={self.execution_strategy!r}"
                )
                logger.error(reason)
                results["failed"] = len(orders)
                results["blocked"] = True
                results["reason"] = reason
                results["details"] = [
                    {"order": repr(order), "status": "blocked", "reason": reason}
                    for order in orders
                ]
                return results

        executor = None
        snapshot: dict[str, dict] = {}
        if not dry_run:
            from core.order_executor import OrderExecutor

            executor = OrderExecutor(
                self.config,
                account_key=self.account_key,
                live_gate_validated=live_confirmed,
            )
            # 유동성 체크용 20일 평균 거래량 — plan 단계 캐시 재사용, 없으면 새로 조회.
            snapshot = getattr(self, "_market_snapshot", None) or self._fetch_market_snapshot()
        # 주문 단계의 노출 상한·낙폭 가드도 계획과 같은 시가로 잰다(평균단가로 재면
        # 하락장에서 계획한 보충 매수가 '투자 비중 초과'로 거부된다).
        mark_prices = {
            s: float(v["price"]) for s, v in (snapshot or {}).items()
            if isinstance(v, dict) and v.get("price")
        }

        for order in orders:
            if dry_run:
                logger.info("[DRY RUN] {} {} {}주 @{:,.0f} — {}",
                            order.action, order.symbol, order.quantity, order.price, order.reason)
                results["skipped"] += 1
                results["details"].append({"order": repr(order), "status": "dry_run"})
                continue

            stale = self._quote_guard_reason(order, snapshot)
            if stale:
                logger.warning("리밸런싱 주문 보류 {} {} {}주: {}", order.symbol, order.action, order.quantity, stale)
                results["skipped"] += 1
                results["details"].append({"order": repr(order), "status": "blocked", "reason": stale})
                try:
                    from core.cycle_observability import record_event_once_per_day

                    record_event_once_per_day(
                        "STALE_QUOTE_BLOCKED", f"{self.basket_name}: {order.symbol} 주문 보류, {stale}",
                        severity="warning", strategy=self.account_key, mode=self._ledger_mode(),
                    )
                except Exception as exc:
                    logger.warning("시세 가드 기록 실패: {}", exc)
                continue

            try:
                if order.action == "BUY":
                    available_cash = self.portfolio_mgr.get_available_cash()
                    if self._is_live() or not mark_prices:
                        # live는 증권사 잔고(시가)가 이미 총자산이다
                        total_value = self.portfolio_mgr.get_current_capital()
                    else:
                        total_value = self.portfolio_mgr.get_portfolio_summary(
                            current_prices=mark_prices,
                        ).get("total_value")
                    res = executor.execute_buy_quantity(
                        symbol=order.symbol,
                        price=order.price,
                        quantity=order.quantity,
                        capital=total_value,
                        available_cash=available_cash,
                        reason=f"리밸런싱: {order.reason}",
                        strategy=self.execution_strategy,
                        avg_daily_volume=snapshot.get(order.symbol, {}).get("avg_volume"),
                        # 종목 구성과 종목별 상한은 baskets.yaml의 목표 비중표가 이미
                        # 정한 분산 정책이다 — 그 위에 쌍별 상관 거부권을 또 얹으면
                        # 하락장(대형주 상관 → 1)에 설계대로 채우는 주문이 전부 막힌다.
                        weight_policy_managed=True,
                        # 진입 레벨도 트랙 정책으로 기록한다(전역 단타 -3% 손절 금지).
                        risk_levels=basket_risk_levels(self.basket, order.price),
                        # 노출 상한도 이 바스켓이 선언한 비중에서 파생한다.
                        exposure_limits=self._policy_exposure_limits(order.symbol),
                        mark_prices=mark_prices or None,
                        # 계좌 낙폭 가드는 이 바스켓이 자기 낙폭 규칙을 켜 둔 경우에만 넘긴다.
                        basket_drawdown_rule=self._has_drawdown_rule(),
                        # 실적일 매수 금지는 이 바스켓이 빼겠다고 정한 경우에만 뺀다.
                        earnings_filter_exempt=skips_earnings_filter(self.basket),
                        decision_context={"price": order.decision_price, "at": order.decision_at, "source": "basket_plan"},
                    )
                else:
                    res = executor.execute_sell(
                        symbol=order.symbol, price=order.price, quantity=order.quantity,
                        reason=f"리밸런싱: {order.reason}", strategy=self.execution_strategy,
                        # 손절·트레일링 청산은 최소 보유 기간보다 우선한다(익절은 아님)
                        emergency=_is_protective_exit(order.reason),
                        decision_context={"price": order.decision_price, "at": order.decision_at, "source": "basket_plan"},
                    )

                if res.get("success"):
                    results["executed"] += 1
                    results["details"].append({"order": repr(order), "status": "success"})
                else:
                    results["failed"] += 1
                    logger.warning(
                        "리밸런싱 주문 거부 {} {} {}주: {}",
                        order.symbol, order.action, order.quantity, res.get("reason", "unknown"),
                    )
                    results["details"].append({
                        "order": repr(order), "status": "failed",
                        "reason": res.get("reason", "unknown"),
                    })

            except Exception as e:
                logger.error("리밸런싱 주문 실행 오류: {} — {}", order.symbol, e)
                results["failed"] += 1
                results["details"].append({"order": repr(order), "status": "error", "reason": str(e)})

        logger.info(
            "리밸런싱 완료: 실행 {}건, 스킵 {}건, 실패 {}건",
            results["executed"], results["skipped"], results["failed"],
        )
        return results

    # 국내 주식·ETF의 하루 가격제한폭(±30%)을 넘는 변화는 시세 자료 오류로 본다.
    _MAX_DAILY_MOVE = 0.30

    def _quote_guard_reason(self, order, snapshot: dict) -> str | None:
        """주문 직전 시세 점검. 문제가 있으면 보류 사유, 없으면 None.

        - 시세 기준일이 오늘(KST)이 아니면 오래된 가격으로 주문하지 않는다. 9/17~10/12처럼
          공급자 자료가 멈추면 전날 가격으로 수량을 정하고 체결까지 그 가격으로 기록된다.
        - 전일 종가 대비 ±30%를 넘는 가격은 가격제한폭 밖이라 자료 오류로 본다.
        기준일 정보가 없는 시세(테스트용 고정 시세 등)는 기존처럼 통과시킨다.
        """
        from core.trading_hours import _now_kst

        quote = (snapshot or {}).get(order.symbol) or {}
        quote_date = quote.get("quote_date")
        # 거래 시간 판정과 같은 시계를 쓴다(장중 여부와 '오늘'이 서로 다른 시계를 보면 안 된다).
        today = _now_kst().date().isoformat()
        if quote_date and str(quote_date)[:10] != today:
            return f"시세 기준일 {str(quote_date)[:10]}, 오늘({today}) 시세가 아니어서 주문하지 않음"
        prev_close = quote.get("prev_close")
        try:
            if prev_close and float(prev_close) > 0:
                move = float(order.price) / float(prev_close) - 1.0
                if abs(move) > self._MAX_DAILY_MOVE:
                    return (
                        f"주문 가격 {float(order.price):,.0f}원이 전일 종가 {float(prev_close):,.0f}원 대비 "
                        f"{move:+.1%}, 가격제한폭 밖이라 시세 오류로 보고 주문하지 않음"
                    )
        except (TypeError, ValueError):
            return "주문 가격을 확인하지 못함"
        return None

    # ------------------------------------------------------------------
    # 리포트
    # ------------------------------------------------------------------

    def get_status_report(self) -> str:
        """바스켓 현황 리포트 문자열 반환."""
        prices = self._fetch_current_prices()
        drifts = self.calculate_drift(prices)
        should, reason = self.should_rebalance(prices)

        lines = [
            f"=== {self.basket.get('name', self.basket_name)} ===",
            f"종목 {len(self.holdings)}개",
            f"리밸런싱 {'필요' if should else '필요 없음'}: {reason}",
            "",
            f"{'종목':>8}  {'목표':>6}  {'실제':>6}  {'차이':>8}",
            "-" * 40,
        ]

        for symbol, d in sorted(drifts.items(), key=lambda x: abs(x[1]["drift"]), reverse=True):
            lines.append(
                f"{symbol:>8}  {d['target']:>5.1%}  {d['actual']:>5.1%}  {d['drift']:>+7.1%}"
            )

        if should:
            orders = self.plan_rebalance(prices)
            if orders:
                lines.append("")
                lines.append("--- 계획된 주문 ---")
                for o in orders:
                    lines.append(f"  {o.action:4} {o.symbol} {o.quantity}주 @{o.price:,.0f} | {o.reason}")
            else:
                lines.append("주문 없음: " + "; ".join(f"{d['symbol']} {d['reason']}" for d in getattr(self, "_plan_diagnostics", [])))

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 내부 헬퍼
    # ------------------------------------------------------------------

    @staticmethod
    def _recent_range(calendar_days: int) -> tuple[str, str]:
        """오늘 기준 과거 calendar_days일 ~ 오늘의 (start, end) 날짜 문자열.

        fetch_korean_stock는 days 인자가 없고 start_date/end_date만 받는다.
        거래일이 아닌 달력일 기준이므로 필요한 거래일보다 넉넉히 잡는다.
        """
        end = datetime.now()
        start = end - timedelta(days=calendar_days)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    def _fetch_market_snapshot(self) -> dict[str, dict]:
        """바스켓 종목의 현재가 + 20일 평균 거래량 일괄 조회.

        평균 거래량은 paper/live 매수의 유동성 체크(_entry_liquidity_check)에 전달한다
        — 데이터 없이 주문하면 strict 유동성 필터가 fail-closed로 차단한다.
        결과는 인스턴스에 캐시해 plan→execute 한 사이클 내 중복 조회를 피한다.
        """
        snapshot: dict[str, dict] = {}
        # 거래일 20개(평균 거래량 산정분) 커버 위해 달력 45일 범위로 조회.
        start, end = self._recent_range(45)
        for symbol in self.holdings:
            try:
                df = self.data_collector.fetch_korean_stock(symbol, start, end)
                if df is None or df.empty:
                    continue
                entry = {"price": float(df["close"].iloc[-1])}
                raw_date = df["date"].iloc[-1] if "date" in df.columns else df.index[-1]
                # RangeIndex is not a quote timestamp.
                entry["quote_date"] = str(raw_date)[:10] if hasattr(raw_date, "year") or isinstance(raw_date, str) else None
                source_info = getattr(self.data_collector, "get_last_source_info", lambda: {})()
                source = source_info.get("source") if isinstance(source_info, dict) else None
                entry["source"] = source if isinstance(source, str) else "unknown"
                entry["observed_at"] = datetime.now(_KST).replace(tzinfo=None).isoformat()
                if len(df) >= 2:
                    try:
                        prev_close = float(df["close"].iloc[-2])
                        if math.isfinite(prev_close) and prev_close > 0:
                            entry["prev_close"] = prev_close
                    except (TypeError, ValueError):
                        pass
                if "volume" in df.columns:
                    recent_vol = df["volume"].tail(20).dropna()
                    if len(recent_vol) > 0 and float(recent_vol.mean()) > 0:
                        entry["avg_volume"] = float(recent_vol.mean())
                snapshot[symbol] = entry
            except Exception as e:
                logger.warning("시세 조회 실패 {}: {}", symbol, e)
        self._market_snapshot = snapshot
        return snapshot

    def _fetch_current_prices(self) -> dict[str, float]:
        """바스켓 종목의 현재가를 일괄 조회."""
        return {s: v["price"] for s, v in self._fetch_market_snapshot().items()}

    def _apply_signal_weights(self, base: dict[str, float]) -> dict[str, float]:
        """전략 점수에 따라 목표 비중을 동적 조정."""
        strategy_name = self.basket.get("signal_strategy", "scoring")
        weight_range = self.basket.get("signal_weight_range", [0.5, 1.5])
        min_mult, max_mult = weight_range[0], weight_range[1]

        from strategies import create_strategy

        try:
            strategy = create_strategy(strategy_name, self.config)
        except Exception as e:
            logger.warning("신호 가중 전략 생성 실패: {} — 기본 비중 사용", e)
            return base

        adjusted = {}
        # 지표·신호 계산용으로 약 120거래일 커버 위해 달력 200일 범위 조회.
        start, end = self._recent_range(200)
        for symbol, weight in base.items():
            try:
                df = self.data_collector.fetch_korean_stock(symbol, start, end)
                if df is None or df.empty:
                    adjusted[symbol] = weight
                    continue

                df = strategy.analyze(df)
                if "total_score" not in df.columns:
                    adjusted[symbol] = weight
                    continue

                score = float(df["total_score"].iloc[-1])
                buy_th = self.config.strategies.get("scoring", {}).get("buy_threshold", 2)
                sell_th = self.config.strategies.get("scoring", {}).get("sell_threshold", -2)
                score_range = buy_th - sell_th if buy_th != sell_th else 1

                normalized = (score - sell_th) / score_range
                multiplier = min_mult + normalized * (max_mult - min_mult)
                multiplier = max(min_mult, min(max_mult, multiplier))

                adjusted[symbol] = weight * multiplier
                logger.debug("{} 신호 가중: score={:.1f}, mult={:.2f}, weight {:.1%}→{:.1%}",
                             symbol, score, multiplier, weight, adjusted[symbol])

            except Exception as e:
                logger.warning("{} 신호 가중 실패: {} — 기본 비중 사용", symbol, e)
                adjusted[symbol] = weight

        return adjusted
