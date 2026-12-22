"""
자동 스케줄러 모듈
- 장전 준비 → 장중 모니터링 → 장마감 리포트 사이클 자동 실행
- 무한 루프 기반 (Ctrl+C로 종료)
- 시스템 헬스체크 자동화 (DB/API/디스크/메모리)
- 루프 모니터링 지표 (실행 시간, 스킵 횟수)
"""

import os
import math
import time as time_mod
import shutil
from collections import deque
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from loguru import logger

from config.config_loader import Config
from core.watchlist_manager import WatchlistManager
from core.trading_hours import TradingHours
from core.blackswan_detector import BlackSwanDetector
from core.portfolio_manager import PortfolioManager
from core.notifier import Notifier
from core.strategy_diagnostics import diagnose_live_post_market

try:
    from monitoring.paper_monitor import log_event as _log_op
except ImportError:
    def _log_op(*a, **kw): pass
from database.repositories import (
    get_all_positions,
    get_daily_trade_summary,
    get_pending_failed_orders,
    get_position,
    save_daily_report,
)
from core.position_lock import PositionLock

# 직전 거래일 탐색 상한(달력 오류로 무한 루프가 되지 않게). KRX 최장 연휴보다 넉넉히.
_TRADING_DAY_LOOKBACK_DAYS = 31
# 장마감 처리 시작 시각(장 종료 15:30 + 체결·종가 확정 여유 5분)
_POST_MARKET_START = dtime(15, 35)
# 휴장일 파일은 실행 위치(CWD)와 무관하게 프로젝트 루트 기준으로 찾는다.
_HOLIDAYS_PATH = Path(__file__).resolve().parent.parent / "config" / "holidays.yaml"


def _pykrx_holiday_source_available() -> tuple[bool, str]:
    """holidays_updater가 쓰는 pykrx 거래일 API를 쓸 수 있는지(네트워크 호출 없음).

    설치돼 있어도 버전에 따라 API가 없을 수 있다(현재 환경: pykrx 1.0.51에
    get_market_trading_date_by_date 없음) — 그때 갱신기는 대체 목록으로 떨어진다.
    """
    try:
        from pykrx import stock
    except Exception as exc:  # ImportError 외에 pykrx 내부 초기화 오류도 같은 의미
        return False, f"pykrx import 실패: {type(exc).__name__}: {exc}"
    if not hasattr(stock, "get_market_trading_date_by_date"):
        return False, "pykrx.stock.get_market_trading_date_by_date 없음(설치된 pykrx 버전 불일치)"
    return True, ""


class LoopMetrics:
    """10분 루프 모니터링 지표 수집기."""

    _RECENT_N = 5

    def __init__(self):
        self.total_loops = 0
        self.total_skips = 0
        self.consecutive_skips = 0
        self.last_success_time: datetime | None = None
        self.last_elapsed_seconds: float = 0.0
        self.max_elapsed_seconds: float = 0.0
        self._elapsed_sum: float = 0.0
        self.loops_over_8min: int = 0
        self.loops_over_10min: int = 0
        self._recent_elapsed: deque[float] = deque(maxlen=self._RECENT_N)

    def record_success(self, elapsed: float, monitor_interval: float = 600.0):
        """
        monitor_interval: 장중 모니터링 주기(초). 10분=600일 때 80% 경고=480초.
        주기가 매우 짧은 단위테스트(예: 1초)에서는 8분 경고 카운트를 올리지 않음(소프트 임계 < 60이면 비활성).
        """
        self.total_loops += 1
        self.consecutive_skips = 0
        self.last_success_time = datetime.now()
        self.last_elapsed_seconds = elapsed
        self.max_elapsed_seconds = max(self.max_elapsed_seconds, elapsed)
        self._elapsed_sum += elapsed
        self._recent_elapsed.append(float(elapsed))
        soft = int(monitor_interval * 0.8)
        if soft >= 60 and elapsed > soft:
            self.loops_over_8min += 1
        if elapsed > monitor_interval:
            self.loops_over_10min += 1

    def record_skip(self):
        self.total_skips += 1
        self.consecutive_skips += 1

    def summary(self) -> dict:
        avg = self._elapsed_sum / self.total_loops if self.total_loops else 0.0
        recent = list(self._recent_elapsed)
        recent_avg = (
            round(sum(recent) / len(recent), 1) if recent else None
        )
        return {
            "total_loops": self.total_loops,
            "total_skips": self.total_skips,
            "consecutive_skips": self.consecutive_skips,
            "last_success": self.last_success_time.isoformat() if self.last_success_time else None,
            "last_elapsed_s": round(self.last_elapsed_seconds, 1),
            "max_elapsed_s": round(self.max_elapsed_seconds, 1),
            "avg_elapsed_s": round(avg, 1),
            "recent_elapsed_last5": [round(x, 1) for x in recent],
            "recent_avg_elapsed_s": recent_avg,
            "loops_over_8min": self.loops_over_8min,
            "loops_over_10min": self.loops_over_10min,
        }


