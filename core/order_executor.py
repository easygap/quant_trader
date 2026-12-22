"""
주문 실행 모듈
- 실제 주문(KIS API) 또는 페이퍼 트레이딩(시뮬레이션) 실행
- 매수/매도 주문 처리
- 거래시간 체크 / 블랙스완 감지 연동
- 주문 실패 시 재시도 (최대 3회, 지수 백오프)
- 결과를 DB에 기록
- 재시작 복구: `reconcile_open_orders_after_crash()`로 KIS 미체결 목록 확인·로깅 (잔고 정합은 `PortfolioManager.sync_with_broker`)
"""

import math
import os
import time as time_mod
from datetime import datetime, timedelta
from types import SimpleNamespace
from loguru import logger

from config.config_loader import Config
from api.kis_api import KISApi, KISOrderResponseUnknown
from core.instrument_classes import is_non_company_symbol
from core.risk_manager import RiskManager
from database.repositories import (
    save_trade, save_position, delete_position, reduce_position, delete_trade_by_id,
    get_position, get_all_positions, save_failed_order, count_monthly_buy_trades,
    save_order_record, get_open_order_records, reconcile_order_record,
    get_trading_halt_state,
)
from monitoring.logger import log_trade
from core.order_guard import OrderGuard
from core.position_lock import PositionLock
from core.execution_analytics import observe_execution, observe_order_created, observe_order_state
from core.order_state import OrderBook, OrderStatus

try:
    from monitoring.paper_monitor import log_event as _log_op_event
except ImportError:
    def _log_op_event(*a, **kw): pass


# 비멱등 주문의 응답 유실(체결 여부 불명) 표식.
# 재시도 래퍼가 KISOrderResponseUnknown을 받으면 이 표식을 돌려주고,
# 호출부는 재전송 대신 reconcile 대기 결과로 분기한다(이중 체결 방지).
ORDER_RESPONSE_UNKNOWN = object()