class Scheduler:
    """
    자동 매매 스케줄러

    3가지 단계를 자동으로 반복합니다:
    1. 장전 준비 (08:50): 데이터 수집, 지표 계산, 관심 종목 분석
    2. 장중 모니터링 (09:00~15:30): 10분 간격 신호 확인, 손절/익절 체크
    3. 장마감 (15:35): 일일 리포트, 포트폴리오 스냅샷 저장

    거래 빈도·수수료: 10분마다 신호를 보므로 신호가 자주 바뀌는 전략은 과매매(수수료만 나감) 위험.
    왕복 비용 약 0.23%(수수료+거래세 0.20%, 2026년 기준)를 상회하는 기대 수익이 나오도록 전략·임계값 설계 권장. quant_trader_design.md §8.3.
    """

    MAX_CONSECUTIVE_SKIPS = 3  # 연속 스킵 허용 한도 (초과 시 알림)

    def _resolved_ledger_mode(self) -> str:
        """스케줄러 실행 모드를 paper/live 장부 모드로 정규화한다.

        정상 인스턴스는 ``__init__``에서 값을 고정한다. 복구 도구나 최소 테스트
        더블처럼 생성자가 생략된 객체도 설정 모드에서 안전하게 재해석한다.
        live 이외의 값(schedule 포함)은 언제나 paper 장부다.
        """
        mode = getattr(self, "_ledger_mode", None)
        if mode in ("paper", "live"):
            return mode
        mode = getattr(self, "_mode", None)
        if mode is None:
            trading = getattr(getattr(self, "config", None), "trading", {}) or {}
            mode = trading.get("mode", "paper")
        return "live" if str(mode).lower() == "live" else "paper"

    def __init__(
        self,
        strategy_name: str = "scoring",
        config: Config = None,
        *,
        live_gate_validated: bool = False,
    ):
        self.config = config or Config.get()
        self.strategy_name = strategy_name
        self._mode = str(self.config.trading.get("mode", "paper")).lower()
        self._ledger_mode = "live" if self._mode == "live" else "paper"
        self._live_gate_validated = bool(live_gate_validated)
        self.trading_hours = TradingHours(self.config)
        self.blackswan = BlackSwanDetector(self.config)
        self.portfolio = PortfolioManager(self.config, account_key=self.strategy_name)
        self.discord = Notifier(self.config)
        self.auto_entry = self.config.auto_entry

        self.monitor_interval = 600  # 기본 10분 (적응형 주기로 동적 변경됨)

        self._pre_market_done = False
        self._post_market_done = False
        self._last_monitor_time = None
        self._today = None
        self._entry_candidates = []
        self._skip_next_monitor_cycle = False
        self._last_sync_broker_time = None  # KIS 잔고 크로스체크 주기용
        self._last_broker_sync_ok: bool | None = None
        self._last_broker_sync_message: str = ""
        self._last_healthcheck_time: datetime | None = None
        self._last_regime_check_time: datetime | None = None  # 장중 시장 국면 재확인 주기
        self._market_regime_scale: float = 1.0
        self._loop_metrics = LoopMetrics()
        # 대시보드용: 동일 (종목, 신호, 점수) 반복 기록 방지
        self._last_signal_for_dashboard: dict[str, tuple] = {}
        # Paper Evidence: OrderExecutor 하루 동안 유지 (order_book 누적)
        self._order_executor = None
        self._restart_recovery_count: int = 0

        # Pilot session context — 당일 pilot entry가 허용됐으면 여기에 기록
        # post-market evidence 수집 시 자동 전달되어 provenance 일관성 보장
        self._pilot_session: dict = {
            "active": False,
            "pilot_authorized": False,
            "pilot_caps_snapshot": {},
            "session_mode": "normal_paper",
            "evidence_mode": "real_paper",
        }

        # 전략 상태 체크: disabled/research_only는 paper/schedule 모드 진입 차단
        if self._mode in ("paper", "schedule", "live"):
            from strategies import is_strategy_allowed
            allowed, reason = is_strategy_allowed(strategy_name, self._mode)
            if not allowed:
                raise ValueError(
                    f"전략 '{strategy_name}' {self._mode} 모드 불허: {reason}"
                )
            if allowed and self._mode == "live" and not live_gate_validated:
                raise ValueError(
                    f"전략 '{strategy_name}' live 모드는 run_live_trading live readiness gate 통과 후만 허용"
                )

        logger.info(
            "Scheduler 초기화 (전략: {}, 모니터링 간격: {}초, auto_entry: {} [source={}])",
            strategy_name, self.monitor_interval, self.auto_entry,
            self.config.auto_entry_source,
        )

    def _get_or_create_executor(self):
        """당일 OrderExecutor를 재사용 — order_book 누적을 위해 인스턴스 유지."""
        if self._order_executor is None:
            from core.order_executor import OrderExecutor
            self._order_executor = OrderExecutor(
                self.config,
                account_key=self.strategy_name,
                live_gate_validated=self._live_gate_validated,
            )
        # Scheduler와 OrderExecutor가 같은 cooldown/recovery 상태를 보도록
        # 단일 감지기를 공유한다. 별도 인스턴스면 Scheduler가
        # 급락을 감지해도 주문 직전 가드는 cooldown을 모른다.
        self._order_executor.blackswan = self.blackswan
        return self._order_executor

    def _is_paper_like_mode(self) -> bool:
        """paper/schedule은 모두 실제 주문 전 paper runtime guard를 적용한다."""
        return self._mode in ("paper", "schedule")

    def startup_recovery(self):
        """
        비정상 종료 후 재시작 시: Dead-letter 미처리 건 알림, KIS 미체결 확인, 잔고↔DB 동기화.
        장중이면 `_last_monitor_time`을 비워 첫 장중 루프에서 곧바로 모니터링이 돌도록 한다.
        완료 후 STARTUP_RECOVERY 이벤트를 OperationEvent에 기록한다.
        """
        recovery_start = datetime.now()
        pending_count = 0
        open_order_count = 0
        open_order_status = {}
        sync_ok = False
        broker_sync_mode = "not_run"
        broker_sync_skip_reason = ""
        open_order_lookup_failed = False

        try:
            pending_orders = get_pending_failed_orders()
            pending_count = len(pending_orders) if pending_orders else 0
            if pending_orders:
                self._restart_recovery_count += 1
                logger.warning("[복구] 미처리 실패 주문 {}건 발견", len(pending_orders))
                lines = []
                for o in pending_orders[:15]:
                    ak = getattr(o, "account_key", "") or ""
                    lines.append(
                        f"  #{o.id} [{ak}] {o.symbol} {o.action} {o.quantity}주 @{o.price:,.0f}"
                    )
                if len(pending_orders) > 15:
                    lines.append(f"  … 외 {len(pending_orders) - 15}건")
                self.discord.send_message(
                    "⚠️ **[복구] 미처리 Dead-letter 주문**\n"
                    f"총 {len(pending_orders)}건 (status=pending)\n"
                    + "\n".join(lines),
                    critical=True,
                )

            if self.config.trading.get("mode") == "live":
                from core.order_executor import OrderExecutor

                executor = OrderExecutor(
                    self.config,
                    account_key=self.strategy_name,
                    live_gate_validated=self._live_gate_validated,
                )
                open_orders = executor.reconcile_open_orders_after_crash()
                open_order_status = getattr(executor, "last_open_order_reconcile_status", {}) or {}
                if open_order_status and open_order_status.get("checked") is False:
                    open_order_lookup_failed = True
                    self._restart_recovery_count += 1
                    reason = open_order_status.get("reason", "unknown")
                    broker_sync_skip_reason = reason
                    logger.warning("[복구] KIS 미체결 조회 실패 — 상태 확인 필요: {}", reason)
                    self.discord.send_message(
                        "⚠️ **[복구] KIS 미체결 조회 실패**\n"
                        f"reason={reason}\n"
                        "미체결 0건으로 간주하지 말고 KIS 잔고·미체결을 수동 확인하세요.",
                        critical=True,
                    )
                open_order_count = len(open_orders) if open_orders else 0
                if open_orders:
                    logger.warning("[복구] KIS 미체결 주문 {}건: {}", len(open_orders), open_orders)
                    parts = [
                        f"{x.get('symbol','?')} {x.get('remaining_qty','?')}주 "
                        f"({x.get('buy_sell','')}) @{x.get('order_price','')}"
                        for x in open_orders[:12]
                    ]
                    tail = f"\n… 외 {len(open_orders) - 12}건" if len(open_orders) > 12 else ""
                    self.discord.send_message(
                        "⚠️ **[복구] KIS 미체결 주문**\n"
                        f"{len(open_orders)}건 — 잔고 동기화로 체결분 반영 예정\n"
                        + "\n".join(parts)
                        + tail,
                        critical=True,
                    )

                try:
                    if open_order_lookup_failed:
                        logger.warning(
                            "[복구] KIS 미체결 조회 실패로 잔고 자동 보정 생략 — 대조만 수행"
                        )
                        result = self.portfolio.sync_with_broker(auto_correct=False)
                        broker_sync_mode = "check_only_auto_correct_skipped"
                    else:
                        result = self.portfolio.sync_with_broker(auto_correct=True)
                        broker_sync_mode = "auto_correct"
                    sync_ok = bool(result and result.get("ok"))
                except Exception as e:
                    logger.warning("[복구] KIS 잔고↔DB 동기화 실패: {}", e)
                    broker_sync_mode = "failed"
            else:
                logger.info("[복구] paper 모드 — KIS 미체결·잔고 동기화 생략")
                sync_ok = True  # paper에서는 동기화 불필요
                broker_sync_mode = "not_required"

            if self.trading_hours.is_market_open():
                self._last_monitor_time = None
                logger.info("[복구] 장중 재시작 — 모니터링 주기 타이머 초기화(다음 루프에서 즉시 실행 가능)")
            else:
                logger.info("[복구] 비장중 재시작 — 다음 거래일·장 개시까지 기존 스케줄로 대기")

        except Exception as e:
            logger.error("[복구] startup_recovery 처리 중 오류: {}", e)
        finally:
            # STARTUP_RECOVERY 이벤트 기록 (evidence 집계용)
            elapsed_s = (datetime.now() - recovery_start).total_seconds()
            try:
                import json as _json
                _log_op(
                    "STARTUP_RECOVERY",
                    f"startup recovery 완료: pending={pending_count}, open_orders={open_order_count}, sync={'ok' if sync_ok else 'fail'}, elapsed={elapsed_s:.1f}s",
                    severity="info",
                    strategy=self.strategy_name,
                    mode=self._mode,
                    detail={
                        "pending_failed_orders": pending_count,
                        "open_order_count": open_order_count,
                        "open_order_check": open_order_status,
                        "broker_sync_ok": sync_ok,
                        "broker_sync_mode": broker_sync_mode,
                        "broker_sync_auto_correct": broker_sync_mode == "auto_correct",
                        "broker_sync_skip_reason": broker_sync_skip_reason,
                        "elapsed_seconds": round(elapsed_s, 1),
                    },
                )
            except Exception:
                pass

    def run(self):
        """메인 루프 — 무한 반복으로 장 시간에 맞춰 자동 실행."""
        logger.info("🚀 자동 스케줄러 시작 (전략: {})", self.strategy_name)
        self.discord.send_message(f"🚀 퀀트 트레이더 스케줄러 시작\n전략: {self.strategy_name}")
        self.startup_recovery()

        try:
            while True:
                try:
                    now = datetime.now()
                    today = now.date()

                    if self._today != today:
                        self._today = today
                        self._pre_market_done = False
                        self._post_market_done = False
                        self._last_monitor_time = None
                        self._last_sync_broker_time = None
                        self._entry_candidates = []
                        self._loop_metrics = LoopMetrics()
                        self._last_signal_for_dashboard = {}
                        self._order_executor = None  # 새 거래일: fresh OrderBook
                        self._pilot_session = {
                            "active": False, "pilot_authorized": False,
                            "pilot_caps_snapshot": {}, "session_mode": "normal_paper",
                            "evidence_mode": "real_paper",
                        }
                        logger.info("📅 새로운 거래일: {}", today)
                        self._maybe_update_holidays()

                    if not self.trading_hours.is_trading_day():
                        self._sleep_until_next_trading_day()
                        continue

                    # 장전 헬스체크 (10분 주기)
                    self._maybe_run_healthcheck()

                    self._run_trading_day_phase(now)

                except Exception as loop_exc:
                    logger.exception(
                        "[Scheduler] 메인 루프 예외 — 30초 후 계속: {}",
                        loop_exc,
                    )
                    try:
                        self.discord.send_message(
                            f"⚠️ **[Scheduler]** 루프 예외(복구 진행): `{type(loop_exc).__name__}`",
                        )
                    except Exception:
                        pass

                time_mod.sleep(30)

        except KeyboardInterrupt:
            logger.info("⏹️ 스케줄러 종료 (Ctrl+C)")
            self.discord.send_message("⏹️ 퀀트 트레이더 스케줄러 종료")

    def _run_trading_day_phase(self, now: datetime) -> None:
        """거래일 루프 1회분: 장전(1회) → 장중 모니터링 → 장마감(15:35 이후 1회)."""
        if self.trading_hours.is_pre_market(now) and not self._pre_market_done:
            self._run_pre_market()
            self._pre_market_done = True
        elif self.trading_hours.is_market_open(now):
            if self._should_monitor():
                self._run_monitoring()
                self._last_monitor_time = now
        elif now.time() >= _POST_MARKET_START and not self._post_market_done:
            # 15:35 '이후'면 시각과 무관하게 그날 한 번 실행한다. 예전엔 hour==15만 봐서
            # 16시 이후 시작·재시작하거나 루프가 15:59를 넘겨 멈추면 그날 스냅샷·
            # 리포트·evidence·DB 백업이 조용히 사라졌다. 저녁에 켜도 그날 장마감을
            # 따라잡는다. _post_market_done은 날짜가 바뀔 때만 초기화된다.
            self._run_post_market()
            self._post_market_done = True
            from core.research_operations import launch_research_operations
            launch_research_operations("post_market")

    def _run_pre_market(self):
        """장전 준비: 데이터 수집 + 전략 분석."""
        logger.info("=" * 50)
        logger.info("📋 장전 준비 시작 ({})", datetime.now().strftime("%H:%M:%S"))
        logger.info("=" * 50)

        # 직전 거래일 provisional evidence finalize (장전에 benchmark 종가 확정)
        if self._is_paper_like_mode():
            self._finalize_evidence_for(self._previous_trading_day())

        try:
            from core.data_collector import DataCollector

            collector = DataCollector()
            strategy = self._get_strategy()
            watchlist = WatchlistManager(self.config).resolve()
            if not watchlist:
                logger.error("🚫 watchlist가 비어 있습니다. config/settings.yaml의 watchlist.symbols를 설정하세요.")
                raise RuntimeError("빈 watchlist — 스케줄러 실행 불가")
            self._entry_candidates = []

            from core.market_regime import check_market_regime
            regime_result = check_market_regime(self.config, collector)
            allow_buys = regime_result["allow_buys"]
            self._market_regime_scale = regime_result["position_scale"]

            # API 요청 사전 예측: 종목당 ~2건(데이터 수집 + 포지션 조회) 가정
            n_syms = len(watchlist)
            est_requests = n_syms * 2
            self._log_rate_limit_preflight(est_requests, n_syms, "장전 분석")

            signals = []
            for symbol in watchlist:
                try:
                    df = collector.fetch_stock(symbol)
                    if df.empty or len(df) < 30:
                        continue

                    _signal_time = datetime.now()
                    signal_info = strategy.generate_signal(df, symbol=symbol)
                    signal_info["symbol"] = symbol
                    signal_info["_signal_at"] = _signal_time
                    signals.append(signal_info)
                    self._maybe_record_dashboard_signal(signal_info, "pre_market")

                    if signal_info["signal"] != "HOLD":
                        self.discord.send_signal_alert(symbol, signal_info)
                        _log_op("SIGNAL", f"{signal_info['signal']} {symbol} score={signal_info.get('score', 0)}",
                                symbol=symbol, strategy=self.strategy_name, mode=self._mode)

                    if (
                        self.auto_entry
                        and allow_buys
                        and signal_info["signal"] == "BUY"
                        and not get_position(
                            symbol,
                            account_key=self.strategy_name,
                            mode=self._resolved_ledger_mode(),
                        )
                    ):
                        avg_vol = None
                        if "volume" in df.columns and not df["volume"].empty:
                            avg_vol = float(df["volume"].rolling(20, min_periods=1).mean().iloc[-1])
                        self._entry_candidates.append({
                            "symbol": symbol,
                            "price": signal_info.get("close", 0),
                            "atr": signal_info.get("atr"),
                            "score": signal_info.get("score", 0),
                            "_signal_at": signal_info.get("_signal_at"),
                            "reason": "pre-market candidate",
                            "avg_daily_volume": avg_vol,
                            "market_regime_scale": self._market_regime_scale,
                            "timestamp": datetime.now(),
                        })

                except Exception as e:
                    logger.error("종목 {} 장전 분석 실패: {}", symbol, e)

            logger.info(
                "장전 분석 완료: {}개 종목, 매수 신호 {}건, 진입 후보 {}건",
                len(signals),
                sum(1 for s in signals if s["signal"] == "BUY"),
                len(self._entry_candidates),
            )
            self._log_rate_limit_stats("장전 분석")

            source_warnings = collector.check_source_consistency(
                mode=getattr(self, "_trading_mode", "paper")
            )
            kis_symbols = collector.has_kis_fallback_symbols()
            if kis_symbols:
                msg = (
                    f"🚨 KIS 비수정주가 폴백 감지: {kis_symbols}. "
                    "이 종목들의 신호는 백테스트(수정주가)와 다른 기준으로 계산되었습니다. "
                    "pip install FinanceDataReader 후 allow_kis_fallback: false 설정 권장."
                )
                logger.error(msg)
                self.discord.send_message(msg, critical=True)
            elif source_warnings:
                for w in source_warnings:
                    logger.warning(w)

            self._log_basket_execution_owner()

        except Exception as e:
            logger.error("장전 준비 실패: {}", e)

    # =============================================================
    # KRX 거래일 기준 evidence 기록
    # =============================================================

    def _previous_trading_day(self, now: datetime | None = None) -> datetime | None:
        """now 직전의 KRX 거래일(주말·휴장일 제외). 달력 이상으로 못 찾으면 None.

        주말만 건너뛰면 추석·설·대체공휴일 같은 평일 휴장일이 '전일'로 잡혀 그 날짜의
        가짜 real_paper evidence가 만들어지고, 실제 직전 거래일은 영영 finalize되지 않는다.
        거래일 판정은 TradingHours(config/holidays.yaml)를 따른다 — 달력이 틀리면 이
        판정도 틀리므로 달력 수정은 tools/verify_trading_calendar.py로 검증한다.
        """
        day = (now or datetime.now()) - timedelta(days=1)
        for _ in range(_TRADING_DAY_LOOKBACK_DAYS):
            if self.trading_hours.is_trading_day(day):
                return day
            day -= timedelta(days=1)
        logger.warning(
            "최근 {}일 안에 KRX 거래일이 없습니다 — 거래일 달력(config/holidays.yaml) 확인 필요",
            _TRADING_DAY_LOOKBACK_DAYS,
        )
        return None

    def _is_evidence_trading_day(self, date: datetime | None, step: str) -> bool:
        """evidence 기록 대상 날짜가 KRX 거래일인지 확인하고, 아니면 경고 후 False."""
        if date is None:
            logger.warning("{}: 대상 거래일을 정하지 못해 evidence를 기록하지 않습니다", step)
            return False
        if self.trading_hours.is_trading_day(date):
            return True
        logger.warning(
            "{}: {}은 KRX 거래일이 아니어서 evidence를 기록하지 않습니다 "
            "(휴장일 기록은 execution_backed 가짜 거래일로 일수·샤프·승률을 왜곡한다)",
            step, date.strftime("%Y-%m-%d"),
        )
        return False

    def _finalize_evidence_for(self, date: datetime | None):
        """date(직전 거래일)의 provisional evidence를 final로 확정. 비거래일은 거부(None)."""
        if not self._is_evidence_trading_day(date, "전일 evidence finalize"):
            return None
        try:
            from core.paper_evidence import finalize_daily_evidence

            watchlist = WatchlistManager(self.config).resolve()
            result = finalize_daily_evidence(
                strategy=self.strategy_name,
                mode=self._mode,
                account_key=self.strategy_name,
                date=date,
                watchlist_symbols=watchlist,
            )
            if result:
                logger.info(
                    "전일 evidence finalized: {} bench={}",
                    date.strftime("%Y-%m-%d"), result.benchmark_status,
                )
            return result
        except Exception as fin_err:
            logger.warning("전일 evidence finalize 실패: {}", fin_err)
            return None

    def _collect_post_market_evidence(self, date: datetime):
        """장마감 evidence 수집(DailyEvidence JSONL + anomaly). 비거래일은 거부(None).

        pilot session이면 pilot provenance가 자동 전달된다.
        """
        if not self._is_evidence_trading_day(date, "장마감 evidence 수집"):
            return None
        try:
            from core.paper_evidence import collect_daily_evidence, generate_weekly_summary

            watchlist = WatchlistManager(self.config).resolve()
            ps = self._pilot_session
            result = collect_daily_evidence(
                strategy=self.strategy_name,
                mode=self._mode,
                account_key=self.strategy_name,
                date=date,
                watchlist_symbols=watchlist,
                evidence_mode=ps.get("evidence_mode", "real_paper"),
                pilot_authorized=ps.get("pilot_authorized", False),
                pilot_caps_snapshot=ps.get("pilot_caps_snapshot"),
            )
            logger.info(
                "Paper evidence 기록 완료 (전략: {}, session_mode: {})",
                self.strategy_name, ps.get("session_mode", "normal_paper"),
            )
            # pilot session artifact 저장
            if ps.get("active"):
                try:
                    from core.paper_pilot import save_pilot_session_artifact
                    save_pilot_session_artifact(
                        strategy=self.strategy_name,
                        date=date.strftime("%Y-%m-%d"),
                        pilot_session=ps,
                    )
                except Exception as artifact_err:
                    logger.warning("pilot session artifact 저장 실패: {}", artifact_err)
            # 금요일이면 evidence 기반 주간 요약도 생성
            if date.weekday() == 4:
                generate_weekly_summary(self.strategy_name)
            return result
        except Exception as ev_err:
            logger.warning("Paper evidence 기록 실패: {}", ev_err)
            return None

    def _get_kis_max_calls_per_sec(self) -> float:
        """KIS 설정 초당 호출 한도 (예상 소요 계산용). 실패 시 10."""
        try:
            from api.kis_api import KISApi
            v = float(KISApi().max_calls_per_sec)
            return v if v > 0 else 10.0
        except Exception:
            return 10.0

    def _log_monitoring_watchlist_preflight(self):
        """장중 루프 진입 전 워치리스트 규모·KIS 한도 대비 예상 API 소요(종목×2/초당한도) 로깅."""
        try:
            n = len(WatchlistManager(self.config).resolve())
        except Exception as e:
            logger.debug("워치리스트 조회 실패(프리플라이트 스킵): {}", e)
            return
        per_sec = self._get_kis_max_calls_per_sec()
        est_sec = (n * 2) / per_sec if per_sec > 0 else 0.0
        if n > 50:
            logger.error(
                "[Scheduler] 종목 {}개. 10분 루프 내 처리 불가능할 수 있습니다. "
                "예상 순수 API 소요 약 {:.1f}초 (종목×2요청 / 초당 {:.0f}건)",
                n, est_sec, per_sec,
            )
        elif n > 30:
            logger.warning(
                "[Scheduler] 종목 {}개. KIS API 분당 한도 초과 위험. "
                "예상 순수 API 소요 약 {:.1f}초 (종목×2요청 / 초당 {:.0f}건)",
                n, est_sec, per_sec,
            )

    def _maybe_record_dashboard_signal(self, signal_info: dict, source: str) -> None:
        """대시보드용 당일 신호 목록 (동일 종목·동일 신호·점수 반복 시 생략)."""
        try:
            sym = signal_info.get("symbol")
            if not sym:
                return
            sig = signal_info.get("signal", "HOLD")
            score = signal_info.get("score", 0)
            try:
                sk = round(float(score), 4)
            except (TypeError, ValueError):
                sk = 0.0
            key = (sig, sk)
            if self._last_signal_for_dashboard.get(sym) == key:
                return
            self._last_signal_for_dashboard[sym] = key
            from monitoring.dashboard_runtime_state import append_signal

            append_signal(sym, sig, score, strategy_name=self.strategy_name, source=source)
        except Exception as e:
            logger.debug("대시보드 신호 기록 스킵: {}", e)

    def _publish_dashboard_runtime_state(self, kis=None) -> None:
        """웹 대시보드용 JSON 갱신 (루프 지표·블랙스완·KIS rate limit)."""
        try:
            from monitoring.dashboard_runtime_state import merge_runtime

            patch = {
                "loop_metrics": self._loop_metrics.summary(),
                "blackswan": self.blackswan.status_snapshot(),
            }
            if kis is not None:
                try:
                    patch["kis_stats"] = kis.get_rate_limit_stats()
                except Exception:
                    patch["kis_stats"] = None
            merge_runtime(patch)
        except Exception as e:
            logger.debug("대시보드 런타임 저장 실패: {}", e)

    def _run_monitoring(self):
        """장중 모니터링: 진입 후보 실행 + 손절/익절 체크."""
        logger.debug("🔍 장중 모니터링 ({})", datetime.now().strftime("%H:%M:%S"))
        started_at = datetime.now()

        self._log_monitoring_watchlist_preflight()

        from api.kis_api import KISApi

        account_no = self.config.get_account_no(self.strategy_name)
        kis = KISApi(account_no=account_no)

        try:
            # 장중 시장 국면 재확인 (2시간마다)
            self._maybe_recheck_market_regime()

            live_entry_allowed = True
            if self.config.trading.get("mode") == "live":
                live_entry_allowed = self._maybe_sync_with_broker()

            # 기존 노출의 손절/블랙스완을 신규 진입보다 먼저 점검한다.
            # 급락 첫 사이클에서 선매수 후 손절하는 순서 역전을 막고,
            # 여기서 활성화된 cooldown이 아래 진입 가드에 즉시 반영된다.
            with PositionLock():
                self._check_exit_signals(kis=kis)

            # 쿨다운 해제 직후 → 즉시 신호 재평가 (반등 구간 포착)
            if self.blackswan.consume_cooldown_ended_flag():
                logger.info("블랙스완 쿨다운 해제 — 즉시 신호 재평가 트리거")
                self.discord.send_message("🔄 블랙스완 쿨다운 해제 — 신호 재평가 후 recovery 사이징으로 재진입 검토")
                if live_entry_allowed:
                    self._run_post_cooldown_rescan()
                else:
                    logger.warning(
                        "live 쿨다운 해제 후 재진입 스캔 보류 — KIS 잔고 크로스체크 미통과: {}",
                        self._last_broker_sync_message or "unknown",
                    )

            if self.auto_entry and self._entry_candidates and not self.blackswan.is_on_cooldown():
                if live_entry_allowed:
                    # 진입 블록 예외가 이후 동적 손절가 갱신/재스캔까지
                    # 전파되지 않도록 별도 try로 감싼다.
                    try:
                        with PositionLock():
                            self._execute_entry_candidates()
                    except Exception as entry_err:
                        logger.error("신규 진입 실행 실패 — exit 점검은 계속 진행: {}", entry_err)
                    if (
                        self.config.trading.get("mode") == "live"
                        and self._last_broker_sync_ok is False
                    ):
                        live_entry_allowed = False
                else:
                    logger.warning(
                        "live 신규 진입 후보 실행 보류 — KIS 잔고 크로스체크 미통과: {}",
                        self._last_broker_sync_message or "unknown",
                    )

            # 장중 보유 종목 동적 손절가 업데이트 (ATR 변화 반영)
            self._update_dynamic_stop_losses()

            # 장중 신호 재평가: 보유하지 않은 워치리스트 종목에서 새 진입 기회 탐색
            if self.auto_entry and not self.blackswan.is_on_cooldown():
                if live_entry_allowed:
                    self._rescan_for_new_entries()
                else:
                    logger.warning(
                        "live 신규 진입 재스캔 보류 — KIS 잔고 크로스체크 미통과: {}",
                        self._last_broker_sync_message or "unknown",
                    )

            if self.blackswan.is_on_cooldown():
                logger.warning("블랙스완 쿨다운 중 — 신규 매수만 스킵 (손절/익절은 정상 동작)")
        except Exception as e:
            logger.error("장중 모니터링 실패: {}", e)
        finally:
            elapsed = (datetime.now() - started_at).total_seconds()

            soft = int(self.monitor_interval * 0.8)
            if soft >= 60 and elapsed > soft:
                logger.warning(
                    "[Scheduler] 루프 실행 시간 {:.1f}초 경고. {}초(모니터 주기의 80%) 초과 — 10분 한도에 근접.",
                    elapsed,
                    soft,
                )
                self.discord.send_message(
                    f"⚠️ **[Scheduler]** 장중 루프 **{elapsed:.1f}초** 소요 "
                    f"({soft}초 = 주기 {self.monitor_interval:.0f}초의 80% 초과). "
                    "다음 루프가 주기 한도에 가까워질 수 있습니다.",
                )

            self._loop_metrics.record_success(elapsed, self.monitor_interval)
            self._publish_dashboard_runtime_state(kis=kis)

            if elapsed > self.monitor_interval:
                self._skip_next_monitor_cycle = True
                self._loop_metrics.record_skip()
                logger.warning(
                    "⚠️ 장중 루프가 {}초 소요되어 다음 모니터링 사이클을 1회 스킵합니다. (안전: 10분 초과 시 다음 루프 생략) "
                    "[LoopMetrics] 10분 초과(timeout) 1회 기록",
                    int(elapsed),
                )

            if self._loop_metrics.consecutive_skips >= self.MAX_CONSECUTIVE_SKIPS:
                msg = (
                    f"🚨 루프 연속 스킵 {self._loop_metrics.consecutive_skips}회 — "
                    f"시스템 지연 의심. 최근 루프 {elapsed:.0f}초 소요."
                )
                logger.error(msg)
                self.discord.send_message(msg, critical=True)

            if self._loop_metrics.total_loops % 6 == 0:
                logger.info("📊 루프 지표: {}", self._loop_metrics.summary())

    def _maybe_recheck_market_regime(self):
        """장중 2시간마다 시장 국면을 재확인하여 기존 포지션 규모 조정 권고."""
        interval_sec = 7200  # 2시간
        now = datetime.now()
        if self._last_regime_check_time is not None:
            elapsed = (now - self._last_regime_check_time).total_seconds()
            if elapsed < interval_sec:
                return
        self._last_regime_check_time = now
        try:
            from core.data_collector import DataCollector
            from core.market_regime import check_market_regime

            regime_result = check_market_regime(self.config, DataCollector())
            new_scale = regime_result["position_scale"]
            if new_scale < self._market_regime_scale:
                logger.warning(
                    "장중 시장 국면 악화 감지: 포지션 스케일 {:.0f}% → {:.0f}%",
                    self._market_regime_scale * 100, new_scale * 100,
                )
                self.discord.send_message(
                    f"⚠️ 장중에 시장이 더 나빠졌습니다.\n"
                    f"새로 사는 금액을 평소의 {self._market_regime_scale*100:.0f}%에서 {new_scale*100:.0f}%로 줄입니다.\n"
                    f"들고 있는 종목도 확인하세요.",
                )
            self._market_regime_scale = new_scale
        except Exception as e:
            logger.debug("장중 국면 재확인 실패: {}", e)

    def _maybe_sync_with_broker(self) -> bool:
        """
        live 모드에서 주기적으로 KIS 잔고와 DB 포지션을 크로스체크한다.

        Returns:
            신규 진입을 진행해도 되는지 여부. 최근 동기화가 실패/불일치면
            다음 성공 확인 전까지 신규 BUY 계열 동작을 보류한다.
        """
        interval_min = int(self.config.trading.get("sync_broker_interval_minutes", 30))
        now = datetime.now()
        if self._last_sync_broker_time is not None:
            elapsed = (now - self._last_sync_broker_time).total_seconds()
            if elapsed < interval_min * 60:
                if self._last_broker_sync_ok is not False:
                    return True
                logger.info(
                    "이전 KIS 잔고 크로스체크 미통과 상태 — 신규 진입 재개 전 재확인"
                )
        self._last_sync_broker_time = now
        try:
            result = self.portfolio.sync_with_broker()
            ok = bool(result and result.get("ok"))
            self._last_broker_sync_ok = ok
            self._last_broker_sync_message = (
                result.get("message", "") if isinstance(result, dict) else ""
            )
            if not ok:
                logger.warning(
                    "장중 KIS 잔고 크로스체크 미통과 — 신규 진입 보류: {}",
                    self._last_broker_sync_message or result,
                )
            return ok
        except Exception as e:
            logger.warning("장중 KIS 잔고 크로스체크 실패: {}", e)
            self._last_broker_sync_ok = False
            self._last_broker_sync_message = f"broker_sync_exception: {e}"
            return False

    def _run_post_cooldown_rescan(self):
        """블랙스완 쿨다운 해제 직후: 워치리스트 전 종목을 재스캔해 진입 후보를 다시 채운다."""
        try:
            from core.data_collector import DataCollector

            collector = DataCollector()
            strategy = self._get_strategy()
            watchlist = WatchlistManager(self.config).resolve()
            new_candidates = []

            for symbol in watchlist:
                try:
                    df = collector.fetch_stock(symbol)
                    if df.empty or len(df) < 30:
                        continue
                    signal_info = strategy.generate_signal(df, symbol=symbol)
                    if signal_info.get("signal") == "BUY" and not get_position(
                        symbol,
                        account_key=self.strategy_name,
                        mode=self._resolved_ledger_mode(),
                    ):
                        avg_vol = None
                        if "volume" in df.columns and not df["volume"].empty:
                            avg_vol = float(df["volume"].rolling(20, min_periods=1).mean().iloc[-1])
                        signal_info["symbol"] = symbol
                        self._maybe_record_dashboard_signal(signal_info, "post_cooldown_rescan")
                        # timestamp가 없으면 30분 경과 후보 폐기가 적용되지 않고(기본값
                        # now), _signal_at이 없으면 신호→주문 지연이 기록되지 않는다.
                        # 국면 스케일은 다른 후보들처럼 신호 시점 값(장전·2시간 재확인)을 쓴다.
                        signal_time = datetime.now()
                        new_candidates.append({
                            "symbol": symbol,
                            "price": signal_info.get("close", 0),
                            "atr": signal_info.get("atr"),
                            "score": signal_info.get("score", 0),
                            "_signal_at": signal_time,
                            "reason": "post-cooldown rescan",
                            "avg_daily_volume": avg_vol,
                            "market_regime_scale": self._market_regime_scale,
                            "timestamp": signal_time,
                        })
                except Exception as e:
                    logger.debug("쿨다운 후 재스캔 {} 실패: {}", symbol, e)

            if new_candidates:
                self._entry_candidates.extend(new_candidates)
                logger.info("쿨다운 해제 재스캔: {}개 매수 후보 추가 (recovery 사이징 적용 예정)", len(new_candidates))
            else:
                logger.info("쿨다운 해제 재스캔: 매수 신호 종목 없음")
        except Exception as e:
            logger.error("쿨다운 해제 재스캔 실패: {}", e)

    def _execute_entry_candidates(self):
        """
        장전 분석에서 쌓인 BUY 후보를 장중 첫 사이클에 실행.
        30분 이상 경과한 후보는 폐기하고, 현재 시그널을 재검증한다.
        """
        if not self._entry_candidates:
            return

        from core.data_collector import DataCollector
        from core.market_regime import check_market_regime

        collector = DataCollector()
        regime_result = check_market_regime(self.config, collector)
        if not regime_result["allow_buys"]:
            logger.info(
                "시장 국면 [bearish] — 200일선 이탈 + 단기 모멘텀 하락 → 신규 매수 전면 중단, 진입 후보 실행 생략"
            )
            self._entry_candidates = []
            return
        regime_scale = regime_result["position_scale"]

        # Paper preflight critical fail 체크
        if self._is_paper_like_mode():
            try:
                from core.paper_preflight import load_preflight_status
                pf = load_preflight_status(self.strategy_name, strict=True)
                if pf is None:
                    logger.warning("Preflight 상태 없음 — 신규 진입 차단: {}", self.strategy_name)
                    _log_op(
                        "PREFLIGHT_BLOCK",
                        "entry blocked: preflight status missing",
                        severity="warning",
                        strategy=self.strategy_name,
                        mode=self._mode,
                        detail={"strategy": self.strategy_name},
                    )
                    self._entry_candidates = []
                    return
                if pf.overall == "fail":
                    logger.warning("Preflight FAIL — 신규 진입 차단: {}", self.strategy_name)
                    _log_op(
                        "PREFLIGHT_BLOCK",
                        f"entry blocked by preflight fail: {'; '.join(pf.block_reasons)}",
                        severity="warning",
                        strategy=self.strategy_name,
                        mode=self._mode,
                    )
                    self._entry_candidates = []
                    return
            except Exception as e:
                logger.warning("Preflight 상태 조회 실패 — 신규 진입 차단: {}", e)
                _log_op(
                    "PREFLIGHT_BLOCK",
                    f"entry blocked: preflight status unavailable: {e}",
                    severity="warning",
                    strategy=self.strategy_name,
                    mode=self._mode,
                    detail={"error": str(e), "strategy": self.strategy_name},
                )
                self._entry_candidates = []
                return

        # Paper runtime state 체크: state에 따라 주문 허용/차단
        # pilot override: blocked_insufficient_evidence라도 pilot auth가 있으면 제한 허용
        if self._is_paper_like_mode():
            try:
                from core.paper_runtime import get_paper_runtime_state, explain_paper_block_reason
                rt_state = get_paper_runtime_state(self.strategy_name)
                if "entry" not in rt_state.allowed_actions:
                    # pilot override 확인
                    pilot_allowed = False
                    try:
                        from core.paper_pilot import check_pilot_entry
                        pilot_check = check_pilot_entry(self.strategy_name)
                        if pilot_check.allowed:
                            pilot_allowed = True
                            # pilot session context 저장 — post-market evidence에 자동 전달
                            self._pilot_session = {
                                "active": True,
                                "pilot_authorized": True,
                                "pilot_caps_snapshot": pilot_check.caps_snapshot or {},
                                "session_mode": "pilot_paper",
                                "evidence_mode": "pilot_paper",
                            }
                            logger.info(
                                "Paper pilot ALLOWED: {} (remaining orders={}, exposure={})",
                                self.strategy_name,
                                pilot_check.remaining_orders,
                                pilot_check.remaining_exposure,
                            )
                            _log_op(
                                "PILOT_ENTRY_ALLOWED",
                                f"pilot override: {pilot_check.reason}",
                                severity="info",
                                strategy=self.strategy_name,
                                mode=self._mode,
                                detail=pilot_check.caps_snapshot,
                            )
                    except Exception:
                        pass

                    if not pilot_allowed:
                        block_detail = explain_paper_block_reason(self.strategy_name)
                        logger.warning(
                            "Paper runtime [{}] — 신규 진입 차단: {}",
                            rt_state.state, block_detail,
                        )
                        self.discord.send_message(
                            f"🔒 **Paper {rt_state.state.upper()}** ({self.strategy_name})\n{block_detail}",
                            critical=True,
                        )
                        _log_op(
                            "RUNTIME_BLOCK",
                            f"entry blocked: {block_detail}",
                            severity="warning",
                            strategy=self.strategy_name,
                            mode=self._mode,
                            detail={
                                "state": rt_state.state,
                                "strategy": self.strategy_name,
                                "evidence_date": rt_state.evidence_date,
                                "benchmark_final_ratio": rt_state.metrics.get("recent_final_ratio"),
                                "anomaly_count": rt_state.metrics.get("recent_anomaly_count", 0),
                                "allowed_actions": rt_state.allowed_actions,
                                "reasons": rt_state.reasons,
                            },
                        )
                        self._entry_candidates = []
                        return
            except Exception as e:
                logger.warning("Paper runtime state 조회 실패 — 신규 진입 차단: {}", e)
                _log_op(
                    "RUNTIME_BLOCK",
                    f"entry blocked: runtime state unavailable: {e}",
                    severity="warning",
                    strategy=self.strategy_name,
                    mode=self._mode,
                    detail={"error": str(e), "strategy": self.strategy_name},
                )
                self._entry_candidates = []
                return

        executor = self._get_or_create_executor()
        strategy = self._get_strategy()
        remaining = []
        now = datetime.now()
        stale_minutes = 30  # 30분 이상 경과한 후보는 폐기

        candidates = list(self._entry_candidates)
        for idx, candidate in enumerate(candidates):
            symbol = candidate["symbol"]
            if get_position(
                symbol,
                account_key=self.strategy_name,
                mode=self._resolved_ledger_mode(),
            ):
                continue

            # 오래된 후보 폐기
            candidate_time = candidate.get("timestamp", now)
            if (now - candidate_time).total_seconds() > stale_minutes * 60:
                logger.info("종목 {} 진입 후보 폐기 ({}분 초과)", symbol, stale_minutes)
                continue

            # 시그널 재검증: 현재 데이터로 BUY 시그널 유효한지 재확인
            try:
                df = collector.fetch_stock(symbol)
                if df.empty or len(df) < 30:
                    logger.info("종목 {} 진입 후보 폐기 (데이터 부족)", symbol)
                    continue
                signal_info = strategy.generate_signal(df, symbol=symbol)
                if signal_info.get("signal") != "BUY":
                    logger.info(
                        "종목 {} 진입 후보 폐기 (시그널 재검증 실패: {} → {})",
                        symbol, "BUY", signal_info.get("signal", "HOLD"),
                    )
                    continue
                # 재검증 통과 — 현재 가격으로 업데이트
                candidate["price"] = signal_info.get("close", candidate["price"])
                candidate["atr"] = signal_info.get("atr", candidate.get("atr"))
                candidate["score"] = signal_info.get("score", candidate.get("score", 0))
            except Exception as e:
                logger.warning("종목 {} 시그널 재검증 실패 — 이번 루프 진입 보류: {}", symbol, e)
                _log_op(
                    "ENTRY_REVALIDATION_BLOCK",
                    f"entry candidate skipped: signal revalidation failed for {symbol}",
                    severity="warning",
                    symbol=symbol,
                    strategy=self.strategy_name,
                    mode=self._mode,
                    detail={
                        "symbol": symbol,
                        "error": str(e),
                        "candidate_reason": candidate.get("reason", "auto-entry"),
                    },
                )
                remaining.append(candidate)
                continue

            summary = self.portfolio.get_portfolio_summary()
            scale = candidate.get("market_regime_scale", regime_scale)
            # 블랙스완 recovery 기간 중이면 추가 축소
            bs_scale = self.blackswan.get_recovery_scale()
            scale = scale * bs_scale
            adjusted_capital = summary["total_value"] * scale
            adjusted_cash = summary["cash"] * scale
            if scale < 1.0:
                parts = []
                if regime_scale < 1.0:
                    parts.append(f"시장 국면 {regime_scale*100:.0f}%")
                if bs_scale < 1.0:
                    parts.append(f"블랙스완 recovery {bs_scale*100:.0f}%")
                logger.info("{} 포지션 사이징 {:.0f}%로 축소 ({})", symbol, scale * 100, " + ".join(parts))
            result = executor.execute_buy(
                symbol=symbol,
                price=candidate["price"],
                capital=adjusted_capital,
                available_cash=adjusted_cash,
                current_invested=summary["current_value"],
                atr=candidate.get("atr"),
                signal_score=candidate.get("score", 0),
                reason=candidate.get("reason", "auto-entry"),
                strategy=self.strategy_name,
                avg_daily_volume=candidate.get("avg_daily_volume"),
                signal_at=candidate.get("_signal_at"),
            )
            if result.get("success"):
                self.discord.send_trade_alert(result)
            elif result.get("requires_reconcile") or result.get("order_pending"):
                reason = result.get("reason", "live order requires reconcile")
                self._last_broker_sync_ok = False
                self._last_broker_sync_message = f"live order pending reconcile: {symbol} {reason}"
                logger.warning(
                    "live 주문 체결 확인 보류 — 남은 신규 진입 중단: {} reason={}",
                    symbol,
                    reason,
                )
                _log_op(
                    "LIVE_RECONCILE_BLOCK",
                    f"entry loop halted: {symbol} requires broker reconciliation",
                    severity="warning",
                    symbol=symbol,
                    strategy=self.strategy_name,
                    mode=self._mode,
                    detail={
                        "symbol": symbol,
                        "reason": reason,
                        "order_id": result.get("order_id"),
                        "broker_order_id": result.get("broker_order_id"),
                        "order_status": result.get("order_status"),
                        "execution_check": result.get("execution_check"),
                        "remaining_candidates": len(candidates) - idx - 1,
                    },
                )
                try:
                    self.discord.send_message(
                        "⚠️ **live 주문 체결 확인 보류**\n"
                        f"{symbol} 주문이 브로커에서 접수됐지만 체결 확인이 끝나지 않았습니다.\n"
                        "잔고 동기화 전까지 이번 루프의 남은 신규 진입을 중단합니다.",
                        critical=True,
                    )
                except Exception as e:
                    logger.debug("live reconcile 보류 알림 실패: {}", e)
                remaining.extend(candidates[idx + 1:])
                break
            else:
                remaining.append(candidate)

        self._entry_candidates = remaining

    def _check_exit_signals(self, kis=None):
        """포지션 순회: 블랙스완, 갭다운, 최대 보유 기간, 손절/익절/트레일링 스탑."""
        from api.kis_api import KISApi

        executor = self._get_or_create_executor()
        account_no = self.config.get_account_no(self.strategy_name)
        if kis is None:
            kis = KISApi(account_no=account_no)
        positions = get_all_positions(
            account_key=self.strategy_name,
            mode=self._resolved_ledger_mode(),
        )
        today = datetime.now().date()
        max_holding_days = (
            self.config.risk_params.get("position_limits", {}) or {}
        ).get("max_holding_days", 0)

        gap_cfg = (self.config.risk_params or {}).get("gap_risk", {})
        gap_enabled = gap_cfg.get("enabled", False)
        gap_down_threshold = float(gap_cfg.get("gap_down_threshold", -0.03))

        def _record_price_block(symbol: str, reason: str) -> None:
            logger.warning(reason)
            _log_op(
                "PRICE_DATA_BLOCK",
                reason,
                severity="warning",
                symbol=symbol,
                strategy=self.strategy_name,
                mode=self._mode,
            )

        for pos in positions:
            try:
                price_info = kis.get_current_price(pos.symbol)
                if not price_info:
                    _record_price_block(
                        pos.symbol,
                        f"현재가 미수신: {pos.symbol} exit 판단 보류",
                    )
                    continue

                try:
                    current_price = float(price_info.get("price", 0))
                except (TypeError, ValueError):
                    current_price = 0.0
                if not math.isfinite(current_price) or current_price <= 0:
                    _record_price_block(
                        pos.symbol,
                        f"현재가 확인 실패: {pos.symbol} exit 판단 보류",
                    )
                    continue

                try:
                    prev_close = float(price_info.get("prev_close", pos.avg_price) or 0)
                except (TypeError, ValueError):
                    prev_close = 0.0

                # 심각한 급락은 gap 청산보다 먼저 판정해 cooldown을 반드시
                # 활성화한다. gap 분기가 continue하면 -5% 이하에서 BlackSwan
                # 검사가 영원히 도달불가였던 순서 결함을 막는다.
                bs_result = self.blackswan.check_stock(
                    pos.symbol,
                    current_price,
                    prev_close,
                )
                if bs_result["triggered"]:
                    self.discord.send_message(
                        f"🚨 블랙스완 발동!\n{bs_result['reason']}",
                        critical=True,
                    )
                    _log_op(
                        "BLACKSWAN",
                        bs_result["reason"],
                        severity="critical",
                        symbol=pos.symbol,
                        strategy=self.strategy_name,
                        mode=self._mode,
                    )
                    executor.execute_sell(
                        pos.symbol,
                        current_price,
                        reason="블랙스완 긴급 매도",
                        strategy=self.strategy_name,
                    )
                    continue

                # 갭다운은 '시가 vs 전일 종가'로만 판정한다. 현재가를 쓰면
                # 장중 -3% 하락도 갭다운으로 오인해 불필요한 긴급 청산을 낸다.
                try:
                    open_price = float(price_info.get("open", 0) or 0)
                except (TypeError, ValueError):
                    open_price = 0.0
                if (
                    gap_enabled
                    and prev_close > 0
                    and math.isfinite(open_price)
                    and open_price > 0
                ):
                    gap_pct = (open_price - prev_close) / prev_close
                    if gap_pct <= gap_down_threshold:
                        logger.warning(
                            "갭다운 청산 발동: {} 시가 갭 {:.1f}% (기준 {:.0f}%)",
                            pos.symbol,
                            gap_pct * 100,
                            gap_down_threshold * 100,
                        )
                        result = executor.execute_sell(
                            pos.symbol, current_price,
                            reason=f"갭다운 {gap_pct*100:.1f}% 즉시 청산",
                            strategy=self.strategy_name,
                        )
                        if result.get("success"):
                            self.discord.send_message(
                                f"🚨 갭다운 청산: {pos.symbol} {gap_pct*100:.1f}%",
                                critical=True,
                            )
                            self.discord.send_trade_alert(result)
                        continue

                # 최대 보유 기간 초과 시 신호 없어도 강제 정리 (물리는 상황 방지)
                if max_holding_days > 0 and getattr(pos, "bought_at", None):
                    bought_date = pos.bought_at.date() if hasattr(pos.bought_at, "date") else pos.bought_at
                    holding_days = (today - bought_date).days
                    if holding_days >= max_holding_days:
                        result = executor.execute_sell(
                            pos.symbol, current_price,
                            reason=f"최대 보유 기간({max_holding_days}일) 도달 강제 정리 (보유 {holding_days}일)",
                            strategy=self.strategy_name,
                        )
                        if result.get("success"):
                            self.discord.send_trade_alert(result)
                        continue

                check = executor.check_stop_loss_take_profit(pos.symbol, current_price)
                if check["action"]:
                    _log_op("SL_TP", f"{check['action']} {pos.symbol} @ {current_price:,.0f}",
                            severity="warning", symbol=pos.symbol, strategy=self.strategy_name, mode=self._mode)
                    sell_qty = check.get("partial_qty")
                    result = executor.execute_sell(
                        pos.symbol, current_price,
                        quantity=sell_qty,
                        reason=check["action"],
                        strategy=self.strategy_name,
                    )
                    if result.get("success"):
                        self.discord.send_trade_alert(result)

            except Exception as e:
                logger.error("종목 {} 모니터링 실패: {}", pos.symbol, e)

    def _collect_snapshot_prices(self) -> dict[str, float]:
        """보유 종목 전부의 현재가를 수집한다.

        한 종목이라도 가격을 확인하지 못하면 불완전한 NAV 스냅샷을 만들지
        않도록 예외를 발생시킨다.
        """
        positions = get_all_positions(
            account_key=self.strategy_name,
            mode=self._resolved_ledger_mode(),
        )
        if not positions:
            return {}

        from api.kis_api import KISApi

        account_no = self.config.get_account_no(self.strategy_name)
        kis = KISApi(account_no=account_no)
        prices: dict[str, float] = {}
        for position in positions:
            symbol = str(getattr(position, "symbol", "") or "").strip()
            if not symbol:
                raise RuntimeError("빈 종목코드가 포지션 장부에 포함되어 있습니다")
            price_info = kis.get_current_price(symbol)
            try:
                price = float((price_info or {}).get("price"))
            except (AttributeError, TypeError, ValueError):
                price = 0.0
            if not math.isfinite(price) or price <= 0:
                raise RuntimeError(
                    f"{symbol} 현재가를 확인하지 못해 장마감 스냅샷을 중단합니다"
                )
            prices[symbol] = price
        return prices

    def _run_post_market(self):
        """장마감: 일일 리포트 저장 및 발송."""
        logger.info("=" * 50)
        logger.info("📊 장마감 리포트 ({})", datetime.now().strftime("%H:%M:%S"))
        logger.info("=" * 50)

        try:
            snapshot_prices = self._collect_snapshot_prices()
            if not self.portfolio.save_daily_snapshot(snapshot_prices):
                raise RuntimeError("검증된 시장가격으로 포트폴리오 스냅샷을 저장하지 못했습니다")
            summary = self.portfolio.get_portfolio_summary(snapshot_prices)
            trade_summary = get_daily_trade_summary(
                mode=self.config.trading.get("mode", "paper"),
                account_key=self.strategy_name,
            )

            report_text = (
                f"총 평가금 {summary['total_value']:,.0f}원 | "
                f"현금 {summary['cash']:,.0f}원 | "
                f"실현손익 {summary['realized_pnl']:,.0f}원 | "
                f"미실현손익 {summary['unrealized_pnl']:,.0f}원 | "
                f"당일 매매 {trade_summary['total_trades']}건"
            )
            diag_formatted: list[str] = []
            try:
                diag_lines = diagnose_live_post_market(
                    mode=self.config.trading.get("mode", "paper"),
                    account_key=self.strategy_name,
                    today=datetime.now(),
                )
                diag_formatted = [d.formatted() for d in diag_lines]
                report_text += "\n\n[전략 진단]\n" + "\n".join(diag_formatted)
            except Exception as diag_err:
                logger.warning("전략 진단 스킵: {}", diag_err)
            save_daily_report(
                date=datetime.now(),
                total_trades=trade_summary["total_trades"],
                buy_count=trade_summary["buy_count"],
                sell_count=trade_summary["sell_count"],
                realized_pnl=trade_summary["realized_pnl"],
                unrealized_pnl=summary["unrealized_pnl"],
                total_commission=trade_summary["total_commission"],
                total_tax=trade_summary["total_tax"],
                winning_trades=trade_summary["winning_trades"],
                losing_trades=trade_summary["losing_trades"],
                report_text=report_text,
                account_key=self.strategy_name,
            )

            self.discord.send_daily_report({
                "total_value": summary["total_value"],
                "cash": summary["cash"],
                "daily_return": self._report_daily_return(),
                "cumulative_return": summary["total_return"],
                "mdd": summary["mdd"],
                "position_count": summary["position_count"],
                "total_trades": trade_summary["total_trades"],
                "strategy_diagnosis": diag_formatted,
            })

            # live 모드: 장마감 시 KIS 잔고와 DB 크로스체크 후 백업 (SQLite 손상 대비)
            if self.config.trading.get("mode") == "live":
                try:
                    self.portfolio.sync_with_broker()
                except Exception as sync_err:
                    logger.warning("장마감 KIS 크로스체크 실패: {}", sync_err)
            try:
                from database.backup import run_daily_backup
                run_daily_backup(self.config)
            except Exception as backup_err:
                logger.warning("DB 백업 스킵/실패: {}", backup_err)

            # paper 모드: 장마감 시 Paper Evidence 수집 + 실전 전환 준비 자동 평가 + 주간 리포트
            if self._is_paper_like_mode():
                self._check_live_readiness()
                # 금요일이면 주간 리포트 자동 생성
                if datetime.now().weekday() == 4:
                    try:
                        from monitoring.paper_monitor import WeeklyReportGenerator
                        gen = WeeklyReportGenerator(self.config, account_key=self.strategy_name)
                        report = gen.generate(weeks_back=1)
                        gen.save(report)
                        logger.info("📊 주간 paper 리포트 자동 생성 완료")
                    except Exception as wr_err:
                        logger.warning("주간 리포트 생성 실패: {}", wr_err)

                # Paper evidence 수집 (DailyEvidence JSONL 누적 + anomaly 기록)
                # pilot session이면 자동으로 pilot provenance가 전달됨. 비거래일은 거부.
                self._collect_post_market_evidence(datetime.now())

                # 당일 executor + pilot session 리셋 (다음 날 fresh)
                self._order_executor = None
                self._pilot_session = {
                    "active": False, "pilot_authorized": False,
                    "pilot_caps_snapshot": {}, "session_mode": "normal_paper",
                    "evidence_mode": "real_paper",
                }

            # 일일 루프 모니터링 지표 기록
            metrics = self._loop_metrics.summary()
            logger.info("📊 일일 루프 지표: {}", metrics)
            if metrics["total_loops"] > 0 or metrics["total_skips"] > 0:
                self.discord.send_message(
                    "📊 **오늘 루프 지표**\n"
                    f"실행 {metrics['total_loops']}회 | 스킵 {metrics['total_skips']}회\n"
                    f"평균 소요 {metrics['avg_elapsed_s']}초 | 최대 소요 {metrics['max_elapsed_s']}초\n"
                    f"8분 초과(경고) {metrics['loops_over_8min']}회 | "
                    f"10분 초과(timeout) {metrics['loops_over_10min']}회"
                )

            logger.info("장마감 리포트 저장 및 발송 완료")

        except Exception as e:
            logger.error("장마감 리포트 실패: {}", e)

    def _report_daily_return(self) -> float | None:
        """직전 스냅샷 대비 일간 수익률(%) — 일일 CLI 리포트(main.py)와 같은 TWR 산식.

        예전 스케줄러 리포트는 일간 수익률을 0으로 하드코딩해 매일 '일간 0.00%'였다.
        입금·출금은 수익이 아니므로 직전 스냅샷의 실제 측정 시각(created_at) 이후
        현금 흐름을 분모에 더해 중화한다(twr_period_return). 스냅샷이 2개 미만이거나
        계산에 실패하면 None — 리포트에는 0.00%가 아니라 '—'로 나온다. 실패는 리포트
        발송을 막지 않되 경고로 남긴다.
        """
        try:
            import pandas as pd

            from core.portfolio_manager import twr_period_return
            from database.repositories import (
                get_cash_flow_total_between,
                get_portfolio_snapshots,
            )

            mode = self._resolved_ledger_mode()
            snaps = get_portfolio_snapshots(days=7, account_key=self.strategy_name, mode=mode)
            if snaps is None or len(snaps) < 2:
                return None
            ordered = snaps.sort_values("date")
            prev_total = float(ordered["total_value"].iloc[-2])
            last_total = float(ordered["total_value"].iloc[-1])
            if prev_total <= 0:
                return None
            # 유입 경계는 자정 귀속(date)이 아니라 실제 측정 시각(created_at) — 직전
            # 스냅샷 '이전'의 같은 날 입금을 이중으로 중화하지 않게.
            boundary = ordered["created_at"].iloc[-2] if "created_at" in ordered.columns else None
            if boundary is None or pd.isna(boundary):
                boundary = ordered["date"].iloc[-2]
            if hasattr(boundary, "to_pydatetime"):
                boundary = boundary.to_pydatetime()
            flow = get_cash_flow_total_between(
                self.strategy_name, boundary, datetime.now(), mode=mode,
            )
            return twr_period_return(prev_total, last_total, flow) * 100
        except Exception as exc:
            logger.warning("일간 수익률 계산 실패 — 리포트에는 '—'로 표기: {}", exc)
            return None

    def _check_live_readiness(self):
        """paper 모드 장마감 시 실전 전환 준비 자동 평가."""
        readiness_cfg = (
            self.config.risk_params.get("paper_backtest_compare", {})
            .get("live_readiness", {})
        )
        if not readiness_cfg.get("auto_check_in_scheduler", True):
            return
        try:
            from datetime import timedelta
            from backtest.paper_compare import check_live_readiness

            end_date = datetime.now()
            start_date = end_date - timedelta(days=30)
            result = check_live_readiness(
                start_date=start_date,
                end_date=end_date,
                strategy_name=self.strategy_name,
                config=self.config,
            )
            if result["ready"]:
                logger.info("✅ 실전 전환 준비 완료 — {}", result["message"])
                if readiness_cfg.get("notify_on_ready", True):
                    self.discord.send_embed(
                        "✅ 실전 전환 준비 완료",
                        result["message"],
                        color=0x2ECC71,
                        fields=[
                            {"name": "방향성 일치율", "value": f"{result['direction_agreement_pct']:.1f}%", "inline": True},
                            {"name": "수익률 차이", "value": f"{result.get('return_diff_pct', 0):.1f}%", "inline": True},
                            {"name": "거래일수", "value": f"{result['trading_days']}일", "inline": True},
                        ],
                    )
            else:
                logger.info("⏳ 실전 전환 기준 미달 — {}", result["message"])
        except Exception as e:
            logger.warning("실전 전환 준비 평가 실패: {}", e)

    def _get_adaptive_interval(self) -> float:
        """
        적응형 모니터링 주기 (과매매 방지).
        - 장 시작/종료 부근 (09:00~10:30, 14:30~15:30): 10분 (빠른 반응)
        - 장중 안정 시간대 (10:30~14:30): 20분 (과매매 방지)
        """
        now = datetime.now()
        ct = now.time()
        from datetime import time
        # 장 초반·마감 부근: 10분
        if ct < time(10, 30) or ct >= time(14, 30):
            return 600.0
        # 장중 안정 구간: 20분
        return 1200.0

    def _should_monitor(self) -> bool:
        """모니터링 주기 확인. 적응형 주기 사용. 이전 루프 10분 초과 시 다음 사이클 스킵."""
        if self._skip_next_monitor_cycle:
            self._skip_next_monitor_cycle = False
            self._loop_metrics.record_skip()
            logger.warning("이전 장중 루프 지연으로 이번 모니터링 사이클을 스킵합니다. (10분 초과 안전장치)")
            return False
        if self._last_monitor_time is None:
            return True
        self.monitor_interval = self._get_adaptive_interval()
        elapsed = (datetime.now() - self._last_monitor_time).total_seconds()
        return elapsed >= self.monitor_interval

    def _sleep_until_next_trading_day(self):
        """다음 거래일까지 대기."""
        wait = self.trading_hours.time_until_market_open()
        hours = wait.total_seconds() / 3600
        logger.info("비거래일 — 다음 거래일까지 {:.1f}시간 대기", hours)
        time_mod.sleep(min(wait.total_seconds(), 3600))

    # =============================================================
    # 시스템 헬스체크
    # =============================================================

    def _maybe_run_healthcheck(self):
        """10분 주기로 시스템 헬스체크 실행."""
        now = datetime.now()
        if self._last_healthcheck_time is not None:
            elapsed = (now - self._last_healthcheck_time).total_seconds()
            if elapsed < 600:
                return
        self._last_healthcheck_time = now
        issues = self._run_healthcheck()
        if issues:
            msg = "🏥 헬스체크 이상 항목:\n" + "\n".join(f"  - {i}" for i in issues)
            logger.warning(msg)
            self.discord.send_message(msg, critical=True)

    def _run_healthcheck(self) -> list[str]:
        """
        시스템 상태 점검. 이상 항목 문자열 리스트를 반환합니다.
        검사 항목: DB 연결, 디스크 여유, KIS API 인증(live), 메모리 사용량.
        """
        issues = []

        # 1) DB 연결 검사
        # SQLAlchemy 2.0은 문자열 SQL을 그대로 실행하지 않고(text() 필요), get_session()이
        # 돌려주는 Session에는 remove()가 없다(scoped_session 레지스트리의 메서드).
        # 예전 코드는 그래서 정상 DB에서도 10분마다 'DB 연결 실패' critical 알림을 냈다.
        try:
            from sqlalchemy import text
            from database.models import db_session

            with db_session() as session:
                session.execute(text("SELECT 1"))
        except Exception as e:
            issues.append(f"DB 연결 실패: {e}")

        # 2) 디스크 여유 공간 검사
        try:
            db_path = self.config.database.get("sqlite_path", "data/quant_trader.db")
            disk = shutil.disk_usage(os.path.dirname(os.path.abspath(db_path)))
            free_gb = disk.free / (1024 ** 3)
            if free_gb < 1.0:
                issues.append(f"디스크 여유 공간 부족: {free_gb:.1f}GB")
        except Exception:
            pass

        # 3) KIS API 인증 상태 (live 모드)
        if self.config.trading.get("mode") == "live":
            issues.extend(self._kis_token_health_issues())

        # 4) 메모리 사용량 검사
        try:
            import psutil
            mem = psutil.virtual_memory()
            if mem.percent > 90:
                issues.append(f"메모리 사용률 높음: {mem.percent}%")
        except ImportError:
            pass
        except Exception:
            pass

        if not issues:
            logger.debug("헬스체크 정상")
        return issues

    def _kis_token_health_issues(self) -> list[str]:
        """live KIS 인증 상태 — 프로세스 공유 토큰 캐시만 본다(새로 발급하지 않는다).

        새 KISApi 인스턴스의 토큰은 발급 전이라 늘 비어 있어, 예전 검사는 매번
        '토큰 없음'을 보고했다. 그렇다고 10분마다 발급을 시도하면 그 자체가 1분 1회
        발급 한도를 소모한다. 첫 요청 전이라 토큰이 없는 것은 정상(첫 요청 때
        발급)이고, 직전 발급이 실패한 상태만 이상으로 본다.
        """
        try:
            from api.kis_api import KISApi

            status = KISApi().token_status()
        except Exception as e:
            return [f"KIS API 상태 확인 실패: {e}"]

        if status.get("valid"):
            return []
        last_error = str(status.get("last_error") or "")
        if last_error:
            remaining = float(status.get("cooldown_remaining") or 0.0)
            suffix = f" (재발급 억제 {remaining:.0f}초 남음)" if remaining > 0 else ""
            return [f"KIS API 토큰 발급 실패 상태 — {last_error}{suffix}"]
        logger.debug(
            "KIS 토큰 {} — 다음 요청 때 발급/갱신 예정",
            "만료" if status.get("has_token") else "아직 발급 전",
        )
        return []

    # =============================================================
    # 휴장일 자동 갱신
    # =============================================================

    def _maybe_update_holidays(self):
        """
        새해 또는 holidays.yaml이 오래된 경우 자동 갱신.
        연초(1/1~1/7) 또는 파일 수정일이 90일 이상 지난 경우 트리거.

        경로는 실행 위치(CWD)가 아니라 프로젝트 루트 기준이다 — 다른 폴더에서 띄우면
        파일이 '없다'고 보고 매일 갱신을 시도했다. pykrx 휴장일 조회를 쓸 수 없으면
        갱신하지 않는다: 그때 갱신기는 대체 목록(FALLBACK)을 쓰는데, 검증된 달력을
        틀린 날짜로 되돌릴 수 있다(2026-08-27 달력 교정분 유실 위험).
        """
        holidays_path = _HOLIDAYS_PATH

        needs_update = False
        now = datetime.now()

        if not holidays_path.exists():
            needs_update = True
        else:
            try:
                mtime = datetime.fromtimestamp(holidays_path.stat().st_mtime)
                age_days = (now - mtime).days
                if age_days > 90:
                    needs_update = True
                    logger.info("holidays.yaml 마지막 수정 {}일 전 → 갱신 시도", age_days)
                elif now.month == 1 and now.day <= 7:
                    if mtime.year < now.year:
                        needs_update = True
                        logger.info("새해 — holidays.yaml 갱신 시도")
            except Exception:
                needs_update = True

        if not needs_update:
            return

        available, reason = _pykrx_holiday_source_available()
        if not available:
            logger.warning(
                "휴장일 자동 갱신 생략 — pykrx 휴장일 조회 불가({}). 대체 목록으로 덮어쓰면 "
                "검증된 달력이 틀린 날짜로 되돌아갈 수 있어 기존 {}을 유지합니다. "
                "새 연도 달력은 KRX 휴장일 공지로 직접 갱신한 뒤 "
                "tools/verify_trading_calendar.py로 검증하세요.",
                reason, holidays_path,
            )
            return

        try:
            from core.holidays_updater import update_holidays_yaml
            result_path = update_holidays_yaml(path=holidays_path)
            logger.info(
                "휴장일 자동 갱신 완료: {} — tools/verify_trading_calendar.py로 검증 권장",
                result_path,
            )
            self.trading_hours = TradingHours(self.config)
        except Exception as e:
            logger.warning("휴장일 자동 갱신 실패 (기존 파일 유지): {}", e)

    def _log_basket_execution_owner(self):
        """바스켓은 스케줄러가 거래하지 않는다 — 실행 경로가 일일 CLI 하나뿐임을 남긴다.

        예전에는 장전 단계(08:50~09:00)에서 바스켓 리밸런싱을 실행했다. 그 시각엔
        live 주문이 거래 시간 가드에 전부 거부되고(가드는 의도된 안전장치라 완화하지
        않는다), paper는 전일 종가로 체결됐다. CLI 사이클의 안전 단계(-25% 손절·
        재매수 쿨다운, 하루 1회 거래 가드, 스냅샷 보충, CYCLE_/SNAPSHOT_ 이벤트)도
        빠져 있었고, 신호 전략용 live 게이트 통과만으로 모든 바스켓을 live 거래할 수
        있었다. 스케줄러를 CLI와 함께 돌리면 10:07 CLI가 '오늘 이미 체결 있음'으로
        건너뛰어, 문서화된 사이클이 조용히 거래를 멈췄다.
        """
        try:
            from core.basket_rebalancer import BasketRebalancer

            enabled = BasketRebalancer.get_enabled_baskets()
        except Exception as e:
            logger.warning(
                "enabled 바스켓 목록 확인 실패 — 스케줄러는 어차피 바스켓을 거래하지 않음: {}", e,
            )
            return
        if not enabled:
            return
        logger.warning(
            "바스켓 {}은(는) 스케줄러가 거래하지 않습니다 — 바스켓 리밸런싱·NAV 스냅샷은 "
            "일일 CLI `python main.py --mode rebalance`(평일 10:07 자동화)가 유일한 실행 경로입니다.",
            enabled,
        )

    def _log_rate_limit_preflight(self, est_requests: int, n_symbols: int, phase: str):
        """API 요청 사전 예측: 예상 건수와 소요 시간을 로그하고, 분당 한도 초과 시 경고."""
        try:
            from api.kis_api import KISApi
            kis = KISApi()
            per_sec = kis.max_calls_per_sec
            per_min = kis.max_calls_per_min
            est_seconds = est_requests / per_sec if per_sec > 0 else 0
            logger.info(
                "[{}] 종목 {}개, 예상 API 요청 ~{}건 (초당 {:.0f}건 → 약 {:.0f}초 소요)",
                phase, n_symbols, est_requests, per_sec, est_seconds,
            )
            if est_requests > per_min:
                logger.warning(
                    "[{}] 예상 요청 {}건 > 분당 한도 {}건. 분당 슬라이딩 윈도우에 의해 자동 대기 발생 가능.",
                    phase, est_requests, per_min,
                )
        except Exception:
            pass

    def _log_rate_limit_stats(self, phase: str):
        """API 요청 사후 통계를 로그한다."""
        try:
            from api.kis_api import KISApi
            kis = KISApi()
            stats = kis.get_rate_limit_stats()
            logger.info(
                "[{}] API 사용량: 최근 60초 {}/{}건 (활용률 {:.0f}%), 누적 {}건, 429 {}회",
                phase,
                stats["requests_last_60s"], stats["max_per_min"],
                stats["minute_utilization_pct"],
                stats["total_requests"], stats["total_429s"],
            )
        except Exception:
            pass

    def _update_dynamic_stop_losses(self):
        """
        보유 종목의 ATR이 변화하면 손절가를 재계산하여 DB에 반영.
        변동성이 확대된 종목은 손절가를 더 넓게, 축소된 종목은 타이트하게 조정.
        기존 손절가보다 낮아지는(불리해지는) 경우에는 변경하지 않음 (래칫: 항상 유리한 방향만).
        """
        from core.risk_manager import RiskManager
        from database.repositories import update_stop_loss_price

        positions = get_all_positions(
            account_key=self.strategy_name,
            mode=self._resolved_ledger_mode(),
        )
        if not positions:
            return

        try:
            from core.data_collector import DataCollector
            from core.market_regime import get_regime_adjusted_params

            collector = DataCollector()
            rm = RiskManager(self.config)
            regime_adj = get_regime_adjusted_params(self.config, collector)
            regime_mult = regime_adj.get("stop_loss_multiplier", 1.0)

            for pos in positions:
                try:
                    df = collector.fetch_stock(pos.symbol)
                    if df is None or df.empty or "close" not in df.columns:
                        continue
                    if "atr" not in df.columns:
                        from core.indicator_engine import IndicatorEngine
                        ie = IndicatorEngine(self.config)
                        df = ie.calculate_all(df)
                    if "atr" not in df.columns:
                        continue

                    current_atr = float(df["atr"].iloc[-1])
                    if current_atr <= 0:
                        continue

                    new_sl = rm.calculate_stop_loss(
                        pos.avg_price, atr=current_atr, regime_multiplier=regime_mult,
                    )

                    old_sl = getattr(pos, "stop_loss_price", 0) or 0
                    if new_sl > old_sl:
                        update_stop_loss_price(
                            pos.symbol, new_sl, account_key=self.strategy_name,
                            mode=self._resolved_ledger_mode(),
                        )
                        logger.debug(
                            "동적 손절가 갱신: {} {:,.0f} → {:,.0f} (ATR={:.0f})",
                            pos.symbol, old_sl, new_sl, current_atr,
                        )
                except Exception as e:
                    logger.debug("동적 손절가 업데이트 실패 {}: {}", pos.symbol, e)
        except Exception as e:
            logger.debug("동적 손절가 전체 업데이트 스킵: {}", e)

    def _rescan_for_new_entries(self):
        """장중 신호 재평가: 새로운 매수 기회를 탐색하여 진입 후보에 추가."""
        try:
            # Paper runtime state: entry 불허 시 재스캔 생략 (pilot override 포함)
            if self._is_paper_like_mode():
                try:
                    from core.paper_runtime import is_paper_trade_allowed, explain_paper_block_reason
                    if not is_paper_trade_allowed(self.strategy_name, "entry"):
                        # pilot override 확인
                        pilot_ok = False
                        try:
                            from core.paper_pilot import check_pilot_entry
                            rescan_pilot = check_pilot_entry(self.strategy_name)
                            pilot_ok = rescan_pilot.allowed
                            if pilot_ok and not self._pilot_session.get("active"):
                                self._pilot_session = {
                                    "active": True,
                                    "pilot_authorized": True,
                                    "pilot_caps_snapshot": rescan_pilot.caps_snapshot or {},
                                    "session_mode": "pilot_paper",
                                    "evidence_mode": "pilot_paper",
                                }
                        except Exception:
                            pass
                        if not pilot_ok:
                            block_detail = explain_paper_block_reason(self.strategy_name)
                            logger.debug("Paper rescan 생략: {}", block_detail)
                            _log_op(
                                "RUNTIME_BLOCK",
                                f"rescan blocked: {block_detail}",
                                severity="info",
                                strategy=self.strategy_name,
                                mode=self._mode,
                            )
                            return
                except Exception as e:
                    logger.warning("Paper runtime state 조회 실패 — 재스캔 생략: {}", e)
                    _log_op(
                        "RUNTIME_BLOCK",
                        f"rescan blocked: runtime state unavailable: {e}",
                        severity="warning",
                        strategy=self.strategy_name,
                        mode=self._mode,
                        detail={"error": str(e), "strategy": self.strategy_name},
                    )
                    return

            from core.data_collector import DataCollector
            from core.market_regime import check_market_regime

            regime = check_market_regime(self.config)
            if not regime["allow_buys"]:
                return

            collector = DataCollector()
            strategy = self._get_strategy()
            watchlist = WatchlistManager(self.config).resolve()

            for symbol in watchlist:
                if get_position(
                    symbol,
                    account_key=self.strategy_name,
                    mode=self._resolved_ledger_mode(),
                ):
                    continue
                if any(c["symbol"] == symbol for c in self._entry_candidates):
                    continue

                try:
                    df = collector.fetch_stock(symbol)
                    if df is None or df.empty or len(df) < 30:
                        continue

                    signal_info = strategy.generate_signal(df, symbol=symbol)
                    if signal_info.get("signal") != "BUY":
                        continue

                    avg_vol = None
                    if "volume" in df.columns and not df["volume"].empty:
                        avg_vol = float(df["volume"].rolling(20, min_periods=1).mean().iloc[-1])

                    # timestamp/_signal_at: 30분 경과 후보 폐기와 신호→주문 지연 기록용.
                    signal_time = datetime.now()
                    self._entry_candidates.append({
                        "symbol": symbol,
                        "price": signal_info.get("close", 0),
                        "atr": signal_info.get("atr"),
                        "score": signal_info.get("score", 0),
                        "_signal_at": signal_time,
                        "reason": "intraday rescan",
                        "avg_daily_volume": avg_vol,
                        "market_regime_scale": regime["position_scale"],
                        "timestamp": signal_time,
                    })
                    logger.info("장중 재스캔: {} 매수 신호 감지 (score={})", symbol, signal_info.get("score", 0))
                except Exception:
                    continue

        except Exception as e:
            logger.debug("장중 재스캔 실패: {}", e)

    def _get_strategy(self):
        """전략 레지스트리를 통해 인스턴스 반환."""
        from strategies import create_strategy
        return create_strategy(self.strategy_name, self.config)