class OrderExecutor:
    """
    주문 실행기

    - mode == "paper": 가상 매매 (로그만 기록)
    - mode == "live": 실제 KIS API 주문
    - account_key: 전략별 계좌 구분 (다중 계좌 시 DB·KIS 계좌 분리)
    - 거래 시간 외 주문 방지
    - 블랙스완 쿨다운 중 주문 차단
    - 주문 실패 시 최대 3회 재시도
    """

    MAX_RETRIES = 3  # 주문 재시도 최대 횟수
    EMERGENCY_CANCEL_VERIFY_ATTEMPTS = 3
    EMERGENCY_CANCEL_VERIFY_DELAY_SECONDS = 0.2
    # risk_params.slippage 기본 0.05% 대비 3배 초과 시 warning, 1% 초과 시 디스코드
    SLIPPAGE_WARN_PCT = 0.15
    SLIPPAGE_DISCORD_PCT = 1.0

    def __init__(
        self,
        config: Config = None,
        account_key: str = "",
        *,
        live_gate_validated: bool = False,
    ):
        self.config = config or Config.get()
        self.account_key = account_key or ""
        self.mode = self.config.trading.get("mode", "paper")
        self.live_gate_validated = bool(live_gate_validated)
        self.risk_manager = RiskManager(self.config)
        account_no = self.config.get_account_no(self.account_key) if self.account_key else None
        self.kis_api = KISApi(account_no=account_no)

        # 거래 시간 / 블랙스완 체크 모듈
        from core.trading_hours import TradingHours
        from core.blackswan_detector import BlackSwanDetector
        self.trading_hours = TradingHours(self.config)
        self.blackswan = BlackSwanDetector(self.config)

        self._sector_map: dict | None = None
        self.order_book = OrderBook()
        self.last_open_order_reconcile_status: dict = {
            "checked": None,
            "reason": "not_run",
            "orders": [],
        }
        self._restore_persistent_open_orders()

        if self.mode == "live":
            self.kis_api.authenticate()

        logger.info("OrderExecutor 초기화 완료 (모드: {})", self.mode)

    def _live_buy_gate_check(self, action: str = "BUY") -> dict:
        """live 신규 BUY는 canonical live gate 통과 경로에서만 허용한다."""
        if self.mode != "live" or str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}
        # 시작 시 확인만으로 끝내면 장기 실행 중 환경 kill switch를 내려도 다음
        # 주문이 계속 나갈 수 있다. 실제 돈이 움직이는 경계에서 매번 재확인한다.
        live_switch_enabled = str(os.getenv("ENABLE_LIVE_TRADING", "")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not self.live_gate_validated:
            reason = (
                "live BUY는 run_live_trading/live rebalance의 readiness gate를 "
                "통과한 OrderExecutor에서만 실행할 수 있습니다."
            )
        elif self._is_real_money_live() and not live_switch_enabled:
            reason = (
                "실계좌 신규 BUY kill switch가 비활성입니다: "
                "ENABLE_LIVE_TRADING=true가 주문 시점에도 필요합니다."
            )
        else:
            profile = self._real_money_live_risk_profile_check()
            if profile["allowed"]:
                return {"allowed": True, "reason": ""}
            reason = profile["reason"]
        logger.error("실전 신규 매수 차단: {}", reason)
        return {
            "allowed": False,
            "reason": reason,
            "live_gate_blocked": True,
            "mode": self.mode,
        }

    def _real_money_live_risk_profile_check(self) -> dict:
        """실계좌에서 필수 손실 제한이 누락·완화되면 주문 시점에 차단한다."""
        if not self._is_real_money_live():
            return {"allowed": True, "reason": ""}

        risk = self.config.risk_params or {}
        ps = risk.get("position_sizing") or {}
        dd = risk.get("drawdown") or {}
        div = risk.get("diversification") or {}
        liquidity = risk.get("liquidity_filter") or {}
        correlation = div.get("correlation_risk") or {}
        gap = risk.get("gap_risk") or {}
        issues: list[str] = []

        def _ratio(
            label: str,
            value,
            *,
            maximum: float | None = None,
            minimum: float = 0.0,
        ) -> None:
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                issues.append(f"{label}=누락/비숫자")
                return
            if (
                not math.isfinite(number)
                or number <= minimum
                or maximum is not None and number > maximum
            ):
                upper = f"≤{maximum:.0%}" if maximum is not None else ""
                issues.append(f"{label}={value!r}(필수 >{minimum:.0%}{upper})")

        _ratio("max_risk_per_trade", ps.get("max_risk_per_trade"), maximum=0.02)
        _ratio("max_portfolio_mdd", dd.get("max_portfolio_mdd"), maximum=0.20)
        _ratio("max_daily_loss", dd.get("max_daily_loss"), maximum=0.05)
        _ratio("max_position_ratio", div.get("max_position_ratio"), maximum=0.25)
        _ratio("max_investment_ratio", div.get("max_investment_ratio"), maximum=0.85)
        _ratio("min_cash_ratio", div.get("min_cash_ratio"), minimum=0.05)
        try:
            if (
                float(div.get("max_investment_ratio"))
                + float(div.get("min_cash_ratio"))
                > 1.0
            ):
                issues.append("max_investment_ratio + min_cash_ratio는 100% 이하여야 함")
        except (TypeError, ValueError, OverflowError):
            pass

        try:
            max_positions = int(div.get("max_positions"))
            if max_positions <= 0 or max_positions > 20:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            issues.append("max_positions는 1~20 정수여야 함")

        required_true = (
            ("liquidity_filter.enabled", liquidity.get("enabled")),
            ("liquidity_filter.check_on_entry", liquidity.get("check_on_entry")),
            ("liquidity_filter.strict", liquidity.get("strict")),
            ("correlation_risk.enabled", correlation.get("enabled")),
            ("correlation_risk.strict", correlation.get("strict")),
            ("diversification.sector_map_strict", div.get("sector_map_strict")),
            ("gap_risk.enabled", gap.get("enabled")),
        )
        issues.extend(label for label, enabled in required_true if enabled is not True)

        if issues:
            return {
                "allowed": False,
                "reason": "실계좌 리스크 프로필 검증 실패: " + "; ".join(issues),
                "live_risk_profile_blocked": True,
            }
        return {"allowed": True, "reason": ""}

    def _global_trading_halt_check(
        self,
        action: str = "BUY",
        *,
        symbol: str = "",
        strategy: str = "",
    ) -> dict:
        """영속 전역 HALT와 상태 조회 실패에서 모든 BUY를 fail-closed한다.

        HALT는 청산을 막으면 안 되므로 SELL은 DB 조회 자체를 하지 않고
        즉시 통과시킨다.
        """
        if str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}

        try:
            state = get_trading_halt_state()
        except Exception as exc:
            reason = (
                "전역 거래 HALT 상태를 확인하지 못해 신규 BUY를 "
                f"fail-closed 차단합니다: {exc}"
            )
            logger.exception("신규 BUY 차단: {}", reason)
            _log_op_event(
                "TRADING_HALT_CHECK_FAILED",
                reason,
                severity="critical",
                symbol=symbol or None,
                strategy=strategy or None,
                detail={"fail_closed": True, "error": str(exc)},
                mode=self.mode,
            )
            return {
                "allowed": False,
                "reason": reason,
                "trading_halt_blocked": True,
                "trading_halt_check_failed": True,
                "mode": self.mode,
            }

        if not state.get("halted", False):
            return {"allowed": True, "reason": "", "trading_halt_state": state}

        halt_reason = str(state.get("reason") or "운영자 전역 HALT")
        reason = (
            f"전역 거래 HALT 활성 중이므로 신규 BUY를 차단합니다: "
            f"{halt_reason} (event_id={state.get('event_id')})"
        )
        logger.critical("신규 BUY 차단: {}", reason)
        _log_op_event(
            "TRADING_HALT_BUY_BLOCKED",
            reason,
            severity="critical",
            symbol=symbol or None,
            strategy=strategy or None,
            detail={
                "halt_event_id": state.get("event_id"),
                "halt_reason": halt_reason,
                "halt_source": state.get("source"),
            },
            mode=self.mode,
        )
        return {
            "allowed": False,
            "reason": reason,
            "trading_halt_blocked": True,
            "trading_halt_check_failed": False,
            "trading_halt_state": state,
            "mode": self.mode,
        }

    def _restore_persistent_open_orders(self) -> None:
        if self.mode != "live":
            return
        try:
            records = get_open_order_records(account_key=self.account_key, mode=self.mode)
            if records:
                self.order_book.restore_from_records(records)
                logger.warning(
                    "DB 미완료 주문 상태 복구: {}건 — 신규 주문 전 브로커 재조정 필요",
                    len(records),
                )
        except Exception as e:
            logger.error("DB 미완료 주문 상태 복구 실패: {}", e)

    def _persist_order_record(self, order) -> None:
        observe_order_state(order)
        if self.mode != "live":
            return
        save_order_record(order)

    def _persistent_live_order_block(self, symbol: str, order) -> dict | None:
        if self.mode != "live":
            return None
        try:
            open_records = get_open_order_records(
                symbol=symbol,
                account_key=self.account_key,
                mode=self.mode,
            )
        except Exception as e:
            order.transition(OrderStatus.REJECTED, reason="DB 미완료 주문 조회 실패")
            logger.error("DB 미완료 주문 조회 실패 — 실전 주문 차단: {}", e)
            return {
                "success": False,
                "reason": "DB 미완료 주문 상태를 확인하지 못해 실전 중복 주문 방지를 위해 주문을 보류했습니다.",
                "symbol": symbol,
                "mode": self.mode,
                "requires_reconcile": True,
                "persistent_order_block": True,
                "open_order_records": [],
            }
        if not open_records:
            return None
        order.transition(OrderStatus.REJECTED, reason="DB 미완료 주문 상태 존재")
        self._persist_order_record(order)
        return {
            "success": False,
            "reason": f"{symbol} 종목에 재조정되지 않은 실전 주문 상태가 남아 있어 중복 주문을 차단했습니다.",
            "symbol": symbol,
            "mode": self.mode,
            "requires_reconcile": True,
            "persistent_order_block": True,
            "open_order_records": open_records,
        }

    def _claim_live_order_guard(self, symbol: str, order, ttl_seconds: int) -> dict | None:
        """브로커 호출 직전 동일 종목 주문권을 원자적으로 획득한다."""
        try:
            claimed = OrderGuard.mark_pending(symbol, ttl_seconds=ttl_seconds)
        except Exception as exc:
            order.transition(OrderStatus.REJECTED, reason="OrderGuard DB claim 실패")
            self._persist_order_record(order)
            logger.exception(
                "OrderGuard 원자적 획득 실패 — 실전 주문 차단: {} — {}",
                symbol,
                exc,
            )
            return {
                "success": False,
                "reason": (
                    "중복 주문을 막는 기록을 남기지 못해 "
                    "실전 주문을 보류했습니다."
                ),
                "symbol": symbol,
                "mode": self.mode,
                "order_guard_blocked": True,
                "order_guard_check_failed": True,
            }

        if claimed:
            return None

        order.transition(OrderStatus.REJECTED, reason="OrderGuard pending")
        self._persist_order_record(order)
        return {
            "success": False,
            "reason": f"{symbol} 종목에 미체결/최근 주문이 남아 있어 중복 주문을 차단했습니다.",
            "symbol": symbol,
            "mode": self.mode,
            "order_guard_blocked": True,
            "order_guard_check_failed": False,
        }

    def _safe_order_guard_ttl(
        self,
        key: str,
        *,
        default: int,
        minimum: int,
    ) -> int:
        """잘못된 TTL 설정이 중복 주문 가드를 즉시 만료시키지 않게 한다."""
        raw = self.config.trading.get(key, default)
        try:
            if isinstance(raw, bool):
                raise ValueError("boolean TTL")
            ttl = int(raw)
        except (TypeError, ValueError, OverflowError):
            ttl = default
            logger.critical(
                "잘못된 {}={} — 안전 기본값 {}초 사용",
                key,
                raw,
                default,
            )
        if ttl < minimum:
            logger.critical(
                "너무 짧은 {}={}초 — 안전 기본값 {}초 사용 (최소 {}초)",
                key,
                ttl,
                default,
                minimum,
            )
            return default
        return ttl

    def _halt_after_post_fill_ledger_failure(
        self,
        *,
        order,
        action: str,
        error: Exception,
    ) -> None:
        """브로커 체결 뒤 로컬 장부 반영 실패를 전역 BUY 중단으로 승격한다."""
        if self.mode != "live":
            return

        ttl_seconds = self._safe_order_guard_ttl(
            "ledger_reconcile_guard_ttl_seconds",
            default=86_400,
            minimum=3_600,
        )
        try:
            OrderGuard.extend_pending(order.symbol, ttl_seconds=ttl_seconds)
        except Exception as guard_exc:
            logger.exception(
                "체결 후 원장 실패 가드 연장 실패: {} — {}",
                order.symbol,
                guard_exc,
            )

        reason = (
            f"실전 {action} 체결 후 로컬 원장 반영 실패 — "
            f"브로커 잔고 재조정 필요: {order.symbol} order_id={order.order_id}"
        )
        try:
            from database.repositories import set_trading_halt

            set_trading_halt(
                reason,
                source="core.order_executor.post_fill_ledger",
                mode="live",
                detail={
                    "symbol": order.symbol,
                    "action": action,
                    "order_id": order.order_id,
                    "broker_order_id": order.broker_order_id,
                    "order_status": order.status.value,
                    "error": str(error),
                    "requires_broker_reconcile": True,
                    "guard_ttl_seconds": ttl_seconds,
                },
            )
        except Exception as halt_exc:
            logger.exception(
                "체결 후 원장 실패 global HALT 영속화 실패: {}",
                halt_exc,
            )

        logger.critical("{} — error={}", reason, error)
        try:
            from core.notifier import Notifier

            Notifier(self.config).send_message(
                f"🚨 {reason}\n오류: {error}",
                critical=True,
            )
        except Exception as notify_exc:
            logger.error("체결 후 원장 실패 알림 전송 실패: {}", notify_exc)

    def _halt_for_uncertain_live_execution(
        self,
        *,
        order,
        action: str,
        reason: str,
        execution: dict | None = None,
    ) -> None:
        """실계좌 노출이 불명확하면 신규 BUY를 영속 차단한다."""
        if not self._is_real_money_live():
            return

        ttl_seconds = self._safe_order_guard_ttl(
            "ledger_reconcile_guard_ttl_seconds",
            default=86_400,
            minimum=3_600,
        )
        try:
            OrderGuard.extend_pending(order.symbol, ttl_seconds=ttl_seconds)
        except Exception as exc:
            logger.exception("불명확 체결 OrderGuard 연장 실패: {}", exc)
        detail = {
            "symbol": order.symbol,
            "action": action,
            "order_id": order.order_id,
            "broker_order_id": order.broker_order_id,
            "order_status": order.status.value,
            "execution_reason": reason,
            "requires_broker_reconcile": True,
            "guard_ttl_seconds": ttl_seconds,
        }
        if execution:
            detail["execution"] = execution
        halt_reason = (
            f"실전 {action} 주문 체결/잔량 불명확 — 브로커 대조 전 신규 BUY 중단: "
            f"{order.symbol} order_id={order.order_id} ({reason})"
        )
        try:
            from database.repositories import set_trading_halt

            set_trading_halt(
                halt_reason,
                source="core.order_executor.uncertain_execution",
                mode="live",
                detail=detail,
            )
        except Exception as exc:
            logger.exception("불명확 체결 global HALT 영속화 실패: {}", exc)
        logger.critical(halt_reason)
        try:
            from core.notifier import Notifier

            Notifier(self.config).send_message(f"🚨 {halt_reason}", critical=True)
        except Exception as exc:
            logger.error("불명확 체결 알림 전송 실패: {}", exc)

    def _emergency_cancel_block(
        self,
        *,
        order,
        reason: str,
        cancel_status: dict | None = None,
        cancellation_attempts: list[dict] | None = None,
    ) -> dict:
        """긴급 매도 전 충돌 BUY 취소가 불명확하면 매도를 중단하고 HALT한다."""
        persist_error = ""
        try:
            order.transition(OrderStatus.REJECTED, reason=reason)
            self._persist_order_record(order)
        except Exception as exc:
            persist_error = str(exc)
            logger.exception(
                "긴급 취소 실패 SELL 주문 상태 저장 실패 — HALT는 계속 진행: {}",
                exc,
            )
        detail = {
            "reason": reason,
            "cancel_status": cancel_status or {},
            "cancellation_attempts": cancellation_attempts or [],
        }
        if persist_error:
            detail["sell_order_persist_error"] = persist_error
        self._halt_for_uncertain_live_execution(
            order=order,
            action="CANCEL_BEFORE_EMERGENCY_SELL",
            reason="emergency_buy_cancel_unconfirmed",
            execution=detail,
        )
        return {
            "success": False,
            "reason": reason,
            "symbol": order.symbol,
            "mode": self.mode,
            "emergency_cancel_blocked": True,
            "requires_reconcile": True,
            "cancel_status": cancel_status or {},
            "cancellation_attempts": cancellation_attempts or [],
        }

    def _mark_cancelled_live_buy_records(
        self,
        symbol: str,
        cancelled_orders: list[dict],
    ) -> list[dict]:
        """브로커에서 취소 확인된 BUY를 인메모리·DB open 상태에서 닫는다."""
        cancelled_by_id = {
            self._normalize_broker_order_id(item.get("order_no")): item
            for item in cancelled_orders
            if self._normalize_broker_order_id(item.get("order_no"))
        }
        if not cancelled_by_id:
            return []

        for local_order in self.order_book.get_open_orders(symbol):
            if str(local_order.action).upper() != "BUY":
                continue
            broker_id = self._normalize_broker_order_id(local_order.broker_order_id)
            if broker_id not in cancelled_by_id:
                continue
            local_order.transition(
                OrderStatus.CANCELLED,
                reason="긴급 매도 전 KIS 미체결 BUY 취소 확인",
            )
            self._persist_order_record(local_order)

        updated: list[dict] = []
        records = get_open_order_records(
            symbol=symbol,
            account_key=self.account_key,
            mode=self.mode,
        )

        for record in records:
            if str(record.get("action") or "").upper() != "BUY":
                continue
            broker_id = self._normalize_broker_order_id(record.get("broker_order_id"))
            cancelled = cancelled_by_id.get(broker_id)
            if cancelled is None:
                continue
            try:
                filled_qty = int(cancelled.get("filled_qty") or 0)
            except (TypeError, ValueError, OverflowError):
                filled_qty = int(record.get("filled_qty") or 0)
            reconciled = reconcile_order_record(
                record["order_id"],
                status=OrderStatus.CANCELLED.value,
                filled_qty=max(filled_qty, int(record.get("filled_qty") or 0)),
                remaining_qty=0,
                reason="emergency_sell_conflicting_buy_cancelled",
            )
            if reconciled:
                updated.append(reconciled)
        return updated

    def _cancel_conflicting_live_buys_before_emergency_sell(
        self,
        *,
        symbol: str,
        order,
        strategy: str,
    ) -> dict | None:
        """긴급 SELL 전에 같은 종목의 취소 가능 BUY를 제거한다.

        미체결 BUY를 둔 채 보유분만 매도하면 이후 BUY가 체결되어 포지션이
        되살아날 수 있다. KIS가 취소 가능 수량을 확인해 준 주문만 취소하고,
        재조회에서 BUY가 사라진 것이 확인된 경우에만 SELL 경로를 계속한다.
        부분 체결분이 있거나 조회·취소 상태가 불명확하면 수량을 추측하지 않고
        영속 HALT 후 브로커 대조를 요구한다.
        """
        if self.mode != "live":
            return None

        status_getter = getattr(self.kis_api, "get_cancelable_order_status", None)
        if not callable(status_getter):
            # 오래된/테스트용 KIS 어댑터도 기존 미체결 조회에서 "없음"을
            # 확정할 수 있으면 취소할 대상 자체가 없으므로 계속 진행할 수 있다.
            # 조회 실패 또는 미체결 존재는 기존 fail-closed 결과를 그대로 쓴다.
            return self._live_unfilled_order_block(symbol, order)

        try:
            initial_status = status_getter(symbol, "BUY")
        except Exception as exc:
            initial_status = {
                "checked": False,
                "reason": "cancelable_query_exception",
                "error": str(exc),
                "orders": [],
            }
        if not initial_status.get("checked"):
            return self._emergency_cancel_block(
                order=order,
                reason=(
                    "긴급 매도 전 취소 가능한 BUY 주문 조회가 실패해 "
                    "주문을 보류했습니다."
                ),
                cancel_status=initial_status,
            )

        pending_buys = list(initial_status.get("orders") or [])
        if not pending_buys:
            return None

        cancel_func = getattr(self.kis_api, "cancel_order", None)
        if not callable(cancel_func):
            return self._emergency_cancel_block(
                order=order,
                reason=(
                    "긴급 매도 전 KIS 미체결 BUY 취소 기능을 사용할 수 없어 "
                    "주문을 보류했습니다."
                ),
                cancel_status={
                    **initial_status,
                    "reason": "cancel_api_missing",
                },
            )

        logger.critical(
            "긴급 매도 전 미체결 BUY {}건 발견 — 선취소 후 SELL 검증: {}",
            len(pending_buys),
            symbol,
        )
        cancellation_attempts: list[dict] = []
        for pending in pending_buys:
            attempt = {
                "order_no": pending.get("order_no"),
                "cancelable_qty": pending.get("cancelable_qty"),
                "filled_qty": pending.get("filled_qty"),
                "response_unknown": False,
                "accepted": False,
            }
            try:
                result = self._execute_authorized_kis_order(
                    cancel_func,
                    pending.get("order_no"),
                    pending.get("order_branch"),
                    pending.get("cancelable_qty"),
                    pending.get("order_type"),
                    pending.get("exchange_id"),
                    symbol=symbol,
                    action="CANCEL",
                    quantity=int(pending.get("cancelable_qty") or 0),
                    strategy=strategy,
                    reason="emergency_sell_conflicting_buy",
                )
                if result is ORDER_RESPONSE_UNKNOWN:
                    attempt["response_unknown"] = True
                elif result is not None:
                    attempt["accepted"] = True
            except Exception as exc:
                attempt["error"] = str(exc)
            cancellation_attempts.append(attempt)

        verified_status: dict | None = None
        for verification_attempt in range(self.EMERGENCY_CANCEL_VERIFY_ATTEMPTS):
            try:
                current_status = status_getter(symbol, "BUY")
            except Exception as exc:
                current_status = {
                    "checked": False,
                    "reason": "cancel_verification_exception",
                    "error": str(exc),
                    "orders": [],
                }
            verified_status = current_status
            if current_status.get("checked") and not current_status.get("orders"):
                break
            if not current_status.get("checked"):
                break
            if verification_attempt + 1 < self.EMERGENCY_CANCEL_VERIFY_ATTEMPTS:
                time_mod.sleep(self.EMERGENCY_CANCEL_VERIFY_DELAY_SECONDS)

        if not verified_status or not verified_status.get("checked") or verified_status.get("orders"):
            return self._emergency_cancel_block(
                order=order,
                reason=(
                    "미체결 BUY 취소가 브로커 재조회에서 확인되지 않아 "
                    "긴급 매도를 보류했습니다."
                ),
                cancel_status=verified_status or {},
                cancellation_attempts=cancellation_attempts,
            )

        try:
            cancelled_records = self._mark_cancelled_live_buy_records(
                symbol, pending_buys
            )
        except Exception as exc:
            logger.exception(
                "취소 확인 후 로컬 주문 상태 정리 실패 — 긴급 SELL 보류: {} — {}",
                symbol,
                exc,
            )
            return self._emergency_cancel_block(
                order=order,
                reason=(
                    "미체결 BUY 취소는 확인됐지만 로컬 주문 상태를 안전하게 "
                    "정리하지 못해 긴급 매도를 보류했습니다."
                ),
                cancel_status={
                    **verified_status,
                    "local_reconcile_error": str(exc),
                },
                cancellation_attempts=cancellation_attempts,
            )
        partial_fills = [
            item for item in pending_buys if int(item.get("filled_qty") or 0) > 0
        ]
        if partial_fills:
            return self._emergency_cancel_block(
                order=order,
                reason=(
                    "기존 BUY의 부분 체결분이 확인되어 실제 보유 수량을 "
                    "KIS 잔고와 대조하기 전까지 긴급 매도를 보류했습니다."
                ),
                cancel_status={
                    **verified_status,
                    "partial_fills": partial_fills,
                    "cancelled_records": cancelled_records,
                },
                cancellation_attempts=cancellation_attempts,
            )

        OrderGuard.clear(symbol)
        _log_op_event(
            "EMERGENCY_BUY_CANCEL_CONFIRMED",
            f"긴급 매도 전 미체결 BUY {len(pending_buys)}건 취소 확인: {symbol}",
            severity="critical",
            symbol=symbol,
            strategy=strategy or None,
            detail={
                "cancelled_orders": pending_buys,
                "cancelled_records": cancelled_records,
            },
            mode=self.mode,
        )
        return None

    def _get_sector_map_cached(self) -> dict:
        """업종 매핑을 한 번만 조회하고 캐시한다. 실패 시 빈 dict."""
        if self._sector_map is None:
            try:
                from core.data_collector import DataCollector
                self._sector_map = DataCollector.get_sector_map()
            except Exception:
                self._sector_map = {}
        return self._sector_map

    def _is_paper_like_mode(self) -> bool:
        return self.mode in ("paper", "schedule")

    def _resolve_guard_strategy(self, strategy: str = "") -> str:
        """Paper runtime/preflight 조회에 사용할 전략명을 결정한다."""
        return str(strategy or self.account_key or "").strip()

    def _runtime_block_detail(self, strategy: str, rt_state) -> str:
        metrics = getattr(rt_state, "metrics", {}) or {}
        allowed_actions = getattr(rt_state, "allowed_actions", []) or []
        reasons = getattr(rt_state, "reasons", []) or []
        parts = [
            f"state={getattr(rt_state, 'state', 'unknown')}",
            f"strategy={strategy}",
            f"evidence_date={getattr(rt_state, 'evidence_date', None) or 'N/A'}",
            f"allowed_actions={','.join(allowed_actions) or 'none'}",
        ]
        if "recent_final_ratio" in metrics:
            parts.append(f"benchmark_final_ratio={metrics.get('recent_final_ratio')}")
        if "recent_anomaly_count" in metrics:
            parts.append(f"anomaly_count={metrics.get('recent_anomaly_count')}")
        if reasons:
            parts.append("reasons=" + "; ".join(str(r) for r in reasons))
        return " | ".join(parts)

    def _block_paper_entry(
        self,
        reason: str,
        strategy: str = "",
        event_type: str = "RUNTIME_BLOCK",
        detail: dict | None = None,
    ) -> dict:
        logger.warning("Paper 신규 진입 차단: {}", reason)
        try:
            _log_op_event(
                event_type,
                f"entry blocked: {reason}",
                severity="warning",
                strategy=strategy or None,
                mode=self.mode,
                detail=detail or {},
            )
        except Exception as exc:
            logger.debug("Paper entry block 이벤트 기록 실패: {}", exc)
        return {"allowed": False, "reason": reason, "paper_entry_blocked": True}

    def _paper_entry_pre_order_check(
        self,
        action: str = "BUY",
        strategy: str = "",
        candidate_notional: float | None = None,
    ) -> dict:
        """Paper/schedule 신규 진입은 runtime/preflight가 확인될 때만 허용한다."""
        if not self._is_paper_like_mode() or str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}

        strategy_name = self._resolve_guard_strategy(strategy)
        if not strategy_name:
            return self._block_paper_entry(
                "paper entry guard requires strategy",
                strategy=strategy_name,
                event_type="CONFIG_ERROR",
            )

        # 바스켓 리밸런싱(basket_rebalance[:<basket>])은 신호 전략이 아니라 정적 목표비중
        # 운영 단위라서 preflight/runtime 상태머신(canonical 신호 전략 전용)이 존재하지 않는다.
        # 바스켓 자체 거버넌스(운영자 enabled 플래그·드리프트 임계값·회전 상한·바스켓별
        # live gate)가 그 역할을 하므로, 이 가드만 면제한다. 거래시간·블랙스완·유동성·
        # 월간 BUY 캡·손실 한도 등 주문 수준 안전 체크는 그대로 적용된다.
        if strategy_name.split(":", 1)[0] == "basket_rebalance":
            return {"allowed": True, "reason": "basket_rebalance: 바스켓 자체 거버넌스 적용"}

        try:
            from core.paper_preflight import load_preflight_status
            preflight = load_preflight_status(strategy_name, strict=True)
        except Exception as exc:
            return self._block_paper_entry(
                f"paper preflight status unavailable: {exc}",
                strategy=strategy_name,
                event_type="PREFLIGHT_BLOCK",
                detail={"strategy": strategy_name, "error": str(exc)},
            )

        if preflight is None:
            return self._block_paper_entry(
                "paper preflight status missing",
                strategy=strategy_name,
                event_type="PREFLIGHT_BLOCK",
                detail={"strategy": strategy_name},
            )

        if getattr(preflight, "overall", None) == "fail":
            block_reasons = getattr(preflight, "block_reasons", []) or []
            reason = "; ".join(str(r) for r in block_reasons) or getattr(preflight, "overall", "fail")
            return self._block_paper_entry(
                f"paper preflight blocked entry: {reason}",
                strategy=strategy_name,
                event_type="PREFLIGHT_BLOCK",
                detail={
                    "strategy": strategy_name,
                    "overall": getattr(preflight, "overall", None),
                    "runtime_state": getattr(preflight, "runtime_state", None),
                    "block_reasons": block_reasons,
                },
            )

        try:
            from core.paper_runtime import get_paper_runtime_state
            rt_state = get_paper_runtime_state(strategy_name)
        except Exception as exc:
            return self._block_paper_entry(
                f"paper runtime state unavailable: {exc}",
                strategy=strategy_name,
                event_type="RUNTIME_BLOCK",
                detail={"strategy": strategy_name, "error": str(exc)},
            )

        allowed_actions = getattr(rt_state, "allowed_actions", []) or []
        if "entry" in allowed_actions:
            return {"allowed": True, "reason": ""}

        pilot_check = None
        try:
            from core.paper_pilot import check_pilot_entry
            pilot_check = check_pilot_entry(
                strategy_name,
                candidate_notional=float(candidate_notional or 0),
            )
        except Exception as exc:
            detail = {
                "strategy": strategy_name,
                "runtime_state": getattr(rt_state, "state", None),
                "pilot_error": str(exc),
            }
            return self._block_paper_entry(
                f"paper runtime blocked entry and pilot check failed: {exc}",
                strategy=strategy_name,
                detail=detail,
            )

        if getattr(pilot_check, "allowed", False):
            try:
                _log_op_event(
                    "PILOT_ENTRY_ALLOWED",
                    f"pilot override: {getattr(pilot_check, 'reason', '')}",
                    severity="info",
                    strategy=strategy_name,
                    mode=self.mode,
                    detail=getattr(pilot_check, "caps_snapshot", None) or {},
                )
            except Exception as exc:
                logger.debug("Pilot 허용 이벤트 기록 실패: {}", exc)
            return {"allowed": True, "reason": "paper pilot allowed entry"}

        block_detail = self._runtime_block_detail(strategy_name, rt_state)
        if pilot_check is not None:
            block_detail = f"{block_detail} | pilot={getattr(pilot_check, 'reason', '')}"
        return self._block_paper_entry(
            f"paper runtime blocked entry: {block_detail}",
            strategy=strategy_name,
            detail={
                "strategy": strategy_name,
                "state": getattr(rt_state, "state", None),
                "allowed_actions": allowed_actions,
                "reasons": getattr(rt_state, "reasons", []) or [],
            },
        )

    def _monthly_buy_cap_check(self, symbol: str, action: str = "BUY") -> dict:
        """종목별 월간 BUY 체결 횟수 제한을 운영 주문에도 적용한다."""
        if str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}

        try:
            limit = int(
                ((self.config.risk_params or {}).get("position_limits") or {})
                .get("max_monthly_roundtrips", 0)
                or 0
            )
        except Exception:
            limit = 0
        if limit <= 0:
            return {"allowed": True, "reason": ""}

        try:
            current_count = count_monthly_buy_trades(
                symbol,
                mode=self.mode,
                account_key=self.account_key if self.account_key else "",
            )
        except Exception as exc:
            reason = f"월간 거래 횟수 확인 실패: {exc}"
            logger.warning("종목 {} 매수 차단: {}", symbol, reason)
            return {"allowed": False, "reason": reason}

        if current_count >= limit:
            reason = (
                f"월간 거래 횟수 제한 초과: {symbol} "
                f"{current_count}/{limit}회 BUY 체결"
            )
            logger.warning("종목 {} 매수 차단: {}", symbol, reason)
            return {
                "allowed": False,
                "reason": reason,
                "monthly_buy_cap_blocked": True,
                "monthly_buy_count": current_count,
                "monthly_buy_limit": limit,
            }
        return {"allowed": True, "reason": ""}

    def _daily_loss_baseline(self) -> dict | None:
        """전일 포트폴리오 스냅샷의 값과 현금흐름 경계를 가져온다."""
        from database.repositories import get_portfolio_snapshots
        from zoneinfo import ZoneInfo

        snapshots = get_portfolio_snapshots(
            days=10,
            account_key=self.account_key if self.account_key else None,
            mode=self.mode,
        )
        if snapshots.empty:
            return None

        # 일일 손실 기준은 "전일 종가 평가금액"이어야 한다. 당일 스냅샷을 기준으로 쓰면
        # daily_pnl ≈ 0 이 되어 손실 한도 가드가 사실상 무력화되므로, 당일보다 이전
        # 스냅샷이 없으면 기준값 없음(None)으로 처리해 일일 손실 하위 점검만 건너뛴다.
        # (MDD 한도 점검은 상위에서 그대로 동작한다.)
        baseline_rows = snapshots
        if "date" in snapshots.columns:
            try:
                # 스냅샷 귀속일과 국내 장 운영일은 KST 기준이다. 배포 호스트가
                # UTC여도 장중의 "오늘" 판정이 전날로 밀리지 않게 한다.
                today = datetime.now(ZoneInfo("Asia/Seoul")).date()
                dated = snapshots.copy()
                dated["_snapshot_date"] = dated["date"].apply(
                    lambda value: value.date() if hasattr(value, "date") else value
                )
                previous_rows = dated[dated["_snapshot_date"] < today]
                if previous_rows.empty:
                    # 당일 스냅샷만 있는 경우 — 오늘 값을 기준으로 삼지 않는다.
                    return None
                baseline_rows = previous_rows
            except Exception as exc:
                logger.debug("일일 손실 기준 스냅샷 날짜 해석 실패: {}", exc)

        latest = baseline_rows.iloc[-1]
        baseline_value = float(latest.get("total_value") or 0)
        if not math.isfinite(baseline_value) or baseline_value <= 0:
            return None
        return {
            "total_value": baseline_value,
            "date": latest.get("date"),
            "created_at": latest.get("created_at"),
        }

    def _daily_loss_baseline_value(self) -> float | None:
        """하위 호환용 전일 평가금액 조회."""
        baseline = self._daily_loss_baseline()
        return float(baseline["total_value"]) if baseline else None

    def _is_real_money_live(self) -> bool:
        """실전 또는 모의임을 확신할 수 없는 KIS endpoint인지 판정한다."""
        kis = self.config.kis_api or {}
        confirmed_mock = (
            kis.get("use_mock") is True
            and "openapivts.koreainvestment.com"
            in str(
                kis.get(
                    "mock_url",
                    "https://openapivts.koreainvestment.com:29443",
                )
            ).strip().lower()
        )
        return self.mode == "live" and not confirmed_mock

    # 목표 비중 주문이면 바스켓 규칙을 대신 따르는 낙폭 가드 판정(정책 판단). 설정 오류·
    # 평가 불가 같은 인프라 실패는 넘기지 않는다 — 판단 근거가 없으면 여전히 막는다.
    _DELEGABLE_DRAWDOWN_TYPES = frozenset({"mdd", "mdd_hysteresis", "daily_loss"})

    def _drawdown_pre_order_check(
        self,
        action: str = "BUY",
        *,
        mark_prices: dict | None = None,
        delegated: bool = False,
    ) -> dict:
        """MDD/일일 손실 한도 도달 시 신규 BUY만 차단한다.

        mark_prices: 보유 종목 현재가. 주어지면 평가금액을 시가로 잰다. 없으면 기존처럼
            평균단가로 잰다 — paper에서는 시장이 움직여도 값이 변하지 않아, 하락장에선
            낙폭을 작게 보고(9/22 kr_diversified_hold 9.7%, 실제로는 12.9%) 평가익이
            쌓이면 가짜 '일일 손실'로 매수를 막는다(6/15 원장 재현 -5.5%).
        delegated: 낙폭 정책을 스스로 정한 바스켓의 목표 비중 주문
            (core.basket_risk.delegates_account_drawdown_guard). 자기 낙폭 규칙
            (overlays.drawdown_guard — 리밸런서가 배수로 적용)을 켰거나, 낙폭과 무관하게
            선언한 주식 비중까지만 되사기로 한 바스켓(risk.account_drawdown_guard:
            delegate)이다. 계좌 단위 MDD·일일 손실 가드는 재량 매매용 안전판이라, 이런
            주문은 그 바스켓 규칙을 따른다. 상관 거부권(#456)·노출 상한(#457)과 같은
            원칙이다. 넘겨도 노출 상한(설계 비중 + 밴드)은 아래 분산 검사가 그대로 막는다.
            어느 쪽도 정하지 않은 바스켓은 넘기지 않는다. 판정은 계속 계산해 로그로 남긴다.
        """
        decision = self._drawdown_guard_decision(action, mark_prices=mark_prices)
        if (
            delegated
            and not decision.get("allowed", True)
            and decision.get("drawdown_guard_type") in self._DELEGABLE_DRAWDOWN_TYPES
        ):
            logger.info(
                "목표 비중 주문이라 계좌 낙폭 가드 대신 바스켓 규칙을 따름: {}",
                decision.get("reason"),
            )
            return {
                "allowed": True,
                "reason": "",
                "drawdown_guard_delegated": decision.get("reason"),
            }
        return decision

    def _drawdown_guard_decision(self, action: str = "BUY", *, mark_prices: dict | None = None) -> dict:
        """계좌 MDD/일일 손실 가드의 판정(목표 비중 주문 여부와 상관없이 계산한 원래 결과)."""
        if str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}

        drawdown_cfg = (self.config.risk_params or {}).get("drawdown") or {}
        try:
            max_mdd = float(drawdown_cfg.get("max_portfolio_mdd") or 0)
            max_daily_loss = float(drawdown_cfg.get("max_daily_loss") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            return {
                "allowed": False,
                "reason": f"손실 한도 설정 오류: {exc}",
                "drawdown_guard_blocked": True,
                "drawdown_guard_type": "invalid_config",
                "mode": self.mode,
            }
        if (
            not math.isfinite(max_mdd)
            or not math.isfinite(max_daily_loss)
            or max_mdd < 0
            or max_daily_loss < 0
        ):
            return {
                "allowed": False,
                "reason": "손실 한도 설정에 NaN/Inf 또는 음수가 포함됨",
                "drawdown_guard_blocked": True,
                "drawdown_guard_type": "invalid_config",
                "mode": self.mode,
            }
        if max_mdd <= 0 and max_daily_loss <= 0:
            return {"allowed": True, "reason": ""}

        try:
            from core.portfolio_manager import PortfolioManager

            guard_pm = PortfolioManager(self.config, account_key=self.account_key)
            summary = (
                guard_pm.get_portfolio_summary(current_prices=mark_prices)
                if mark_prices else guard_pm.get_portfolio_summary()
            )
            if self.mode == "live" and summary.get("broker_balance_ok") is False:
                reason = (
                    "손실 한도 확인 실패: KIS 잔고 조회가 확인되지 않아 "
                    "DB 기준 평가금액으로 신규 매수를 판단하지 않습니다."
                )
                logger.warning("신규 매수 차단: {}", reason)
                return {
                    "allowed": False,
                    "reason": reason,
                    "drawdown_guard_blocked": True,
                    "drawdown_guard_type": "broker_balance_unavailable",
                    "broker_balance_source": summary.get("broker_balance_source"),
                    "broker_balance_error": summary.get("broker_balance_error"),
                    "mode": self.mode,
                }
            total_value = float(summary.get("total_value") or 0)
            if not math.isfinite(total_value) or total_value <= 0:
                reason = "손실 한도 확인 실패: 포트폴리오 평가금액 없음"
                logger.warning("신규 매수 차단: {}", reason)
                return {
                    "allowed": False,
                    "reason": reason,
                    "drawdown_guard_blocked": True,
                    "drawdown_guard_type": "unavailable",
                    "mode": self.mode,
                }

            mdd_pct = abs(float(summary.get("mdd") or 0))
            if not math.isfinite(mdd_pct):
                raise ValueError("포트폴리오 MDD가 NaN/Inf입니다")
            mdd_limit_pct = max_mdd * 100

            # 히스테리시스 게이트(상시 프로세스용 2차 방어): 상태 갱신(peak·halt 진입/해제)을
            # 정적 한도 체크보다 먼저 수행해야 한도 돌파 시 halt가 실제로 진입한다.
            # halt된 뒤에는 MDD가 한도의 절반 아래로 회복할 때까지 신규 BUY를 계속 차단 —
            # 한도 경계 바로 아래로 깜빡 회복했을 때 재진입→재돌파 반복을 막는다.
            # RiskManager 인스턴스 내 상태라 1회성 CLI에서는 peak이 현재값에서 시작해
            # 정적 체크와 동일하게 동작하고(추가 차단 없음), 상시 스케줄러에서만 누적된다.
            # 정적 체크보다 느슨해질 수는 없다(엄격히 추가 차단만).
            if max_mdd > 0:
                halt_state = self.risk_manager.check_mdd(total_value)
                if halt_state.get("is_halted"):
                    reason = (
                        f"MDD halt 유지 중(히스테리시스): 현재 MDD {halt_state.get('mdd', 0):.2f}% — "
                        f"한도의 절반({mdd_limit_pct / 2:.2f}%) 아래로 회복해야 신규 매수 재개"
                    )
                    logger.warning("신규 매수 차단: {}", reason)
                    return {
                        "allowed": False,
                        "reason": reason,
                        "drawdown_guard_blocked": True,
                        "drawdown_guard_type": "mdd_hysteresis",
                        "mdd": halt_state.get("mdd", 0),
                        "mdd_limit": round(mdd_limit_pct, 2),
                        "mode": self.mode,
                    }

            if max_mdd > 0 and mdd_pct >= mdd_limit_pct:
                reason = f"MDD 한도 도달: {mdd_pct:.2f}% >= {mdd_limit_pct:.2f}%"
                logger.warning("신규 매수 차단: {}", reason)
                return {
                    "allowed": False,
                    "reason": reason,
                    "drawdown_guard_blocked": True,
                    "drawdown_guard_type": "mdd",
                    "mdd": round(mdd_pct, 2),
                    "mdd_limit": round(mdd_limit_pct, 2),
                    "mode": self.mode,
                }

            baseline = self._daily_loss_baseline()
            if max_daily_loss > 0 and baseline is None and self._is_real_money_live():
                reason = (
                    "일일 손실 한도 확인 실패: 전일 포트폴리오 스냅샷이 없어 "
                    "실계좌 신규 매수를 차단합니다."
                )
                logger.warning("신규 매수 차단: {}", reason)
                return {
                    "allowed": False,
                    "reason": reason,
                    "drawdown_guard_blocked": True,
                    "drawdown_guard_type": "daily_loss_baseline_unavailable",
                    "mode": self.mode,
                }

            if max_daily_loss > 0 and baseline:
                baseline_value = float(baseline["total_value"])
                if not math.isfinite(baseline_value) or baseline_value <= 0:
                    raise ValueError("일일 손실 기준 평가금액이 유효하지 않습니다")

                # 입금은 손익이 아니며, 당일 입금이 실제 손실을 가려서도 안 된다.
                # 전일 스냅샷 측정 뒤의 순현금흐름을 제거한 경제적 PnL로 한도를 본다.
                boundary = baseline.get("created_at") or baseline.get("date")
                if hasattr(boundary, "to_pydatetime"):
                    boundary = boundary.to_pydatetime()
                cash_flow = 0.0
                if isinstance(boundary, datetime):
                    from database.repositories import get_cash_flow_total_between

                    cash_flow = get_cash_flow_total_between(
                        self.account_key,
                        boundary,
                        datetime.now(),
                        mode=self.mode,
                    )
                    cash_flow = float(cash_flow)
                    if not math.isfinite(cash_flow):
                        raise ValueError("일일 순현금흐름이 NaN/Inf입니다")

                daily_pnl = total_value - baseline_value - cash_flow
                if not math.isfinite(daily_pnl):
                    raise ValueError("일일 손익이 NaN/Inf입니다")
                daily_allowed = self.risk_manager.check_daily_loss(
                    daily_pnl,
                    baseline_value,
                )
                if not daily_allowed:
                    daily_loss_pct = abs(daily_pnl) / baseline_value * 100
                    daily_limit_pct = max_daily_loss * 100
                    reason = (
                        f"일일 손실 한도 도달: "
                        f"{daily_loss_pct:.2f}% >= {daily_limit_pct:.2f}%"
                    )
                    logger.warning("신규 매수 차단: {}", reason)
                    return {
                        "allowed": False,
                        "reason": reason,
                        "drawdown_guard_blocked": True,
                        "drawdown_guard_type": "daily_loss",
                        "daily_loss": round(daily_loss_pct, 2),
                        "daily_loss_limit": round(daily_limit_pct, 2),
                        "daily_loss_baseline": round(baseline_value, 0),
                        "daily_cash_flow": round(cash_flow, 0),
                        "mode": self.mode,
                    }
        except Exception as exc:
            reason = f"손실 한도 확인 실패: {exc}"
            logger.exception("신규 매수 차단: {}", reason)
            return {
                "allowed": False,
                "reason": reason,
                "drawdown_guard_blocked": True,
                "drawdown_guard_type": "unavailable",
                "mode": self.mode,
            }

        return {"allowed": True, "reason": ""}

    def _entry_liquidity_check(
        self,
        symbol: str,
        price: float,
        avg_daily_volume: float | None,
        action: str = "BUY",
    ) -> dict:
        """주문 직전 유동성 데이터가 없거나 하한 미달이면 신규 BUY를 차단한다."""
        if str(action).upper() != "BUY":
            return {"allowed": True, "reason": ""}

        liq = (self.config.risk_params or {}).get("liquidity_filter") or {}
        if not (liq.get("enabled", False) and liq.get("check_on_entry", True)):
            return {"allowed": True, "reason": ""}

        try:
            current_price = float(price or 0)
        except (TypeError, ValueError):
            current_price = 0.0
        if current_price <= 0:
            reason = f"유동성 확인 실패: {symbol} 현재가 없음"
            logger.warning("종목 {} 매수 스킵 (유동성): {}", symbol, reason)
            return {"allowed": False, "reason": reason, "liquidity_blocked": True}

        try:
            avg_volume = float(avg_daily_volume)
        except (TypeError, ValueError):
            avg_volume = 0.0
        if avg_volume <= 0:
            reason = f"유동성 확인 실패: {symbol} 20일 평균 거래량 데이터 없음"
            logger.warning("종목 {} 매수 스킵 (유동성): {}", symbol, reason)
            return {"allowed": False, "reason": reason, "liquidity_blocked": True}

        min_krw = float(liq.get("min_avg_trading_value_20d_krw", 5e9))
        est_trading_value = avg_volume * current_price
        if est_trading_value < min_krw:
            reason = (
                f"유동성 부족: 추정 일평균 거래대금 {est_trading_value/1e8:.0f}억 원 "
                f"< 하한 {min_krw/1e8:.0f}억 원"
            )
            logger.warning("종목 {} 매수 스킵 (유동성): {}", symbol, reason)
            return {
                "allowed": False,
                "reason": reason,
                "liquidity_blocked": True,
                "avg_daily_volume": avg_volume,
                "estimated_avg_trading_value_20d_krw": est_trading_value,
                "min_avg_trading_value_20d_krw": min_krw,
            }

        return {"allowed": True, "reason": ""}

    def _gap_up_entry_check(self, symbol: str, price: float) -> dict:
        """갭업 추격매수 방지용 최근 가격 조회는 실패 시 신규 BUY를 차단한다."""
        gap_cfg = (self.config.risk_params or {}).get("gap_risk", {})
        enabled = gap_cfg.get("enabled", False)
        if enabled is False or enabled is None:
            return {"allowed": True, "reason": ""}
        if enabled is not True:
            return {
                "allowed": False,
                "reason": "갭 리스크 설정 오류: enabled는 boolean이어야 함",
                "gap_risk_blocked": True,
            }
        try:
            threshold = float(gap_cfg.get("gap_up_entry_block"))
        except (TypeError, ValueError, OverflowError) as exc:
            return {
                "allowed": False,
                "reason": f"갭 리스크 설정 오류: {exc}",
                "gap_risk_blocked": True,
            }
        if not math.isfinite(threshold) or not (0 < threshold <= 1):
            return {
                "allowed": False,
                "reason": "갭 리스크 설정 오류: gap_up_entry_block은 (0,1]이어야 함",
                "gap_risk_blocked": True,
            }

        try:
            from core.data_collector import DataCollector

            df_recent = DataCollector().fetch_stock(symbol)
        except Exception as exc:
            reason = f"갭 리스크 확인 실패: {symbol} 최근 가격 조회 실패 ({exc})"
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason)
            return {"allowed": False, "reason": reason, "gap_risk_blocked": True}

        if df_recent is None or len(df_recent) < 2 or "close" not in df_recent.columns:
            reason = f"갭 리스크 확인 실패: {symbol} 최근 가격 데이터 부족"
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason)
            return {"allowed": False, "reason": reason, "gap_risk_blocked": True}

        try:
            prev_close = float(df_recent["close"].iloc[-2])
            today_open = (
                float(df_recent["open"].iloc[-1])
                if "open" in df_recent.columns
                else float(price or 0)
            )
        except (TypeError, ValueError) as exc:
            reason = f"갭 리스크 확인 실패: {symbol} 가격 데이터 해석 실패 ({exc})"
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason)
            return {"allowed": False, "reason": reason, "gap_risk_blocked": True}

        if (
            not math.isfinite(prev_close)
            or not math.isfinite(today_open)
            or prev_close <= 0
            or today_open <= 0
        ):
            reason = f"갭 리스크 확인 실패: {symbol} 기준 가격 없음"
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason)
            return {"allowed": False, "reason": reason, "gap_risk_blocked": True}

        gap_pct = (today_open - prev_close) / prev_close
        if gap_pct >= threshold:
            reason = (
                f"갭업 +{gap_pct*100:.1f}% "
                f"(기준 +{threshold*100:.0f}%) — 추격매수 차단"
            )
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason)
            return {"allowed": False, "reason": reason, "gap_risk_blocked": True}

        return {"allowed": True, "reason": ""}

    @staticmethod
    def _is_emergency_sell_reason(reason: str) -> bool:
        """손실 방어용 청산은 최소 보유 기간보다 우선한다."""
        text = str(reason or "").strip()
        normalized = text.upper()
        if normalized in {"STOP_LOSS", "TRAILING_STOP", "GAP_DOWN", "BLACKSWAN"}:
            return True
        emergency_keywords = (
            "블랙스완",
            "갭다운",
            "긴급 전량 청산",
            "--mode liquidate",
            "강제 청산",
        )
        return any(keyword in text for keyword in emergency_keywords)

    @staticmethod
    def _positive_order_price(price) -> float | None:
        """주문·손절 판단에 쓸 수 있는 양수 가격만 통과시킨다."""
        try:
            order_price = float(price)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(order_price) or order_price <= 0:
            return None
        return order_price

    @staticmethod
    def _finite_amount(value, *, positive: bool = False) -> float | None:
        """주문 경계에서 NaN/Inf와 음수 자금 값을 거부한다."""
        try:
            amount = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(amount):
            return None
        if positive and amount <= 0:
            return None
        if not positive and amount < 0:
            return None
        return amount

    def _marked_position_value(self, position, mark_prices: dict | None) -> float:
        """보유 평가액. 현재가가 주어지면 시가, 없으면 투자원금(기존 기준).

        자본(capital)을 시가 총자산으로 넘기는 호출부는 보유분도 시가로 재야 비율이
        맞는다 — 분자는 원가, 분모는 시가면 하락장에서 비중이 부풀어 보인다.
        """
        if mark_prices:
            symbol = str(getattr(position, "symbol", ""))
            try:
                mark = float(mark_prices.get(symbol) or 0)
                qty = float(getattr(position, "quantity", 0) or 0)
            except (TypeError, ValueError):
                mark, qty = 0.0, 0.0
            if math.isfinite(mark) and mark > 0 and math.isfinite(qty):
                return mark * qty
            logger.warning("종목 {} 현재가 없음 — 노출 판단에 투자원금 사용", symbol)
        return self._position_invested_value(position)

    @staticmethod
    def _position_invested_value(position) -> float:
        value = getattr(position, "total_invested", None)
        if value is None:
            value = float(getattr(position, "avg_price", 0) or 0) * int(
                getattr(position, "quantity", 0) or 0
            )
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError("포지션 투자금에 NaN/Inf 또는 음수가 포함됨")
        return value

    @observe_execution("BUY")
    def execute_buy(
        self,
        symbol: str,
        price: float,
        capital: float,
        available_cash: float = None,
        current_invested: float = None,
        atr: float = None,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        signal_at: "datetime | None" = None,
        execution_session_id: str = "",
    ) -> dict:
        """
        매수 주문 실행

        Args:
            symbol: 종목 코드
            price: 현재가 (매수 예정 가격)
            capital: 현재 총 자본
            atr: ATR 값 (변동성 기반 손절 시)
            signal_score: 매매 신호 점수
            reason: 매매 사유
            strategy: 전략명
            avg_daily_volume: 일평균 거래량 (제공 시 거래량 기반 동적 슬리피지 적용, 소형주 등 고슬리피지 반영)

        Returns:
            주문 결과 딕셔너리
        """
        with PositionLock():
            return self._execute_buy_impl(
                symbol, price, capital, available_cash, current_invested, atr, signal_score, reason, strategy, avg_daily_volume, signal_at=signal_at, execution_session_id=execution_session_id
            )

    def _execute_buy_impl(
        self,
        symbol: str,
        price: float,
        capital: float,
        available_cash: float = None,
        current_invested: float = None,
        atr: float = None,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        signal_at: "datetime | None" = None,
        execution_session_id: str = "",
    ) -> dict:
        """매수 주문 실제 로직 (Lock 내부에서 호출)."""
        halt_check = self._global_trading_halt_check(
            "BUY",
            symbol=symbol,
            strategy=strategy,
        )
        if not halt_check["allowed"]:
            return {"success": False, **halt_check}

        live_gate_check = self._live_buy_gate_check("BUY")
        if not live_gate_check["allowed"]:
            return {"success": False, **live_gate_check}

        order_price = self._positive_order_price(price)
        if order_price is None:
            reason_text = f"매수 가격 확인 실패: {symbol} 현재가 없음"
            logger.warning("종목 {} 매수 스킵: {}", symbol, reason_text)
            return {"success": False, "reason": reason_text, "price_invalid": True}
        price = order_price

        cash_was_unspecified = available_cash is None
        checked_capital = self._finite_amount(capital, positive=True)
        checked_cash = self._finite_amount(
            capital if available_cash is None else available_cash,
            positive=True,
        )
        checked_invested = (
            None
            if current_invested is None
            else self._finite_amount(current_invested)
        )
        if (
            checked_capital is None
            or checked_cash is None
            or current_invested is not None and checked_invested is None
        ):
            return {
                "success": False,
                "reason": "자본/가용현금/투자금에 NaN/Inf·0 이하 또는 음수가 포함됨",
                "capital_invalid": True,
            }
        capital = checked_capital
        available_cash = checked_cash

        if self._should_block_new_buy_volatility_window():
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            logger.info(
                "[OrderExecutor] 장 초반/마감 변동성 구간 신규 매수 차단: {} {}",
                symbol, now_str,
            )
            return {"success": False, "reason": "장 초반/마감 진입 차단 시간대"}

        # 시장 국면에 따른 손절/익절 배수 조정
        regime_sl_mult = 1.0
        regime_tp_mult = 1.0
        try:
            from core.market_regime import get_regime_adjusted_params
            regime_adj = get_regime_adjusted_params(self.config)
            if not regime_adj.get("allow_buys", True):
                reason_text = (
                    "시장이 하락 추세이거나 추세를 확인하지 못해 신규 매수를 막았습니다: "
                    f"{regime_adj.get('regime', 'unknown')}"
                )
                logger.warning("종목 {} 매수 스킵: {}", symbol, reason_text)
                return {
                    "success": False,
                    "reason": reason_text,
                    "market_regime_blocked": True,
                    "market_regime": regime_adj.get("regime", "unknown"),
                    "market_regime_details": regime_adj.get("details", {}),
                }
            regime_sl_mult = regime_adj.get("stop_loss_multiplier", 1.0)
            regime_tp_mult = regime_adj.get("take_profit_multiplier", 1.0)
            if regime_sl_mult != 1.0 or regime_tp_mult != 1.0:
                logger.info(
                    "시장 국면 [{}]: 손절×{:.2f}, 익절×{:.2f}",
                    regime_adj["regime"], regime_sl_mult, regime_tp_mult,
                )
        except Exception as exc:
            # 비활성 필터의 부가 로직 실패는 기존 동작을 유지하되, 필터가 켜진 상태에서
            # 국면 판별 자체가 실패하면 unknown으로 간주해 신규 BUY를 fail-closed 한다.
            if bool(self.config.trading.get("market_regime_filter", False)):
                reason_text = f"시장 추세를 확인하다 오류가 나서 신규 매수를 막았습니다: {exc}"
                logger.exception("종목 {} 매수 스킵: {}", symbol, reason_text)
                return {
                    "success": False,
                    "reason": reason_text,
                    "market_regime_blocked": True,
                    "market_regime": "unknown",
                    "market_regime_details": {
                        "reason": "market_regime_module_failed",
                        "error": str(exc),
                        "fail_closed": True,
                    },
                }
            logger.debug("비활성 시장 국면 필터 부가 로직 생략: {}", exc)

        sizing_costs = self.risk_manager.calculate_transaction_costs(
            price,
            1,
            "BUY",
            avg_daily_volume=avg_daily_volume,
            symbol=symbol,
        )
        sizing_entry_price = float(sizing_costs.get("execution_price", price) or price)

        # 손절가 계산 (국면 배수 적용). 수량 산정은 예상 체결가 기준으로 보수화한다.
        stop_loss = self.risk_manager.calculate_stop_loss(
            sizing_entry_price,
            atr,
            regime_multiplier=regime_sl_mult,
        )

        # 포지션 크기 계산 (1% 룰 + 신호 강도 스케일링)
        quantity = self.risk_manager.calculate_position_size(
            capital,
            sizing_entry_price,
            stop_loss,
            signal_score=signal_score,
        )

        if quantity <= 0:
            logger.warning("종목 {} 매수 수량 0 — 주문 스킵", symbol)
            return {"success": False, "reason": "계산된 수량이 0"}

        # 상관관계 기반 포지션 축소
        positions = get_all_positions(
            account_key=self.account_key if self.account_key else None,
            mode=self.mode,
        )
        try:
            persisted_invested = sum(
                self._position_invested_value(position) for position in positions
            )
            # 호출자가 전달한 값이 오래됐거나 작더라도 DB에 이미 존재하는 노출을
            # 무시해 한도를 낮출 수 없게 한다.
            checked_invested = max(checked_invested or 0.0, persisted_invested)
            if cash_was_unspecified:
                # 현금 미전달 시 총자산 전체를 현금으로 간주하지 않는다.
                checked_cash = max(0.0, capital - persisted_invested)
                available_cash = checked_cash
        except (TypeError, ValueError, OverflowError) as exc:
            return {
                "success": False,
                "reason": f"현재 투자금 확인 실패: {exc}",
                "capital_invalid": True,
            }
        existing_symbols = [p.symbol for p in positions]
        corr_result = self.risk_manager.check_correlation_risk(symbol, existing_symbols)
        if corr_result.get("blocked"):
            logger.warning("종목 {} 매수 스킵: {}", symbol, corr_result["reason"])
            return {
                "success": False,
                "reason": corr_result["reason"],
                "correlation_risk_blocked": True,
            }
        if corr_result["scale"] < 1.0:
            scaled_qty = max(1, int(quantity * corr_result["scale"]))
            logger.info(
                "종목 {} 상관관계 축소: {}주 → {}주 ({})",
                symbol, quantity, scaled_qty, corr_result["reason"],
            )
            quantity = scaled_qty

        # 갭 리스크 체크: 당일 시가가 전일 종가 대비 큰 폭 갭업이면 매수 차단
        gap_check = self._gap_up_entry_check(symbol, price)
        if not gap_check["allowed"]:
            return {"success": False, "reason": gap_check["reason"]}

        # 실적 발표일 필터: 전후 N일 이내이면 신규 매수 금지
        skip_earnings_days = int(self.config.trading.get("skip_earnings_days", 0))
        if skip_earnings_days > 0:
            from core.earnings_filter import is_near_earnings
            near, reason_earn = is_near_earnings(
                symbol,
                skip_days=skip_earnings_days,
                config=self.config,
            )
            if near:
                logger.warning("종목 {} 매수 스킵 (실적 필터): {}", symbol, reason_earn)
                return {"success": False, "reason": reason_earn}

        # 분산 투자 체크 (업종 비중 포함, 상관 체크에서 이미 조회한 positions 재활용)
        sector_map = self._get_sector_map_cached()
        div_check = self.risk_manager.check_diversification(
            len(positions),
            sizing_entry_price * quantity,
            capital,
            available_cash=available_cash,
            current_invested=checked_invested,
            symbol=symbol,
            sector_map=sector_map,
            positions=positions,
            existing_position_value=next(
                (
                    float(getattr(p, "total_invested", 0) or 0)
                    for p in positions
                    if getattr(p, "symbol", "") == symbol
                ),
                0.0,
            ),
            is_new_position=not any(
                getattr(p, "symbol", "") == symbol for p in positions
            ),
        )
        if not div_check["can_buy"]:
            logger.warning("종목 {} 매수 불가: {}", symbol, div_check["reason"])
            return {"success": False, "reason": div_check["reason"]}

        # 전략 성과 열화 감지 (최근 N건 승률 하한)
        from database.repositories import get_recent_sell_trades
        recent_sells = get_recent_sell_trades(
            limit=self.risk_manager.risk_params.get("performance_degradation", {}).get("recent_trades", 20),
            mode=self.mode,
            account_key=self.account_key if self.account_key else None,
        )
        perf_check = self.risk_manager.check_recent_performance(recent_sells)
        if not perf_check.get("allowed", True):
            logger.warning("종목 {} 매수 불가 (성과 열화): {}", symbol, perf_check.get("reason", ""))
            return {"success": False, "reason": perf_check.get("reason", "성과 열화로 매수 중단")}

        # 거래 비용 계산 (avg_daily_volume 있으면 거래량 기반 동적 슬리피지 적용)
        costs = self.risk_manager.calculate_transaction_costs(
            price, quantity, "BUY", avg_daily_volume=avg_daily_volume, symbol=symbol,
        )
        estimated_fill_price = float(costs.get("execution_price", price) or price)

        # 음수 캐시 방지: 가용 현금이 0 이하이면 즉시 거부
        if available_cash <= 0:
            logger.warning(
                "종목 {} 매수 불가: 가용 현금 {:,.0f}원 (0 이하)",
                symbol, available_cash,
            )
            return {"success": False, "reason": "가용 현금 부족 (0 이하)"}

        total_required = (estimated_fill_price * quantity) + float(costs.get("commission", 0) or 0)
        if total_required > available_cash:
            logger.warning(
                "종목 {} 매수 불가: 필요 현금 {:,.0f}원 > 사용 가능 현금 {:,.0f}원",
                symbol, total_required, available_cash,
            )
            return {"success": False, "reason": "사용 가능 현금 부족"}

        # 주문 전 안전 체크
        pre_check = self._pre_order_check(
            symbol=symbol,
            action="BUY",
            strategy=strategy,
            candidate_notional=estimated_fill_price * quantity,
            price=price,
            avg_daily_volume=avg_daily_volume,
        )
        if not pre_check["allowed"]:
            result = {"success": False, **pre_check}
            result.pop("allowed", None)
            return result

        # ── 상태기계 기반 주문 처리 ──
        expected_price = float(price)

        # 1) OrderRecord 생성 (NEW)
        order = self.order_book.create_order(
            symbol=symbol, action="BUY", requested_qty=quantity,
            requested_price=expected_price, strategy=strategy,
            account_key=self.account_key, mode=self.mode,
        )
        observe_order_created(order)

        # 2) 중복 주문 확인 (OrderBook 기반 + 기존 guard)
        existing_open = [o for o in self.order_book.get_open_orders(symbol)
                         if o.order_id != order.order_id]
        if existing_open:
            order.transition(OrderStatus.REJECTED, reason="중복 주문: 미완료 주문 존재")
            self._persist_order_record(order)
            result = {"success": False, "reason": f"{symbol} 미완료 주문 존재"}
            if self.mode == "live":
                result.update({"requires_reconcile": True, "persistent_order_block": True})
            return result

        # 3) Submit → broker/simulated event → FILLED
        fill_price = expected_price
        actual_slippage_pct = None

        if self.mode == "live":
            ttl_seconds = self._safe_order_guard_ttl(
                "pending_order_ttl_seconds",
                default=600,
                minimum=60,
            )
            persistent_block = self._persistent_live_order_block(symbol, order)
            if persistent_block:
                return persistent_block
            live_unfilled_block = self._live_unfilled_order_block(symbol, order)
            if live_unfilled_block:
                self._persist_order_record(order)
                return live_unfilled_block

            guard_block = self._claim_live_order_guard(symbol, order, ttl_seconds)
            if guard_block:
                return guard_block
            order.transition(OrderStatus.SUBMITTED)
            self._persist_order_record(order)

            order_result = self._execute_authorized_kis_order(
                self.kis_api.buy_order, symbol, quantity, int(price),
                symbol=symbol, action="BUY", price=price, quantity=quantity,
                strategy=strategy, signal_score=signal_score, reason=reason,
            )
            if order_result is ORDER_RESPONSE_UNKNOWN:
                return self._unknown_response_result(order, "BUY")
            if order_result is None:
                order.transition(OrderStatus.REJECTED, reason="KIS API 3회 재시도 실패")
                OrderGuard.clear(symbol)
                self._persist_order_record(order)
                return {"success": False, "reason": "KIS API 주문 실패 (3회 재시도 후, dead-letter 저장됨)"}

            order.transition(OrderStatus.ACKED, broker_order_id=str(order_result.get("odno", "")))
            self._persist_order_record(order)
            execution = self._resolve_live_execution(
                symbol, expected_price, order_result if isinstance(order_result, dict) else None,
                requested_qty=quantity,
            )
            if not execution["confirmed"]:
                self._mark_partial_live_execution(order, execution)
                return self._pending_live_execution_result(
                    order=order,
                    action="BUY",
                    execution=execution,
                )
            fill_price = float(execution["fill_price"])
            actual_slippage_pct = execution["actual_slippage_pct"]
            self._report_execution_slippage(symbol, "BUY", expected_price, fill_price, actual_slippage_pct)
            # FILLED 전이 — 이 시점에서만 position/trade 반영
            order.transition(OrderStatus.FILLED, fill_qty=quantity, fill_price=fill_price)
            self._persist_order_record(order)
        else:
            # Paper mode: simulated broker event
            order.transition(OrderStatus.SUBMITTED)
            order.transition(OrderStatus.ACKED)
            # Paper에서는 슬리피지 적용 후 즉시 FILLED (simulated fill)
            costs = self.risk_manager.calculate_transaction_costs(
                expected_price, quantity, "BUY", avg_daily_volume=avg_daily_volume, symbol=symbol,
            )
            fill_price = costs["execution_price"]
            order.transition(OrderStatus.FILLED, fill_qty=quantity, fill_price=fill_price)

        # 4) FILLED 상태에서만 DB 반영 (invariant: fill 전 position 없음)
        assert order.status == OrderStatus.FILLED, f"DB 반영 시점에 FILLED가 아님: {order.status}"

        _trade = None
        try:
            if self.mode == "live":
                costs = self.risk_manager.calculate_transaction_costs(
                    fill_price, quantity, "BUY", avg_daily_volume=avg_daily_volume, symbol=symbol,
                )

            stop_loss = self.risk_manager.calculate_stop_loss(
                fill_price,
                atr,
                regime_multiplier=regime_sl_mult,
            )
            tp_info = self.risk_manager.calculate_take_profit(
                fill_price,
                regime_multiplier=regime_tp_mult,
            )
            trailing_stop = self.risk_manager.calculate_trailing_stop(fill_price, atr)

            _order_at = datetime.now()
            _trade = save_trade(
                symbol=symbol, action="BUY", price=fill_price, quantity=quantity,
                commission=costs["commission"], tax=0, slippage=costs["slippage"],
                strategy=strategy, signal_score=signal_score, reason=reason,
                mode=self.mode, account_key=self.account_key,
                signal_at=signal_at or _order_at, order_at=_order_at,
                expected_price=expected_price,
                actual_slippage_pct=actual_slippage_pct if self.mode == "live" else None,
                execution_session_id=execution_session_id,
                order_id=order.order_id,
            )
            _log_op_event("SIGNAL", f"BUY {symbol} {quantity}주 @ {price:,.0f}원",
                           symbol=symbol, strategy=strategy, mode=self.mode)
            save_position(
                symbol=symbol, avg_price=fill_price, quantity=quantity,
                stop_loss_price=stop_loss, take_profit_price=tp_info["target_final"],
                trailing_stop_price=trailing_stop, strategy=strategy,
                account_key=self.account_key,
                mode=self.mode,
            )
        except Exception as exc:
            # 원장 보상 롤백: 매매만 남으면 현금만 차감된 반쪽 원장 — 유령 낙폭과
            # 가드 오발동의 뿌리(2026-07-07 실측). 되돌리고 실패를 위로 알린다.
            if _trade is not None:
                try:
                    delete_trade_by_id(_trade.id)
                except Exception:
                    logger.exception("체결 후 BUY 매매기록 보상 삭제 실패: {}", symbol)
            self._halt_after_post_fill_ledger_failure(
                order=order,
                action="BUY",
                error=exc,
            )
            raise

        if self.mode == "live":
            # 브로커 체결과 Trade/Position 원장이 모두 영속화된 뒤에만 해제한다.
            OrderGuard.clear(symbol)

        # 매매 로그
        log_trade("BUY", symbol, fill_price, quantity, reason)

        result = {
            "success": True,
            "symbol": symbol,
            "action": "BUY",
            "price": fill_price,
            "quantity": quantity,
            "total_amount": fill_price * quantity,
            "stop_loss": stop_loss,
            "take_profit": tp_info["target_final"],
            "trailing_stop": trailing_stop,
            "costs": costs,
            "mode": self.mode,
            "execution_session_id": execution_session_id,
            "order_id": order.order_id,
        }

        logger.info(
            "✅ 매수 완료: {} {}주 @ {:,.0f}원 | 손절={:,.0f} | 익절={:,.0f}",
            symbol, quantity, fill_price, stop_loss, tp_info["target_final"],
        )

        return result

    @observe_execution("BUY")
    def execute_buy_quantity(
        self,
        symbol: str,
        price: float,
        quantity: int,
        capital: float,
        available_cash: float,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        atr: float = None,
        execution_session_id: str = "",
        weight_policy_managed: bool = False,
        risk_levels: dict = None,
        exposure_limits: dict = None,
        mark_prices: dict = None,
        basket_drawdown_rule: bool = False,
        earnings_filter_exempt: bool = False,
    ) -> dict:
        """Execute a fixed-quantity buy (paper or live).

        Portfolio target-weight adapters (바스켓 리밸런싱, target-weight pilot)는
        목표 비중으로 수량을 이미 정하므로, 일반 1%-룰 사이저가 이를 덮어쓰면 안 된다.
        live에서도 주문 집행(OrderGuard·미체결조회·체결확인·reconcile)은 일반 매수와
        동일한 안전 장치를 거친다. 사이징만 건너뛰고 집행은 동일하다.

        weight_policy_managed: 호출부가 사전 승인된 목표 비중표(baskets.yaml 등)로
            종목 구성과 상한을 이미 결정했음을 뜻한다. 이 경우 쌍별 상관 거부권만
            건너뛴다 — 나머지 게이트(노출 상한·업종·유동성·갭·실적·현금·거래중단)는
            그대로 적용된다. 자세한 근거는 _execute_buy_quantity_impl의 상관 체크 참조.
        risk_levels: {"stop_loss_price", "take_profit_price", "trailing_stop_price"}로
            진입 시 리스크 레벨을 명시 지정한다(None인 키는 미설정). 미전달 시 전역
            risk_params 기준으로 계산한다.
        mark_prices: 보유 종목 현재가. 주어지면 노출 상한·낙폭 가드를 시가로 잰다.
            호출부(리밸런서)는 시가로 주문을 계획하는데 주문 단계가 평균단가로 재면
            하락장에서 계획한 보충 매수가 '투자 비중 초과'로 거부된다(재현: 시장 -15%에서
            시가 60.0% 주문이 원가 62.1%로 계산돼 거부).
        basket_drawdown_rule: 호출한 바스켓이 자기 낙폭 규칙(overlays.drawdown_guard)을
            켜 두었는지. 켜 둔 바스켓의 목표 비중 주문만 계좌 MDD·일일 손실 가드를 그
            규칙에 맡긴다. 규칙이 없는 바스켓까지 넘기면 계좌 가드가 계산만 되고 아무도
            적용하지 않는다(live에서는 원래 작동하던 안전판이 사라진다).
        earnings_filter_exempt: 목표 비중표로 집행하는 바스켓이 실적일 매수 금지를 쓰지
            않겠다고 정한 경우(core.basket_risk.skips_earnings_filter). weight_policy_managed
            주문에서만 효력이 있다.
        """
        with PositionLock():
            result = self._execute_buy_quantity_impl(
                symbol=symbol,
                price=price,
                quantity=quantity,
                capital=capital,
                available_cash=available_cash,
                signal_score=signal_score,
                reason=reason,
                strategy=strategy,
                avg_daily_volume=avg_daily_volume,
                atr=atr,
                execution_session_id=execution_session_id,
                weight_policy_managed=weight_policy_managed,
                risk_levels=risk_levels,
                exposure_limits=exposure_limits,
                mark_prices=mark_prices,
                basket_drawdown_rule=basket_drawdown_rule,
                earnings_filter_exempt=earnings_filter_exempt,
            )
        if not result.get("success"):
            self._report_buy_rejection(symbol, strategy, result)
        return result

    def _report_buy_rejection(self, symbol: str, strategy: str, result: dict) -> None:
        """매수 거부 사유를 남긴다 — 그동안 요약의 '실패 N건'만 보여 보호 동작과
        계획·실행 불일치를 구분할 수 없었다(kr_pocket 같은 주문이 3주간 7회 거부됐는데
        사유가 어디에도 없었다). 같은 날 같은 사유는 이벤트를 한 번만 남긴다."""
        reason = str(result.get("reason") or "사유 미상")
        logger.warning("매수 거부 {} ({}): {}", symbol, strategy or "-", reason)
        try:
            from core.cycle_observability import record_event_once_per_day

            record_event_once_per_day(
                "ORDER_REJECTED",
                f"매수 거부 {symbol}: {reason}",
                severity="warning",
                strategy=strategy or None,
                mode=self.mode,
                symbol=str(symbol),
                dedupe_key=reason[:300],
            )
        except Exception as exc:
            logger.warning("매수 거부 이벤트 기록 실패: {}", exc)

    def _execute_buy_quantity_impl(
        self,
        symbol: str,
        price: float,
        quantity: int,
        capital: float,
        available_cash: float,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        atr: float = None,
        execution_session_id: str = "",
        weight_policy_managed: bool = False,
        risk_levels: dict = None,
        exposure_limits: dict = None,
        mark_prices: dict = None,
        basket_drawdown_rule: bool = False,
        earnings_filter_exempt: bool = False,
    ) -> dict:
        # live 고정수량 BUY도 일반 BUY와 동일하게 canonical live gate 통과 executor에서만 허용.
        # (기존 paper-only 차단을 제거하면서 이 게이트가 그 안전 역할을 승계한다.)
        halt_check = self._global_trading_halt_check(
            "BUY",
            symbol=symbol,
            strategy=strategy,
        )
        if not halt_check["allowed"]:
            return {"success": False, **halt_check}

        live_gate_check = self._live_buy_gate_check("BUY")
        if not live_gate_check["allowed"]:
            return {"success": False, **live_gate_check}

        try:
            quantity_value = float(quantity)
            quantity = int(quantity_value)
        except (TypeError, ValueError, OverflowError):
            quantity = 0
            quantity_value = 0
        if not math.isfinite(quantity_value) or quantity_value != quantity:
            return {"success": False, "reason": "quantity must be a finite integer"}
        if quantity <= 0:
            return {"success": False, "reason": "quantity must be positive"}
        order_price = self._positive_order_price(price)
        if order_price is None:
            return {
                "success": False,
                "reason": f"매수 가격 확인 실패: {symbol} 현재가 없음",
                "price_invalid": True,
            }
        price = order_price

        checked_capital = self._finite_amount(capital, positive=True)
        checked_cash = self._finite_amount(available_cash, positive=True)
        if checked_capital is None or checked_cash is None:
            return {
                "success": False,
                "reason": "자본/가용현금에 NaN/Inf·0 이하가 포함됨",
                "capital_invalid": True,
            }
        capital = checked_capital
        available_cash = checked_cash

        if self._should_block_new_buy_volatility_window():
            return {"success": False, "reason": "장 초반/마감 진입 차단 시간대"}

        costs = self.risk_manager.calculate_transaction_costs(
            price, quantity, "BUY", avg_daily_volume=avg_daily_volume, symbol=symbol,
        )
        expected_price = float(price)
        fill_price = float(costs["execution_price"])
        total_required = fill_price * quantity + float(costs.get("commission", 0) or 0)
        if not math.isfinite(total_required) or total_required <= 0:
            return {
                "success": False,
                "reason": "예상 주문금액이 유효하지 않습니다",
                "capital_invalid": True,
            }
        if total_required > available_cash:
            return {
                "success": False,
                "reason": "사용 가능 현금 부족",
                "required": total_required,
                "available_cash": available_cash,
            }

        # 영속 HALT·월간 cap·drawdown·paper governance·유동성은 외부 가격/실적
        # 조회보다 먼저 확인한다. 이미 차단된 주문이 불필요한 네트워크 호출을 하지
        # 않게 하고, 운영 차단 사유의 우선순위를 일관되게 유지한다.
        pre_check = self._pre_order_check(
            symbol=symbol,
            action="BUY",
            strategy=strategy,
            candidate_notional=fill_price * quantity,
            price=price,
            avg_daily_volume=avg_daily_volume,
            mark_prices=mark_prices,
            weight_policy_managed=weight_policy_managed,
            drawdown_delegable=weight_policy_managed and bool(basket_drawdown_rule),
        )
        if not pre_check["allowed"]:
            result = {"success": False, **pre_check}
            result.pop("allowed", None)
            return result

        try:
            positions = get_all_positions(
                account_key=self.account_key if self.account_key else None,
                mode=self.mode,
            )
            invested_values = [
                self._marked_position_value(position, mark_prices)
                for position in positions
            ]
        except Exception as exc:
            return {
                "success": False,
                "reason": f"현재 포지션 노출 확인 실패: {exc}",
                "exposure_check_failed": True,
            }
        existing_position_value = sum(
            value
            for position, value in zip(positions, invested_values)
            if str(getattr(position, "symbol", "")) == str(symbol)
        )
        div_cfg = (self.config.risk_params or {}).get("diversification", {}) or {}
        max_sector_ratio = div_cfg.get("max_sector_ratio")
        try:
            parsed_sector_ratio = (
                None if max_sector_ratio is None else float(max_sector_ratio)
            )
        except (TypeError, ValueError, OverflowError):
            parsed_sector_ratio = None
        need_sector_map = bool(
            parsed_sector_ratio is not None
            and math.isfinite(parsed_sector_ratio)
            and parsed_sector_ratio > 0
            and (
                bool(positions)
                or (fill_price * quantity) / capital > parsed_sector_ratio
            )
        )
        sector_map = self._get_sector_map_cached() if need_sector_map else None
        exposure_check = self.risk_manager.check_diversification(
            current_positions=len(positions),
            position_value=fill_price * quantity,
            total_value=capital,
            available_cash=available_cash,
            current_invested=sum(invested_values),
            symbol=symbol,
            sector_map=sector_map,
            # 업종 비중도 같은 기준으로 잰다 — 총자산을 시가로 넘기면서 업종 보유분만
            # 원가로 두면 손실 구간에서 업종 비중이 부풀어 보인다.
            positions=(
                None if not need_sector_map
                else [
                    SimpleNamespace(
                        symbol=getattr(p, "symbol", ""), total_invested=value,
                        quantity=getattr(p, "quantity", 0), avg_price=getattr(p, "avg_price", 0),
                    )
                    for p, value in zip(positions, invested_values)
                ] if mark_prices else positions
            ),
            existing_position_value=existing_position_value,
            is_new_position=not any(
                str(getattr(position, "symbol", "")) == str(symbol)
                for position in positions
            ),
            # 전역 상한은 재량 매매용 안전판이다. 목표 비중을 명시로 선언한 바스켓에는
            # 그 설계 자체를 불가능하게 만든다 — kr_pocket 설계는 종목당 47.5% / 투자
            # 95%인데 전역은 20% / 70%라, 적립금이 들어와도 매수가 전부 거부됐다.
            # 상한을 없애는 게 아니라 '그 바스켓이 선언한 비중 + 허용 드리프트'로
            # 바꿔 단다(계산은 호출부인 리밸런서가 한다). 승인된 비중표가 없는 주문은
            # 그대로 전역 상한을 쓴다.
            exposure_limits=exposure_limits if weight_policy_managed else None,
        )
        if not exposure_check["can_buy"]:
            return {
                "success": False,
                "reason": exposure_check["reason"],
                "exposure_limit_blocked": True,
            }

        # 고정수량 어댑터도 일반 BUY의 전략 리스크 필터를 우회할 수 없다.
        # 축소 권고가 나온 경우 목표 수량을 조용히 바꾸지 않고 주문을 거부한다.
        #
        # 예외: weight_policy_managed(사전 승인된 목표 비중표로 집행)면 쌍별 상관
        # 거부권을 적용하지 않는다. 상관 게이트의 목적은 '독립적인 신호들이 우연히
        # 겹쳐 한 방향에 몰리는 것'을 막는 것인데, 목표 비중표는 종목 구성과 종목별
        # 상한을 운영자가 이미 명시로 정해 둔 분산 정책 그 자체다. 그 위에 쌍별
        # 상관 거부권을 또 얹으면 분산을 이중으로 계산하는 셈이고, 하락장에서는
        # 대형주 상관이 일제히 1에 수렴하므로 '설계대로 채우는 주문'이 전부 거부돼
        # 구조적 교착이 된다. 집중도는 max_position_ratio·max_sector_ratio·
        # max_investment_ratio가 아래에서 그대로 강제한다.
        if weight_policy_managed:
            logger.debug(
                "종목 {} 쌍별 상관 거부권 미적용 — 사전 승인된 목표 비중표로 집행 "
                "(집중도는 비중/업종/노출 상한이 강제)", symbol,
            )
        else:
            existing_symbols = [str(getattr(p, "symbol", "")) for p in positions]
            corr_result = self.risk_manager.check_correlation_risk(
                symbol,
                existing_symbols,
            )
            if corr_result.get("blocked") or float(corr_result.get("scale", 1.0)) < 1.0:
                return {
                    "success": False,
                    "reason": corr_result.get("reason") or "고상관 포지션 축소 필요",
                    "correlation_risk_blocked": True,
                }

        gap_check = self._gap_up_entry_check(symbol, price)
        if not gap_check["allowed"]:
            return {"success": False, **gap_check}

        try:
            raw_skip_days = self.config.trading.get("skip_earnings_days", 0)
            if isinstance(raw_skip_days, bool):
                raise ValueError("boolean skip_earnings_days")
            skip_earnings_days = int(raw_skip_days)
            if skip_earnings_days < 0:
                raise ValueError("negative skip_earnings_days")
        except (TypeError, ValueError, OverflowError) as exc:
            return {
                "success": False,
                "reason": f"실적 발표일 필터 설정 오류: {exc}",
                "earnings_filter_blocked": True,
            }
        # ETF·펀드는 실적 발표일도 DART 기업코드도 없다. 이 필터는 fail-closed라
        # 그대로 두면 '실적일 조회 불가'로 영원히 매수가 막힌다(kr_pocket 실측).
        if skip_earnings_days > 0 and is_non_company_symbol(
            symbol, self.config.risk_params
        ):
            logger.debug("종목 {} 실적 필터 면제 — 개별 기업이 아님(ETF/펀드)", symbol)
            skip_earnings_days = 0
        if skip_earnings_days > 0 and weight_policy_managed and earnings_filter_exempt:
            logger.debug("종목 {} 실적 필터 제외 — 바스켓이 정한 비중 맞춤 매수", symbol)
            skip_earnings_days = 0
        if skip_earnings_days > 0:
            try:
                from core.earnings_filter import is_near_earnings

                near_earnings, earnings_reason = is_near_earnings(
                    symbol,
                    skip_days=skip_earnings_days,
                    config=self.config,
                )
            except Exception as exc:
                return {
                    "success": False,
                    "reason": f"실적 발표일 확인 실패: {exc}",
                    "earnings_filter_blocked": True,
                }
            if near_earnings:
                return {
                    "success": False,
                    "reason": earnings_reason,
                    "earnings_filter_blocked": True,
                }

        # 최근 매도 승률 하한은 신호 전략이 시장과 어긋나기 시작했는지 보는 장치다.
        # 사전 승인된 목표 비중표로 채우는 매수에는 적용하지 않는다(쌍별 상관 거부권과 같은
        # 이유). 바스켓의 매도는 손절·비중 조정이라 하락장에서는 대부분 손실이고, 그 승률로
        # '정해 둔 비중까지 채우는 매수'를 막으면 이익 매도가 나올 때까지 풀리지 않는다.
        # 2026-12-15 대형주 계좌: 이 기준은 매도가 10건 쌓여야 판단하는데, LG화학 비중 조정
        # 매도가 10번째가 되면서 승률 20%(10건 중 2건)로 켜져 삼성전자 매수가 거부됐다.
        # 손실 관리는 바스켓의 손절·낙폭 한도와 투자 비중 상한이 맡는다.
        if weight_policy_managed:
            logger.debug(
                "종목 {} 최근 승률 기준 미적용 — 사전 승인된 목표 비중표로 집행", symbol,
            )
        else:
            from database.repositories import get_recent_sell_trades

            try:
                recent_sells = get_recent_sell_trades(
                    limit=(
                        self.risk_manager.risk_params.get(
                            "performance_degradation", {}
                        ).get("recent_trades", 20)
                    ),
                    mode=self.mode,
                    account_key=self.account_key if self.account_key else None,
                )
                perf_check = self.risk_manager.check_recent_performance(recent_sells)
            except Exception as exc:
                return {
                    "success": False,
                    "reason": f"최근 전략 성과 확인 실패: {exc}",
                    "performance_check_failed": True,
                }
            if not perf_check.get("allowed", True):
                return {
                    "success": False,
                    "reason": perf_check.get("reason", "성과 열화로 매수 중단"),
                    "performance_degradation_blocked": True,
                }

        regime_sl_mult = 1.0
        regime_tp_mult = 1.0
        try:
            from core.market_regime import get_regime_adjusted_params

            regime_adj = get_regime_adjusted_params(self.config)
            if not regime_adj.get("allow_buys", True):
                return {
                    "success": False,
                    "reason": (
                        "시장이 하락 추세이거나 추세를 확인하지 못해 "
                        "수량을 정해 둔 매수를 막았습니다"
                    ),
                    "market_regime_blocked": True,
                    "market_regime": regime_adj.get("regime", "unknown"),
                }
            position_scale = float(regime_adj.get("position_scale", 1.0))
            if not math.isfinite(position_scale) or position_scale <= 0:
                return {
                    "success": False,
                    "reason": "시장 추세에 따른 비중 배수가 잘못됐습니다",
                    "market_regime_blocked": True,
                }
            if position_scale < 1.0:
                return {
                    "success": False,
                    "reason": (
                        f"시장 추세가 나빠 매수 금액을 평소의 {position_scale:.0%}로 줄여야 해서, "
                        "수량을 정해 둔 주문은 거부했습니다"
                    ),
                    "market_regime_blocked": True,
                }
            regime_sl_mult = float(regime_adj.get("stop_loss_multiplier", 1.0))
            regime_tp_mult = float(regime_adj.get("take_profit_multiplier", 1.0))
        except Exception as exc:
            if bool(self.config.trading.get("market_regime_filter", False)):
                return {
                    "success": False,
                    "reason": f"시장 추세를 확인하다 오류가 나서 수량을 정해 둔 매수를 막았습니다: {exc}",
                    "market_regime_blocked": True,
                }

        # 목표비중 어댑터도 1회 손실 예산을 확대할 권한은 없다. 정확한 목표 수량이
        # 상한을 넘으면 임의 축소(목표 왜곡) 대신 명시적으로 거부한다.
        stop_loss = self.risk_manager.calculate_stop_loss(
            fill_price,
            atr,
            regime_multiplier=regime_sl_mult,
        )
        max_risk_rate = float(
            (self.config.risk_params.get("position_sizing") or {}).get(
                "max_risk_per_trade", 0.01
            )
        )
        projected_loss = (fill_price - stop_loss) * quantity + float(
            costs.get("commission", 0) or 0
        )
        risk_budget = capital * max_risk_rate
        if (
            not math.isfinite(max_risk_rate)
            or not math.isfinite(projected_loss)
            or not math.isfinite(risk_budget)
            or max_risk_rate <= 0
            or max_risk_rate > 0.05
            or projected_loss <= 0
            or projected_loss > risk_budget
        ):
            return {
                "success": False,
                "reason": (
                    "고정수량 주문의 예상 손실이 1회 손실 예산을 초과하거나 "
                    "리스크 입력이 유효하지 않습니다"
                ),
                "per_trade_risk_blocked": True,
                "projected_loss": projected_loss,
                "risk_budget": risk_budget,
            }

        stop_loss = self.risk_manager.calculate_stop_loss(
            fill_price,
            atr,
            regime_multiplier=regime_sl_mult,
        )
        tp_info = self.risk_manager.calculate_take_profit(
            price,
            regime_multiplier=regime_tp_mult,
        )
        trailing_stop = self.risk_manager.calculate_trailing_stop(price, atr)

        order = self.order_book.create_order(
            symbol=symbol,
            action="BUY",
            requested_qty=quantity,
            requested_price=expected_price,
            strategy=strategy,
            account_key=self.account_key,
            mode=self.mode,
        )
        observe_order_created(order)
        existing_open = [
            o for o in self.order_book.get_open_orders(symbol)
            if o.order_id != order.order_id
        ]
        if existing_open:
            order.transition(OrderStatus.REJECTED, reason="중복 주문: 미완료 주문 존재")
            self._persist_order_record(order)
            result = {"success": False, "reason": f"{symbol} 미완료 주문 존재"}
            if self.mode == "live":
                result.update({"requires_reconcile": True, "persistent_order_block": True})
            return result

        # 주문 집행: 사이징만 건너뛰고, 집행 안전장치는 일반 매수와 동일하게 적용한다.
        actual_slippage_pct = None
        if self.mode == "live":
            ttl_seconds = self._safe_order_guard_ttl(
                "pending_order_ttl_seconds",
                default=600,
                minimum=60,
            )
            persistent_block = self._persistent_live_order_block(symbol, order)
            if persistent_block:
                return persistent_block
            live_unfilled_block = self._live_unfilled_order_block(symbol, order)
            if live_unfilled_block:
                self._persist_order_record(order)
                return live_unfilled_block

            guard_block = self._claim_live_order_guard(symbol, order, ttl_seconds)
            if guard_block:
                return guard_block
            order.transition(OrderStatus.SUBMITTED)
            self._persist_order_record(order)

            order_result = self._execute_authorized_kis_order(
                self.kis_api.buy_order, symbol, quantity, int(price),
                symbol=symbol, action="BUY", price=price, quantity=quantity,
                strategy=strategy, signal_score=signal_score, reason=reason,
            )
            if order_result is ORDER_RESPONSE_UNKNOWN:
                return self._unknown_response_result(order, "BUY")
            if order_result is None:
                order.transition(OrderStatus.REJECTED, reason="KIS API 3회 재시도 실패")
                OrderGuard.clear(symbol)
                self._persist_order_record(order)
                return {"success": False, "reason": "KIS API 주문 실패 (3회 재시도 후, dead-letter 저장됨)"}

            order.transition(OrderStatus.ACKED, broker_order_id=str(order_result.get("odno", "")))
            self._persist_order_record(order)
            execution = self._resolve_live_execution(
                symbol, expected_price, order_result if isinstance(order_result, dict) else None,
                requested_qty=quantity,
            )
            if not execution["confirmed"]:
                self._mark_partial_live_execution(order, execution)
                return self._pending_live_execution_result(
                    order=order, action="BUY", execution=execution,
                )
            fill_price = float(execution["fill_price"])
            actual_slippage_pct = execution["actual_slippage_pct"]
            self._report_execution_slippage(symbol, "BUY", expected_price, fill_price, actual_slippage_pct)
            order.transition(OrderStatus.FILLED, fill_qty=quantity, fill_price=fill_price)
            self._persist_order_record(order)
            # 체결가 기준 비용 재계산
            costs = self.risk_manager.calculate_transaction_costs(
                fill_price, quantity, "BUY", avg_daily_volume=avg_daily_volume, symbol=symbol,
            )
        else:
            order.transition(OrderStatus.SUBMITTED)
            order.transition(OrderStatus.ACKED)
            order.transition(OrderStatus.FILLED, fill_qty=quantity, fill_price=fill_price)
        assert order.status == OrderStatus.FILLED, f"DB 반영 시점에 FILLED가 아님: {order.status}"

        _trade = None
        try:
            # 호출부가 트랙 정책으로 레벨을 명시했으면 그것을 쓴다. 전역 risk_params는
            # 단타 기준(진입가 -3% 손절 / +8% 익절 / 고점 -5% 트레일링)이라, 저회전
            # buy&hold 바스켓에 그대로 적히면 '있지도 않은 안전망'이 장부에 남는다.
            # 명시 지정 시 None인 항목은 '해당 트랙에 그 장치 없음'을 뜻한다.
            if risk_levels is not None:
                stop_loss = risk_levels.get("stop_loss_price")
                take_profit_price = risk_levels.get("take_profit_price")
                trailing_stop = risk_levels.get("trailing_stop_price")
            else:
                stop_loss = self.risk_manager.calculate_stop_loss(fill_price, atr)
                take_profit_price = self.risk_manager.calculate_take_profit(
                    fill_price,
                )["target_final"]
                trailing_stop = self.risk_manager.calculate_trailing_stop(fill_price, atr)

            _order_at = datetime.now()
            _trade = save_trade(
                symbol=symbol,
                action="BUY",
                price=fill_price,
                quantity=quantity,
                commission=costs["commission"],
                tax=0,
                slippage=costs["slippage"],
                strategy=strategy,
                signal_score=signal_score,
                reason=reason,
                mode=self.mode,
                account_key=self.account_key,
                signal_at=_order_at,
                order_at=_order_at,
                expected_price=expected_price,
                actual_slippage_pct=actual_slippage_pct if self.mode == "live" else None,
                execution_session_id=execution_session_id,
                order_id=order.order_id,
            )
            _log_op_event(
                "SIGNAL",
                f"BUY {symbol} {quantity}주 @ {price:,.0f}원",
                symbol=symbol,
                strategy=strategy,
                mode=self.mode,
            )
            save_position(
                symbol=symbol,
                avg_price=fill_price,
                quantity=quantity,
                stop_loss_price=stop_loss,
                take_profit_price=take_profit_price,
                trailing_stop_price=trailing_stop,
                strategy=strategy,
                account_key=self.account_key,
                mode=self.mode,
            )
        except Exception as exc:
            # 원장 보상 롤백: 매매만 남으면 현금만 차감된 반쪽 원장 — 유령 낙폭과
            # 가드 오발동의 뿌리(2026-07-07 실측). 되돌리고 실패를 위로 알린다.
            if _trade is not None:
                try:
                    delete_trade_by_id(_trade.id)
                except Exception:
                    logger.exception("체결 후 고정수량 BUY 매매기록 보상 삭제 실패: {}", symbol)
            self._halt_after_post_fill_ledger_failure(
                order=order,
                action="BUY",
                error=exc,
            )
            raise

        if self.mode == "live":
            OrderGuard.clear(symbol)
        log_trade("BUY", symbol, fill_price, quantity, reason)

        result = {
            "success": True,
            "symbol": symbol,
            "action": "BUY",
            "price": fill_price,
            "quantity": quantity,
            "total_amount": fill_price * quantity,
            "stop_loss": stop_loss,
            "take_profit": take_profit_price,
            "trailing_stop": trailing_stop,
            "costs": costs,
            "mode": self.mode,
            "fixed_quantity": True,
            "paper_fixed_quantity": self.mode == "paper",
            "execution_session_id": execution_session_id,
            "order_id": order.order_id,
        }
        logger.info(
            "✅ 고정수량 {} 매수 완료: {} {}주 @ {:,.0f}원",
            self.mode, symbol, quantity, fill_price,
        )
        return result

    @observe_execution("SELL")
    def execute_sell(
        self,
        symbol: str,
        price: float,
        quantity: int = None,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        execution_session_id: str = "",
        emergency: bool = False,
    ) -> dict:
        """
        매도 주문 실행

        Args:
            symbol: 종목 코드
            price: 현재가 (매도 예정 가격)
            quantity: 매도 수량 (None이면 전량 매도)
            signal_score: 매매 신호 점수
            reason: 매매 사유
            strategy: 전략명
            avg_daily_volume: 일평균 거래량 (제공 시 거래량 기반 동적 슬리피지 적용)
            emergency: 손실 방어 청산(손절·트레일링)임을 호출부가 명시한다. 사유 문자열
                판정은 정확히 'STOP_LOSS' 같은 값만 알아봐서, 바스켓의 'RISK_EXIT
                STOP_LOSS: ...' 사유는 최소 보유 기간에 막히고 live에서는 지정가로 나갔다.

        Returns:
            주문 결과 딕셔너리
        """
        with PositionLock():
            return self._execute_sell_impl(
                symbol, price, quantity, signal_score, reason, strategy,
                avg_daily_volume, execution_session_id, emergency=emergency,
            )

    def _execute_sell_impl(
        self,
        symbol: str,
        price: float,
        quantity: int = None,
        signal_score: float = 0,
        reason: str = "",
        strategy: str = "",
        avg_daily_volume: float = None,
        execution_session_id: str = "",
        emergency: bool = False,
    ) -> dict:
        """매도 주문 실제 로직 (Lock 내부에서 호출)."""
        position = get_position(symbol, account_key=self.account_key, mode=self.mode)
        if not position:
            logger.warning("종목 {} 보유 포지션 없음 — 매도 스킵", symbol)
            return {"success": False, "reason": "보유 포지션 없음"}

        # 손실 방어 청산은 지정가가 현재가를 뒤쫓지 못해 미체결되는 위험보다
        # 체결 확률을 우선한다. 현재가가 끊겨도 실전 시장가 주문은 평균단가를
        # 손익 추정 기준으로 삼아 계속 진행한다.
        is_emergency = bool(emergency) or self._is_emergency_sell_reason(reason)
        order_price = self._positive_order_price(price)
        if order_price is None:
            fallback_price = self._positive_order_price(
                getattr(position, "avg_price", None)
            )
            if self.mode == "live" and is_emergency and fallback_price is not None:
                order_price = fallback_price
                logger.critical(
                    "긴급 실전 청산 현재가 없음 — 평균단가를 참조가로 시장가 제출: {}",
                    symbol,
                )
            else:
                reason_text = f"매도 가격 확인 실패: {symbol} 현재가 없음"
                logger.warning("종목 {} 매도 스킵: {}", symbol, reason_text)
                return {"success": False, "reason": reason_text, "price_invalid": True}
        price = order_price

        raw_sell_qty = position.quantity if quantity is None else quantity
        try:
            sell_qty_value = float(raw_sell_qty)
            sell_qty = int(sell_qty_value)
        except (TypeError, ValueError, OverflowError):
            sell_qty = 0
            sell_qty_value = 0
        if not math.isfinite(sell_qty_value) or sell_qty_value != sell_qty:
            return {"success": False, "reason": "매도 수량은 유한한 정수여야 합니다"}
        if sell_qty <= 0:
            logger.warning("종목 {} 매도 수량 오류: {}", symbol, sell_qty)
            return {"success": False, "reason": "매도 수량은 1주 이상이어야 합니다"}
        if sell_qty > position.quantity:
            logger.warning(
                "종목 {} 매도 수량 초과: 요청 {}주 > 보유 {}주",
                symbol,
                sell_qty,
                position.quantity,
            )
            return {
                "success": False,
                "reason": "보유 수량 초과 매도 요청",
                "requested_quantity": sell_qty,
                "available_quantity": position.quantity,
            }

        # 최소 보유 기간 검사 (손실 방어용 긴급 청산은 예외)
        if not is_emergency:
            min_hold = self._get_min_holding_days()
            if min_hold > 0 and getattr(position, "bought_at", None):
                bought_date = position.bought_at.date() if hasattr(position.bought_at, "date") else position.bought_at
                holding_days = (datetime.now().date() - bought_date).days
                if holding_days < min_hold:
                    msg = f"최소 보유 기간 미달 ({holding_days}/{min_hold}일)"
                    logger.info("종목 {} 매도 스킵: {}", symbol, msg)
                    return {"success": False, "reason": msg}

        expected_price = float(price)
        fill_price = expected_price
        actual_slippage_pct = None
        costs = None

        # 주문 전 안전 체크 (매도: 쿨다운 중에도 허용)
        pre_check = self._pre_order_check(symbol=symbol, action="SELL", strategy=strategy)
        if not pre_check["allowed"]:
            return {"success": False, "reason": pre_check["reason"]}

        # ── 상태기계 기반 매도 처리 ──
        order = self.order_book.create_order(
            symbol=symbol, action="SELL", requested_qty=sell_qty,
            requested_price=expected_price, strategy=strategy,
            account_key=self.account_key, mode=self.mode,
        )
        observe_order_created(order)

        if self.mode == "live":
            ttl_seconds = self._safe_order_guard_ttl(
                "pending_order_ttl_seconds",
                default=600,
                minimum=60,
            )
            if is_emergency:
                cancel_block = self._cancel_conflicting_live_buys_before_emergency_sell(
                    symbol=symbol,
                    order=order,
                    strategy=strategy,
                )
                if cancel_block:
                    return cancel_block
            persistent_block = self._persistent_live_order_block(symbol, order)
            if persistent_block:
                return persistent_block
            live_unfilled_block = self._live_unfilled_order_block(symbol, order)
            if live_unfilled_block:
                self._persist_order_record(order)
                return live_unfilled_block

            guard_block = self._claim_live_order_guard(symbol, order, ttl_seconds)
            if guard_block:
                return guard_block
            order.transition(OrderStatus.SUBMITTED)
            self._persist_order_record(order)

            broker_order_price = 0 if is_emergency else int(price)
            broker_order_type = "01" if is_emergency else "00"
            order_result = self._execute_authorized_kis_order(
                self.kis_api.sell_order,
                symbol,
                sell_qty,
                broker_order_price,
                broker_order_type,
                symbol=symbol, action="SELL", price=price, quantity=sell_qty,
                strategy=strategy, signal_score=signal_score, reason=reason,
            )
            if order_result is ORDER_RESPONSE_UNKNOWN:
                return self._unknown_response_result(order, "SELL")
            if order_result is None:
                order.transition(OrderStatus.REJECTED, reason="KIS API 3회 재시도 실패")
                OrderGuard.clear(symbol)
                self._persist_order_record(order)
                return {"success": False, "reason": "KIS API 주문 실패 (3회 재시도 후, dead-letter 저장됨)"}

            order.transition(OrderStatus.ACKED, broker_order_id=str(order_result.get("odno", "")))
            self._persist_order_record(order)
            execution = self._resolve_live_execution(
                symbol, expected_price, order_result if isinstance(order_result, dict) else None,
                requested_qty=sell_qty,
            )
            if not execution["confirmed"]:
                self._mark_partial_live_execution(order, execution)
                return self._pending_live_execution_result(
                    order=order,
                    action="SELL",
                    execution=execution,
                )
            fill_price = float(execution["fill_price"])
            actual_slippage_pct = execution["actual_slippage_pct"]
            self._report_execution_slippage(symbol, "SELL", expected_price, fill_price, actual_slippage_pct)
            order.transition(OrderStatus.FILLED, fill_qty=sell_qty, fill_price=fill_price)
            self._persist_order_record(order)
        else:
            # Paper mode: simulated broker event
            costs = self.risk_manager.calculate_transaction_costs(
                expected_price,
                sell_qty,
                "SELL",
                avg_daily_volume=avg_daily_volume,
                avg_price=float(position.avg_price),
                symbol=symbol,
            )
            fill_price = float(costs["execution_price"])
            order.transition(OrderStatus.SUBMITTED)
            order.transition(OrderStatus.ACKED)
            order.transition(OrderStatus.FILLED, fill_qty=sell_qty, fill_price=fill_price)

        # FILLED 상태에서만 DB 반영 (invariant)
        assert order.status == OrderStatus.FILLED, f"SELL DB 반영 시점에 FILLED가 아님: {order.status}"

        _trade = None
        remaining_pos = None
        try:
            if self.mode == "live":
                costs = self.risk_manager.calculate_transaction_costs(
                    fill_price,
                    sell_qty,
                    "SELL",
                    avg_daily_volume=avg_daily_volume,
                    avg_price=float(position.avg_price),
                    symbol=symbol,
                )
            total_tax = costs["tax"] + costs.get("capital_gains_tax", 0)
            pnl = (fill_price - position.avg_price) * sell_qty - costs["commission"] - total_tax
            pnl_rate = ((fill_price / position.avg_price) - 1) * 100

            _trade = save_trade(
                symbol=symbol, action="SELL", price=fill_price, quantity=sell_qty,
                commission=costs["commission"], tax=total_tax, slippage=costs["slippage"],
                strategy=strategy, signal_score=signal_score,
                reason=f"{reason} | PnL: {pnl:,.0f}원 ({pnl_rate:.2f}%)",
                mode=self.mode, account_key=self.account_key,
                expected_price=expected_price,
                actual_slippage_pct=actual_slippage_pct if self.mode == "live" else None,
                execution_session_id=execution_session_id,
                order_id=order.order_id,
            )

            if sell_qty >= position.quantity:
                delete_position(symbol, account_key=self.account_key, mode=self.mode)
            else:
                remaining_pos = reduce_position(
                    symbol, sell_qty, account_key=self.account_key, mode=self.mode
                )
        except Exception as exc:
            # 원장 보상 롤백(매수와 대칭): 매도 기록만 남고 포지션이 그대로면
            # 현금이 이중 계상된 반쪽 원장이 된다. 되돌리고 실패를 위로 알린다.
            if _trade is not None:
                try:
                    delete_trade_by_id(_trade.id)
                except Exception:
                    logger.exception("체결 후 SELL 매매기록 보상 삭제 실패: {}", symbol)
            self._halt_after_post_fill_ledger_failure(
                order=order,
                action="SELL",
                error=exc,
            )
            raise

        if self.mode == "live":
            OrderGuard.clear(symbol)
        # 부분 익절 플래그 갱신은 보상 범위 밖 — 이 시점엔 매도·포지션 반영이 모두
        # 끝나 원장이 정합이고, 플래그 실패에 매매를 되돌리면 오히려 원장이 깨진다.
        if remaining_pos and reason == "TAKE_PROFIT_PARTIAL":
            from database.repositories import update_position_targets
            tp_config = self.risk_manager.risk_params.get("take_profit", {})
            final_target = position.avg_price * (1 + tp_config.get("fixed_rate", 0.08))
            # 부분 익절 완료 표시를 영속화해 다음 모니터링 사이클에서 재발동되지 않게 한다.
            update_position_targets(
                symbol, take_profit_price=round(final_target, 0),
                account_key=self.account_key, partial_tp_done=True, mode=self.mode,
            )

        # 매매 로그
        log_trade("SELL", symbol, fill_price, sell_qty, f"{reason} (수익: {pnl_rate:.2f}%)")

        result = {
            "success": True,
            "symbol": symbol,
            "action": "SELL",
            "price": fill_price,
            "quantity": sell_qty,
            "total_amount": fill_price * sell_qty,
            "pnl": round(pnl, 0),
            "pnl_rate": round(pnl_rate, 2),
            "costs": costs,
            "mode": self.mode,
            "execution_session_id": execution_session_id,
            "order_id": order.order_id,
        }

        emoji = "📈" if pnl >= 0 else "📉"
        logger.info(
            "{} 매도 완료: {} {}주 @ {:,.0f}원 | 수익: {:,.0f}원 ({:.2f}%)",
            emoji, symbol, sell_qty, fill_price, pnl, pnl_rate,
        )

        return result

    def check_stop_loss_take_profit(self, symbol: str, current_price: float) -> dict:
        """
        보유 종목의 손절/익절/트레일링 스탑 체크.
        PositionLock 내부에서 실행하여 execute_sell과의 이중 매도 경합을 방지합니다.

        체크 순서: 익절(TP) → 부분 익절(TP1) → 트레일링 스탑(TS) → 손절(SL)
        이익 실현을 우선하여 수익 보호를 극대화한다.

        Args:
            symbol: 종목 코드
            current_price: 현재가

        Returns:
            {"action": "STOP_LOSS" / "TAKE_PROFIT" / "TAKE_PROFIT_PARTIAL" / "TRAILING_STOP" / None,
             "price": 현재가, "partial_ratio": 부분 매도 비율 (부분 익절 시)}
        """
        with PositionLock():
            return self._check_stop_loss_take_profit_impl(symbol, current_price)

    def _check_stop_loss_take_profit_impl(self, symbol: str, current_price: float) -> dict:
        """SL/TP 실제 로직 (Lock 내부에서 호출)."""
        position = get_position(symbol, account_key=self.account_key, mode=self.mode)
        if not position:
            return {"action": None}

        checked_price = self._positive_order_price(current_price)
        if checked_price is None:
            reason_text = f"현재가 확인 실패: {symbol} 손절/익절 판단 보류"
            logger.warning(reason_text)
            return {"action": None, "price_invalid": True, "reason": reason_text}
        current_price = checked_price

        # 트레일링 스탑 업데이트 (고점 경신 시)
        trailing_rate = self.risk_manager.risk_params.get(
            "trailing_stop", {}
        ).get("fixed_rate", 0.03)

        from database.repositories import update_trailing_stop
        update_trailing_stop(
            symbol,
            current_price,
            trailing_rate,
            account_key=self.account_key,
            mode=self.mode,
        )

        # 1. 익절 체크 (최종 목표가 도달 → 전량 매도)
        if position.take_profit_price and current_price >= position.take_profit_price:
            logger.info(
                "🎯 익절 도달: {} 현재가={:,.0f} ≥ 익절가={:,.0f}",
                symbol, current_price, position.take_profit_price,
            )
            return {"action": "TAKE_PROFIT", "price": current_price}

        # 2. 부분 익절 체크 (1차 목표 도달 → partial_ratio만큼 매도)
        tp_config = self.risk_manager.risk_params.get("take_profit", {})
        if tp_config.get("partial_exit", False):
            partial_target_rate = tp_config.get("partial_target", 0.04)
            partial_ratio = tp_config.get("partial_ratio", 0.5)
            partial_target_price = position.avg_price * (1 + partial_target_rate)
            if (
                current_price >= partial_target_price
                and position.quantity >= 2  # 1주면 부분 매도 불가
                and not getattr(position, "partial_tp_done", False)
            ):
                partial_qty = max(1, int(position.quantity * partial_ratio))
                if partial_qty < position.quantity:
                    logger.info(
                        "🎯 부분 익절 도달: {} 현재가={:,.0f} ≥ 1차목표={:,.0f} ({}주 중 {}주 매도)",
                        symbol, current_price, partial_target_price, position.quantity, partial_qty,
                    )
                    return {
                        "action": "TAKE_PROFIT_PARTIAL",
                        "price": current_price,
                        "partial_qty": partial_qty,
                    }

        # 3. 트레일링 스탑 체크 (이익 보호)
        # position 재조회 (trailing_stop_price가 업데이트되었을 수 있음)
        position = get_position(symbol, account_key=self.account_key, mode=self.mode)
        if position and position.trailing_stop_price and current_price <= position.trailing_stop_price:
            logger.warning(
                "📉 트레일링 스탑 발동: {} 현재가={:,.0f} ≤ 스탑가={:,.0f}",
                symbol, current_price, position.trailing_stop_price,
            )
            return {"action": "TRAILING_STOP", "price": current_price}

        # 4. 손절 체크 (최후의 손실 제한)
        if position and position.stop_loss_price and current_price <= position.stop_loss_price:
            logger.warning(
                "🚨 손절 발동: {} 현재가={:,.0f} ≤ 손절가={:,.0f}",
                symbol, current_price, position.stop_loss_price,
            )
            return {"action": "STOP_LOSS", "price": current_price}

        return {"action": None}

    def _get_min_holding_days(self) -> int:
        """risk_params.yaml의 최소 보유 기간(일) 반환. 미설정 시 0."""
        return int(
            (self.config.risk_params.get("position_limits") or {})
            .get("min_holding_days", 0)
        )

    def _should_block_new_buy_volatility_window(self) -> bool:
        """
        장 시작 직후·종료 직전 구간 신규 매수 차단 (settings.trading).
        거래일이 아니면 적용하지 않음. 매도(손절·익절·트레일링 등)는 이 경로를 쓰지 않음.
        """
        tcfg = self.config.trading or {}
        block_open = bool(tcfg.get("block_open_30min", True))
        block_close = bool(tcfg.get("block_close_30min", True))
        if not block_open and not block_close:
            return False
        if not self.trading_hours.is_trading_day():
            return False

        now = datetime.now()
        ct = now.time()
        mo = self.trading_hours.market_open
        mc = self.trading_hours.market_close

        if block_open:
            open_end = (datetime.combine(now.date(), mo) + timedelta(minutes=30)).time()
            if mo <= ct < open_end:
                return True

        if block_close:
            close_start = (datetime.combine(now.date(), mc) - timedelta(minutes=30)).time()
            if close_start <= ct <= mc:
                return True

        return False

    # =============================================================
    # 실전 체결가·슬리피지
    # =============================================================

    def _live_unfilled_order_block(self, symbol: str, order) -> dict | None:
        if not self.kis_api:
            order.transition(OrderStatus.REJECTED, reason="KIS API 미설정")
            return {
                "success": False,
                "reason": "KIS API가 준비되지 않아 실전 주문 전 미체결 확인을 할 수 없습니다.",
                "symbol": symbol,
                "mode": self.mode,
                "live_unfilled_check": {
                    "checked": False,
                    "reason": "kis_api_missing",
                    "orders": [],
                },
            }
        try:
            status_getter = getattr(self.kis_api, "get_unfilled_order_status", None)
            if callable(status_getter):
                status = status_getter(symbol)
                if not status.get("checked"):
                    order.transition(OrderStatus.REJECTED, reason="KIS 미체결 조회 실패")
                    return {
                        "success": False,
                        "reason": "실전 주문 전 KIS 미체결 조회가 실패해 중복 주문 방지를 위해 주문을 보류했습니다.",
                        "symbol": symbol,
                        "mode": self.mode,
                        "live_unfilled_check": status,
                    }
                if status.get("has_unfilled"):
                    order.transition(OrderStatus.REJECTED, reason="KIS 미체결 존재")
                    return {
                        "success": False,
                        "reason": "해당 종목 미체결 주문이 있어 중복 주문을 보류했습니다.",
                        "symbol": symbol,
                        "mode": self.mode,
                        "live_unfilled_check": status,
                    }
                return None
            if self.kis_api.has_unfilled_orders(symbol):
                order.transition(OrderStatus.REJECTED, reason="KIS 미체결 존재")
                return {
                    "success": False,
                    "reason": "해당 종목 미체결 주문이 있어 중복 주문을 보류했습니다.",
                    "symbol": symbol,
                    "mode": self.mode,
                    "live_unfilled_check": {
                        "checked": True,
                        "has_unfilled": True,
                        "reason": "legacy_bool_check",
                        "orders": [],
                    },
                }
        except Exception as exc:
            logger.warning("실전 주문 전 미체결 조회 예외 — 주문 보류: {} — {}", symbol, exc)
            order.transition(OrderStatus.REJECTED, reason="KIS 미체결 조회 예외")
            return {
                "success": False,
                "reason": "실전 주문 전 KIS 미체결 조회 중 예외가 발생해 주문을 보류했습니다.",
                "symbol": symbol,
                "mode": self.mode,
                "live_unfilled_check": {
                    "checked": False,
                    "reason": "kis_unfilled_query_exception",
                    "error": str(exc),
                    "orders": [],
                },
            }
        return None

    def _resolve_live_execution(
        self,
        symbol: str,
        expected_price: float,
        order_output: dict | None,
        requested_qty: int | None = None,
    ) -> dict:
        """
        체결가 조회 후 confirmed/fill_price/actual_slippage_pct를 반환한다.
        조회 실패 시 live 장부 반영을 보류하기 위해 confirmed=False로 둔다.
        """
        if not order_output:
            return {
                "confirmed": False,
                "fill_price": None,
                "actual_slippage_pct": None,
                "reason": "live_order_output_missing",
            }
        try:
            detail_getter = getattr(self.kis_api, "get_order_execution_after_order", None)
            if callable(detail_getter):
                execution = detail_getter(symbol, order_output)
                expected_order_no = self._normalize_broker_order_id(
                    self._broker_order_id_from_order_output(order_output)
                )
                execution_order_no = self._normalize_broker_order_id(
                    (execution or {}).get("order_no")
                )
                if expected_order_no and execution_order_no and execution_order_no != expected_order_no:
                    logger.warning(
                        "실전 체결 조회 주문번호 불일치 — DB 반영 보류: {} expected={} actual={}",
                        symbol,
                        expected_order_no,
                        execution_order_no,
                    )
                    return {
                        "confirmed": False,
                        "fill_price": None,
                        "actual_slippage_pct": None,
                        "reason": "live_execution_order_mismatch",
                        "expected_order_no": expected_order_no,
                        "execution_order_no": execution_order_no,
                    }
                fill = (execution or {}).get("fill_price")
                filled_qty = (execution or {}).get("filled_qty")
                remaining_qty = (execution or {}).get("remaining_qty")
                qty_contract_checked = True
            else:
                fill = self.kis_api.get_filled_avg_price_after_order(symbol, order_output)
                filled_qty = None
                remaining_qty = None
                qty_contract_checked = False
        except Exception as exc:
            logger.warning("실전 체결가 조회 예외 — DB 반영 보류: {} — {}", symbol, exc)
            return {
                "confirmed": False,
                "fill_price": None,
                "actual_slippage_pct": None,
                "reason": "live_fill_lookup_failed",
                "error": str(exc),
            }
        try:
            fill = float(fill) if fill is not None else None
        except (TypeError, ValueError):
            fill = None
        if fill is None or fill <= 0:
            logger.warning(
                "실전 체결가 조회 실패 — DB 반영 보류: {}", symbol,
            )
            return {
                "confirmed": False,
                "fill_price": None,
                "actual_slippage_pct": None,
                "reason": "live_fill_unconfirmed",
            }
        try:
            filled_qty = int(float(filled_qty)) if filled_qty is not None else None
        except (TypeError, ValueError):
            filled_qty = None
        try:
            remaining_qty = int(float(remaining_qty)) if remaining_qty is not None else None
        except (TypeError, ValueError):
            remaining_qty = None
        if expected_price <= 0:
            actual_slippage_pct = None
        else:
            actual_slippage_pct = (fill - expected_price) / expected_price * 100.0
        if requested_qty and qty_contract_checked and filled_qty is None:
            logger.warning(
                "실전 체결 수량 확인 실패 — DB 반영 보류: {} requested_qty={}",
                symbol,
                requested_qty,
            )
            return {
                "confirmed": False,
                "fill_price": fill,
                "actual_slippage_pct": actual_slippage_pct,
                "reason": "live_filled_qty_unconfirmed",
                "filled_qty": None,
                "requested_qty": requested_qty,
                "remaining_qty": remaining_qty,
            }
        if requested_qty and filled_qty is not None and filled_qty <= 0:
            logger.warning(
                "실전 체결 수량 0 확인 — DB 반영 보류: {} requested_qty={}",
                symbol,
                requested_qty,
            )
            return {
                "confirmed": False,
                "fill_price": fill,
                "actual_slippage_pct": actual_slippage_pct,
                "reason": "live_fill_unconfirmed",
                "filled_qty": filled_qty,
                "requested_qty": requested_qty,
                "remaining_qty": remaining_qty,
            }
        if requested_qty and filled_qty is not None and filled_qty < requested_qty:
            logger.warning(
                "실전 부분체결 확인 — 장부 반영 보류: {} filled_qty={} requested_qty={}",
                symbol,
                filled_qty,
                requested_qty,
            )
            return {
                "confirmed": False,
                "fill_price": fill,
                "actual_slippage_pct": actual_slippage_pct,
                "reason": "live_partial_fill_unreconciled",
                "filled_qty": filled_qty,
                "requested_qty": requested_qty,
                "remaining_qty": remaining_qty,
            }
        return {
            "confirmed": True,
            "fill_price": fill,
            "actual_slippage_pct": actual_slippage_pct,
            "reason": "",
            "filled_qty": filled_qty,
            "requested_qty": requested_qty,
            "remaining_qty": remaining_qty,
        }

    def _mark_partial_live_execution(self, order, execution: dict) -> None:
        try:
            filled_qty = int(execution.get("filled_qty") or 0)
            fill_price = float(execution.get("fill_price") or 0)
        except (TypeError, ValueError):
            return
        if 0 < filled_qty < order.requested_qty and fill_price > 0:
            order.transition(
                OrderStatus.PARTIAL_FILLED,
                fill_qty=filled_qty,
                fill_price=fill_price,
            )

    def _unknown_response_result(self, order, action: str) -> dict:
        """비멱등 주문의 응답이 유실돼 체결 여부가 불명한 경우의 결과.

        주문이 브로커에 접수됐을 수 있으므로:
        - 재전송하지 않는다(이중 체결 방지). 호출 전에 이미 재시도 래퍼에서 중단됨.
        - 주문을 SUBMITTED 상태로 유지한다(미완료 주문으로 남아 다음 시도의
          persistent open-order 차단이 같은 종목 중복 주문을 막는다).
        - OrderGuard를 clear하지 않는다(TTL 동안 추가 중복 차단).
        - 장부(거래·포지션)는 반영하지 않고, requires_reconcile로 표시해
          다음 KIS↔DB 동기화에서 실제 체결분을 대조하게 한다.
        """
        self._persist_order_record(order)
        self._halt_for_uncertain_live_execution(
            order=order,
            action=action,
            reason="broker_order_response_unknown",
        )
        logger.warning(
            "실전 주문 응답 유실 — 접수 여부 불명, 장부 반영 보류·reconcile 대기: {} {} order_id={} status={}",
            action, order.symbol, order.order_id, order.status.value,
        )
        return {
            "success": False,
            "reason": "실전 주문 응답이 유실돼 체결 여부를 확인할 수 없습니다. 재전송하지 않고 reconcile을 대기합니다.",
            "symbol": order.symbol,
            "action": action,
            "mode": self.mode,
            "order_pending": True,
            "requires_reconcile": True,
            "response_unknown": True,
            "order_id": order.order_id,
            "order_status": order.status.value,
        }

    def _pending_live_execution_result(
        self,
        *,
        order,
        action: str,
        execution: dict,
    ) -> dict:
        self._persist_order_record(order)
        self._halt_for_uncertain_live_execution(
            order=order,
            action=action,
            reason=str(execution.get("reason") or "live_fill_unconfirmed"),
            execution=execution,
        )
        logger.warning(
            "실전 주문 체결 미확인 — 장부 반영 보류: {} {} order_id={} broker_order_id={} reason={}",
            action,
            order.symbol,
            order.order_id,
            order.broker_order_id,
            execution.get("reason", "unknown"),
        )
        return {
            "success": False,
            "reason": "실전 주문은 접수됐지만 체결 확인 전이라 DB 반영을 보류했습니다.",
            "symbol": order.symbol,
            "action": action,
            "mode": self.mode,
            "order_pending": True,
            "requires_reconcile": True,
            "order_id": order.order_id,
            "broker_order_id": order.broker_order_id,
            "order_status": order.status.value,
            "execution_check": execution,
        }

    @staticmethod
    def _broker_order_id_from_order_output(order_output) -> str:
        if not order_output or not isinstance(order_output, dict):
            return ""
        for key in ("ODNO", "odno", "ORD_NO", "ord_no"):
            value = order_output.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    @staticmethod
    def _normalize_broker_order_id(value) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        return raw.lstrip("0") or raw

    def _broker_open_order_keys(self, open_orders: list[dict]) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for item in open_orders or []:
            symbol = str(item.get("symbol") or "").strip()
            order_no = self._normalize_broker_order_id(item.get("order_no"))
            if symbol and order_no:
                keys.add((symbol, order_no))
        return keys

    def _lookup_persistent_order_execution(self, record: dict) -> dict | None:
        detail_getter = getattr(self.kis_api, "get_order_execution_after_order", None)
        broker_order_id = record.get("broker_order_id")
        if not callable(detail_getter) or not broker_order_id:
            return None
        try:
            return detail_getter(
                record.get("symbol", ""),
                {"odno": broker_order_id},
                max_attempts=1,
                delay_seconds=0,
            )
        except TypeError:
            return detail_getter(record.get("symbol", ""), {"odno": broker_order_id})
        except Exception as exc:
            logger.warning(
                "[복구] DB 미완료 주문 체결 조회 실패: {} {} — {}",
                record.get("symbol"),
                broker_order_id,
                exc,
            )
            return None

    def _reconcile_persistent_open_order_records(self, open_orders: list[dict]) -> list[dict]:
        """KIS 미체결 목록에서 사라진 DB open order record를 대조 완료로 닫는다."""
        if self.mode != "live":
            return []
        try:
            records = get_open_order_records(account_key=self.account_key, mode=self.mode)
        except Exception as exc:
            logger.warning("[복구] DB 미완료 주문 조회 실패 — 대조 완료 처리 생략: {}", exc)
            return []

        broker_open_keys = self._broker_open_order_keys(open_orders)
        reconciled: list[dict] = []
        for record in records:
            broker_order_id = self._normalize_broker_order_id(record.get("broker_order_id"))
            if not broker_order_id:
                continue
            symbol = str(record.get("symbol") or "").strip()
            if (symbol, broker_order_id) in broker_open_keys:
                continue

            execution = self._lookup_persistent_order_execution(record)
            if not execution:
                logger.warning(
                    "[복구] DB 미완료 주문 체결 상태 불명확 — 열린 상태 유지: {} {}",
                    symbol,
                    record.get("broker_order_id"),
                )
                continue
            filled_qty = execution.get("filled_qty")
            filled_price = execution.get("fill_price")
            remaining_qty = execution.get("remaining_qty")

            try:
                resolved_filled_qty = int(float(filled_qty)) if filled_qty is not None else int(record.get("filled_qty") or 0)
            except (TypeError, ValueError):
                resolved_filled_qty = int(record.get("filled_qty") or 0)
            try:
                resolved_filled_price = (
                    float(filled_price)
                    if filled_price is not None
                    else float(record.get("filled_price") or 0)
                )
            except (TypeError, ValueError):
                resolved_filled_price = float(record.get("filled_price") or 0)
            try:
                resolved_remaining_qty = int(float(remaining_qty)) if remaining_qty is not None else 0
            except (TypeError, ValueError):
                resolved_remaining_qty = 0

            updated = reconcile_order_record(
                record["order_id"],
                status=OrderStatus.RECONCILED.value,
                filled_qty=resolved_filled_qty,
                filled_price=resolved_filled_price,
                remaining_qty=max(resolved_remaining_qty, 0),
                reason="broker_execution_confirmed_after_recovery_check",
                execution_price_observed=self._positive_order_price(filled_price) is not None,
            )
            if updated:
                OrderGuard.clear(symbol)
                reconciled.append({
                    **updated,
                    "execution_checked": bool(execution),
                })
                logger.info(
                    "[복구] DB 미완료 주문 대조 완료: {} {} status={} filled={}/{}",
                    symbol,
                    record.get("broker_order_id"),
                    updated["status"],
                    updated["filled_qty"],
                    record.get("requested_qty"),
                )
        return reconciled

    def _report_execution_slippage(
        self,
        symbol: str,
        action: str,
        expected_price: float,
        fill_price: float,
        actual_slippage_pct: float | None,
    ) -> None:
        if actual_slippage_pct is None:
            return
        a = abs(actual_slippage_pct)
        if a > self.SLIPPAGE_DISCORD_PCT:
            logger.warning(
                "슬리피지 {:.3f}% (1% 초과) — {} {} | 예상 {:,.0f}원 → 체결 {:,.0f}원",
                actual_slippage_pct, symbol, action, expected_price, fill_price,
            )
            try:
                from core.notifier import Notifier
                Notifier().send_message(
                    "[슬리피지 경고] "
                    f"{symbol} {action} | 실제 슬리피지 {actual_slippage_pct:+.3f}% "
                    f"(예상 {expected_price:,.0f}원 → 체결 {fill_price:,.0f}원)",
                )
            except Exception as e:
                logger.debug("슬리피지 디스코드 알림 실패: {}", e)
        elif a > self.SLIPPAGE_WARN_PCT:
            logger.warning(
                "슬리피지 {:.3f}% (백테스트 가정 0.05%의 3배 초과) — {} {} | "
                "예상 {:,.0f}원 → 체결 {:,.0f}원",
                actual_slippage_pct, symbol, action, expected_price, fill_price,
            )

    # =============================================================
    # 안전 체크 및 재시도
    # =============================================================

    def _pre_order_check(
        self,
        symbol: str = "",
        action: str = "BUY",
        strategy: str = "",
        candidate_notional: float | None = None,
        price: float | None = None,
        avg_daily_volume: float | None = None,
        mark_prices: dict | None = None,
        weight_policy_managed: bool = False,
        drawdown_delegable: bool = False,
    ) -> dict:
        """
        주문 전 안전 체크 (거래 시간 + 블랙스완)

        Args:
            action: "BUY" 또는 "SELL". 쿨다운 중에도 매도는 허용.

        Returns:
            {"allowed": True/False, "reason": 사유}
        """
        # BUY 진입 초기에 확인했더라도 실제 주문 생성 직전에
        # 다시 읽어, 그 사이 긴급 청산 HALT가 설정된 경쟁을 차단한다.
        halt_check = self._global_trading_halt_check(
            action,
            symbol=symbol,
            strategy=strategy,
        )
        if not halt_check["allowed"]:
            return halt_check

        monthly_cap = self._monthly_buy_cap_check(symbol, action)
        if not monthly_cap["allowed"]:
            return monthly_cap

        if mark_prices or drawdown_delegable:
            drawdown_check = self._drawdown_pre_order_check(
                action, mark_prices=mark_prices, delegated=drawdown_delegable,
            )
        else:
            drawdown_check = self._drawdown_pre_order_check(action)
        if not drawdown_check["allowed"]:
            return drawdown_check

        # 실시간 paper 바스켓은 executor를 직접 호출해도 거래 시간을 지킨다.
        strict_paper_session = self.mode == "paper" and str(
            getattr(self, "account_key", "") or ""
        ).startswith("basket_rebalance:")
        if strict_paper_session:
            time_check = self.trading_hours.can_place_order()
            if not time_check["allowed"]:
                logger.warning("⏰ 주문 차단: {}", time_check["reason"])
                return time_check

        # 페이퍼/스케줄 신규 진입은 runtime/preflight 확인에 실패하면 차단한다.
        if self.mode != "live":
            paper_check = self._paper_entry_pre_order_check(
                action=action,
                strategy=strategy,
                candidate_notional=candidate_notional,
            )
            if not paper_check["allowed"]:
                return paper_check
            liquidity_check = self._entry_liquidity_check(
                symbol=symbol,
                price=price if price is not None else 0,
                avg_daily_volume=avg_daily_volume,
                action=action,
            )
            if not liquidity_check["allowed"]:
                return liquidity_check
            return paper_check

        # 거래 시간 체크
        time_check = self.trading_hours.can_place_order()
        if not time_check["allowed"]:
            logger.warning("⏰ 주문 차단: {}", time_check["reason"])
            return time_check

        # 블랙스완 쿨다운 체크 (매도는 쿨다운 중에도 허용)
        bs_check = self.blackswan.can_trade(action=action)
        if not bs_check["allowed"]:
            logger.warning("🚨 주문 차단: {}", bs_check["reason"])
            return bs_check

        liquidity_check = self._entry_liquidity_check(
            symbol=symbol,
            price=price if price is not None else 0,
            avg_daily_volume=avg_daily_volume,
            action=action,
        )
        if not liquidity_check["allowed"]:
            return liquidity_check

        return {"allowed": True, "reason": ""}

    def _execute_authorized_kis_order(self, order_func, *args, **kwargs):
        """저수준 KIS 실주문 API를 이 executor의 검증 구간에서만 연다."""
        from api.kis_api import authorized_kis_order_submission

        with authorized_kis_order_submission():
            return self._execute_with_retry(order_func, *args, **kwargs)

    def _execute_with_retry(
        self,
        order_func,
        *args,
        symbol: str = "",
        action: str = "",
        price: float = 0,
        quantity: int = 0,
        strategy: str = "",
        signal_score: float = 0,
        reason: str = "",
    ) -> dict:
        """
        주문 함수를 최대 3회 재시도 (지수 백오프: 1초 → 2초 → 4초).
        모든 재시도 실패 시 dead-letter 테이블에 저장하여 주문 누락을 방지합니다.
        """
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                result = order_func(*args)
            except KISOrderResponseUnknown as exc:
                # 응답 유실 — 주문이 브로커에 접수됐을 수 있어 체결 여부 불명.
                # 재전송하면 이중 체결 위험이므로 즉시 중단하고 reconcile 대기로 넘긴다.
                # dead-letter에 넣지 않는다(접수됐을 수 있어 '주문 누락'이 아님).
                logger.error(
                    "주문 응답 유실 — 재전송 금지(이중 체결 방지), reconcile 대기: {} {} ({})",
                    action or "?", symbol or "?", exc,
                )
                return ORDER_RESPONSE_UNKNOWN
            if result is not None:
                if attempt > 1:
                    logger.info("주문 성공 ({}회째 시도)", attempt)
                return result

            if attempt < self.MAX_RETRIES:
                wait = 2 ** (attempt - 1)
                logger.warning(
                    "주문 실패 — {}초 후 재시도 ({}/{})",
                    wait, attempt, self.MAX_RETRIES,
                )
                time_mod.sleep(wait)

        logger.error("주문 최종 실패 ({}회 재시도 모두 실패)", self.MAX_RETRIES)

        if symbol and action:
            save_failed_order(
                symbol=symbol,
                action=action,
                price=price,
                quantity=quantity,
                reason=reason or "KIS API 주문 실패",
                strategy=strategy,
                signal_score=signal_score,
                retry_count=self.MAX_RETRIES,
                mode=self.mode,
                error_detail=f"{self.MAX_RETRIES}회 재시도 모두 실패",
                account_key=self.account_key,
            )

        return None

    def reconcile_open_orders_after_crash(self) -> list[dict]:
        """
        프로세스 재시작 직후: KIS 당일 미체결 주문을 조회해 건별 로깅한다.
        체결 완료분은 증권사 잔고에 반영되므로, 이후 `PortfolioManager.sync_with_broker(auto_correct=True)`로
        DB 포지션을 잔고에 맞추면 정합성이 맞춰진다(미체결 행 자체는 trades 테이블에 자동 삽입하지 않음).
        """
        if self.mode != "live":
            self.last_open_order_reconcile_status = {
                "checked": True,
                "reason": "paper_mode_skipped",
                "orders": [],
            }
            return []
        try:
            if self.kis_api and not getattr(self.kis_api, "_access_token", None):
                self.kis_api.authenticate()
        except Exception as e:
            logger.warning("[복구] KIS 인증 실패 — 미체결 조회 생략: {}", e)
            self.last_open_order_reconcile_status = {
                "checked": False,
                "reason": "kis_auth_failed",
                "error": str(e),
                "orders": [],
            }
            return []
        try:
            status_getter = getattr(self.kis_api, "get_open_orders_status", None)
            if callable(status_getter):
                status = status_getter()
                self.last_open_order_reconcile_status = status
                if not status.get("checked"):
                    logger.warning("[복구] KIS 미체결 조회 실패 상태: {}", status.get("reason"))
                    return []
                open_orders = status.get("orders", [])
            else:
                open_orders = self.kis_api.get_open_orders()
                self.last_open_order_reconcile_status = {
                    "checked": True,
                    "reason": "legacy_list_check",
                    "orders": open_orders,
                }
            reconciled_records = self._reconcile_persistent_open_order_records(open_orders)
            self.last_open_order_reconcile_status["persistent_order_reconciliations"] = reconciled_records
        except Exception as e:
            logger.warning("[복구] get_open_orders 실패: {}", e)
            self.last_open_order_reconcile_status = {
                "checked": False,
                "reason": "kis_open_orders_query_exception",
                "error": str(e),
                "orders": [],
            }
            return []
        for o in open_orders:
            logger.info(
                "[복구] 미체결 유지: {} {}주 매매구분={} 주문가={} 주문번호={}",
                o.get("symbol"),
                o.get("remaining_qty"),
                o.get("buy_sell"),
                o.get("order_price"),
                o.get("order_no"),
            )
        return open_orders
