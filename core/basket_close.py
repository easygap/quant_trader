"""Separate, reproducible close valuations from dated intraday observations.

Only paper ledgers are finalized here. Historical rows lacking positions/quote
dates remain unverified; operating NAVs and their TWR chain are never rewritten.
"""
from datetime import datetime, timedelta
from contextlib import closing
import math
import os
from pathlib import Path
import sqlite3
import time
from zoneinfo import ZoneInfo

from loguru import logger

from core.krx_session import krx_session_hours

KST = ZoneInfo("Asia/Seoul")
DIRECT_CLOSE_METHOD = "observed_close_to_close_start_period_flows"
MAX_RECOVERY_SESSIONS = 10  # 이보다 오래된 공백은 되살리지 않는다
# 못 적은 종가를 기다리는 거래일 수. 이보다 늦게 적은 종가는 어차피 검증에 들어가지 않는다
# (config/paper_validation.yaml의 maximum_capture_delay_sessions와 같은 값).
RETRY_SESSIONS = 2
RETRY_PAUSE = 3             # 시세를 못 받았을 때 다시 받아 보기까지 쉬는 시간(초)


class CloseNotConfirmed(ValueError):
    """당일 정규장 종가를 아직 확인하지 못했다. 다음 실행에서 적는다(실행 기록에 이 이름이 이유로 남는다)."""


def _local(value):
    return value.astimezone(KST).replace(tzinfo=None) if value.tzinfo else value


def _close_lock():
    from core.runtime_lock import process_runtime_lock
    directory = Path(os.environ.get("QUANT_RUNTIME_LOCK_DIR", Path(__file__).resolve().parents[1] / "data"))
    return process_runtime_lock(directory / ".basket_close_collection.lock", label="계좌 종가 기록")


def _session_mark(collector, symbol, day, now):
    """이 종가를 정규장 종가로 확인했는지. 아직 적으면 안 되면 None.

    종가 기록은 나중에 고칠 수 없는데, 다음 날 아침이면 확정된 값이 나온다. 그래서 당일에 확인하지
    못한 값은 적지 않고 다음 실행에 맡긴다. 하루가 지나도 확인할 길이 없으면 표시를 남기고 적는다.
    """
    check = getattr(collector, "is_regular_close", None)
    if not callable(check):
        return {}
    confirmed = bool(check(symbol, day))
    return {"regular_close": confirmed} if confirmed or now.date().isoformat() > day else None


def finalize_basket_closes(rebalancer, now=None):
    with _close_lock() as acquired:
        return _finalize_basket_closes(rebalancer, now) if acquired else []


def _finalize_basket_closes(rebalancer, now=None):
    from core.trading_hours import TradingHours
    from core.portfolio_manager import twr_period_return
    from database.models import TradeHistory, get_session
    from database.repositories import (append_portfolio_valuation, get_portfolio_valuations,
                                       get_cash_flows)

    if rebalancer._ledger_mode() != "paper":
        return []
    now = _local(now or datetime.now(KST))
    calendar = TradingHours(rebalancer.config)
    key = rebalancer.account_key
    valuations = get_portfolio_valuations(key, "paper")
    closed = [v["date"][:10] for v in valuations if v["kind"] == "close"]
    if closed:
        # 첫 종가 뒤로는 종가 수집과 똑같이 적는다. 장중 기록이 있는 날만 골라 적으면 그 앞에 빠진 날을 다시 채울 수 없다.
        days = _missed_sessions(calendar, closed[-1], _last_completed(calendar, now))
        if not days:
            return []
        rows = _collect_in_order(calendar, key.partition(":")[2], {"initial_capital": rebalancer.portfolio_mgr.initial_capital},
                                 rebalancer.config, lambda: rebalancer.data_collector, now, days)
        for row in rows:
            if row["status"] == "unavailable":
                _note_held(key, f"{row['day']}:{row['reason']}", f"종가 평가 보류: {key} {row['day']} 종가를 적지 못함({row['reason']})")
        return [row["day"] for row in rows if row["saved"]]
    candidates = {}
    for v in valuations:
        day = v["date"][:10]
        hours = krx_session_hours(datetime.fromisoformat(day), regular_close=calendar.market_close)
        if (v["kind"] == "intraday" and now >= hours.confirmed_at and calendar.is_trading_day(hours.close_at)
                and datetime.fromisoformat(v["measured_at"]) <= hours.close_at):
            candidates[day] = v, hours.close_at
    flows = get_cash_flows(key, "paper")
    for day, (baseline, cutoff) in sorted(candidates.items()):
        boundary = datetime.fromisoformat(baseline["measured_at"])
        context = baseline["context"]
        if "positions" not in context:
            continue
        quantities = {p["symbol"]: int(p["quantity"]) for p in context["positions"]}
        cash = float(baseline["cash"])
        session = get_session()
        try:
            trades = session.query(TradeHistory).filter(
                TradeHistory.account_key == key, TradeHistory.mode == "paper",
                TradeHistory.executed_at > boundary, TradeHistory.executed_at <= cutoff,
            ).order_by(TradeHistory.executed_at, TradeHistory.id).all()
        finally:
            session.close()
        for t in trades:
            if t.action not in ("BUY", "SELL"):
                raise ValueError(f"Unknown trade action: {t.action}")
            sign = 1 if t.action == "BUY" else -1
            quantities[t.symbol] = quantities.get(t.symbol, 0) + sign * t.quantity
            # Slippage is already in the execution amount; do not charge it twice.
            cash -= sign * t.total_amount + float(t.commission or 0) + float(t.tax or 0)
        flow = sum(amount for at, amount in flows if boundary < at <= cutoff)
        cash += flow
        if any(q < 0 for q in quantities.values()) or cash < -1:
            raise ValueError(f"Inconsistent close ledger: {key} {day}")
        holdings = []
        for symbol, quantity in quantities.items():
            if quantity == 0:
                continue
            df = rebalancer.data_collector.fetch_korean_stock(symbol, day, day)
            if df is None or df.empty or "close" not in df:
                break
            dates = df["date"] if "date" in df else df.index
            matches = [i for i, d in enumerate(dates) if str(d)[:10] == day]
            if len(matches) != 1:
                break
            price = float(df["close"].iloc[matches[0]])
            mark = _session_mark(rebalancer.data_collector, symbol, day, now)
            if mark is None or not math.isfinite(price) or price <= 0:
                break
            holdings.append({"symbol": symbol, "quantity": quantity, "price": price,
                             "quote_date": day, "source": rebalancer.data_collector.get_last_source_info().get("source") or "unknown",
                             "observed_at": now.isoformat(), **mark})
        else:
            total = cash + sum(p["quantity"] * p["price"] for p in holdings)
            if baseline["total_value"] + flow <= 0:
                raise ValueError(f"Close return has no funded baseline: {key} {day}")
            index = (1 + baseline["cumulative_return"] / 100) * (1 + twr_period_return(baseline["total_value"], total, flow))
            close_context = {"valuation_kind": "close", "positions": holdings, "quote_dates": [day],
                             "baseline_valuation_id": baseline["id"], "baseline_measured_at": boundary.isoformat(),
                             "trade_ids": [t.id for t in trades], "flow_since": flow,
                             "return_method": "linked_measurements_start_period_flows",
                             "daily_return_available": False}
            append_portfolio_valuation(account_key=key, mode="paper", day=day, measured_at=cutoff,
                                       total_value=total, cash=cash, cumulative_return=(index - 1) * 100,
                                       daily_return=0.0, mdd=(1 - index / max(1.0, index)) * 100, context=close_context)
            return [day, *_finalize_basket_closes(rebalancer, now)]
        _note_held(key, f"{day}:{symbol}", f"종가 평가 보류: {key} {day} {symbol} 당일 가격 미확인")
    return []


def _note_held(key, detail, message):
    """적지 못한 종가를 운영 기록에 한 번만 남긴다."""
    from core.cycle_observability import record_cycle_event
    from database.models import OperationEvent, get_session
    with get_session() as session:
        seen = session.query(OperationEvent.id).filter_by(
            event_type="CLOSE_VALUATION_MISSING_PRICE", strategy=key, mode="paper", detail=detail,
        ).first()
    if not seen:
        record_cycle_event("CLOSE_VALUATION_MISSING_PRICE", message, strategy=key, mode="paper", severity="warning", detail=detail)


def _finite(value, *, positive=False):
    if isinstance(value, bool):
        raise ValueError("boolean ledger number")
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError("invalid ledger number")
    return number


def _close_coverage(config, baskets, day):
    """Read presence only; never initialize a database or claim source validation."""
    expected = [name for name, basket in baskets.items() if basket.get("enabled") is True]
    result = {"session": day, "expected": len(expected), "present": 0, "missing": len(expected),
              "verification": "presence_only", "baskets": [
                  {"basket": name, "status": "missing", "close_count": 0, "latest_close_session": None}
                  for name in expected]}
    path = Path(config.database.get("sqlite_path", "data/quant_trader.db"))
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[1] / path
    if config.database.get("type") == "postgresql" or not path.is_file():
        return {**result, "status": "unavailable", "reason": "close_ledger_missing"}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
            connection.execute("PRAGMA query_only=ON")
            table = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='portfolio_valuations'").fetchone()
            if not table:
                return {**result, "status": "missing", "reason": "close_schema_missing"}
            for item in result["baskets"]:
                key = f"basket_rebalance:{item['basket']}"
                count, latest = connection.execute(
                    "SELECT SUM(CASE WHEN substr(date,1,10)=? THEN 1 ELSE 0 END), MAX(substr(date,1,10)) "
                    "FROM portfolio_valuations WHERE account_key=? AND mode='paper' AND kind='close'",
                    (day, key),
                ).fetchone()
                item.update(close_count=int(count or 0), latest_close_session=latest,
                            status="present" if count else "missing")
        result["present"] = sum(item["status"] == "present" for item in result["baskets"])
        result["missing"] = result["expected"] - result["present"]
        return {**result, "status": "complete" if not result["missing"] else "missing"}
    except sqlite3.Error:
        return {**result, "status": "unavailable", "reason": "close_ledger_read_failed"}


def _last_completed(calendar, now):
    """now에 이미 종가가 확정된 마지막 거래일."""
    ready = calendar.is_trading_day(now) and now >= krx_session_hours(now, regular_close=calendar.market_close).confirmed_at
    day = now if ready else now - timedelta(days=1)
    while not calendar.is_trading_day(day):
        day -= timedelta(days=1)
    return day


def _missed_sessions(calendar, latest, completed):
    """마지막 종가 기록 다음부터 마지막 거래일까지, 기록이 없는 거래일(오래된 순).

    컴퓨터가 꺼져 하루를 통째로 놓친 날이다. 종가 기록이 한 번도 없던 계좌는 되살리지 않는다.
    """
    if not latest:
        return []
    days, day = [], completed
    while day.date().isoformat() > latest and len(days) < MAX_RECOVERY_SESSIONS:
        if calendar.is_trading_day(day):
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def _collect_one_close(name, basket, config, collector, now, cutoff):
    """Value one session's close using the actual paper trade/flow ledger at its cutoff."""
    from database.models import TradeHistory, Position, CashFlow, get_session
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations

    key, day = f"basket_rebalance:{name}", cutoff.date().isoformat()
    valuations = get_portfolio_valuations(key, "paper", kind="close")
    if any(row["date"][:10] == day for row in valuations):
        return {"basket": name, "status": "already_recorded", "day": day, "saved": False}
    with get_session() as session:
        trades = session.query(TradeHistory).filter_by(account_key=key, mode="paper").order_by(TradeHistory.executed_at, TradeHistory.id).all()
        flows = session.query(CashFlow).filter_by(account_key=key, mode="paper").all()
        positions = session.query(Position).filter_by(account_key=key, mode="paper").all()
    initial = _finite(basket.get("initial_capital", config.risk_params.get("position_sizing", {}).get("initial_capital", 10000000)), positive=True)
    cash, quantities, current_quantities, trade_ids = initial, {}, {}, []
    for trade in trades:
        if trade.action not in {"BUY", "SELL"} or trade.executed_at > now:
            raise ValueError("invalid trade chronology or side")
        quantity = _finite(trade.quantity, positive=True)
        if int(quantity) != quantity:
            raise ValueError("noninteger ledger quantity")
        sign = 1 if trade.action == "BUY" else -1
        current_quantities[trade.symbol] = current_quantities.get(trade.symbol, 0) + sign * int(quantity)
        if trade.executed_at > cutoff:
            continue
        amount, commission, tax = (_finite(getattr(trade, field)) for field in ("total_amount", "commission", "tax"))
        if amount <= 0 or min(commission, tax) < 0:
            raise ValueError("negative trade amount or costs")
        quantities[trade.symbol] = quantities.get(trade.symbol, 0) + sign * int(quantity)
        cash -= sign * amount + commission + tax
        trade_ids.append(trade.id)
    held = {}
    for position in positions:
        quantity = _finite(position.quantity)
        if quantity < 0 or int(quantity) != quantity or position.symbol in held:
            raise ValueError("invalid current position quantity")
        if quantity:
            held[position.symbol] = int(quantity)
    if held != {symbol: q for symbol, q in current_quantities.items() if q}:
        raise ValueError("paper position and trade ledger disagree")
    valid_flows = [(flow.occurred_at, _finite(flow.amount)) for flow in flows]
    if any(at > now for at, _ in valid_flows):
        raise ValueError("cash flow in the future")
    cash += sum(amount for at, amount in valid_flows if at <= cutoff)
    if cash < -1 or any(q < 0 for q in quantities.values()):
        raise ValueError("invalid cutoff cash or inventory")
    holdings = []
    for symbol, quantity in sorted(quantities.items()):
        if not quantity:
            continue
        frame = collector.fetch_korean_stock(symbol, day, day)
        if frame is None or frame.empty or "close" not in frame:
            raise ValueError("exact session close missing")
        dates = frame["date"] if "date" in frame else frame.index
        matches = [i for i, value in enumerate(dates) if str(value)[:10] == day]
        if len(matches) != 1:
            raise ValueError("exact session close missing or duplicated")
        source_info = collector.get_last_source_info()
        source = (source_info.get("history") or {}).get(symbol) or source_info.get("source")
        if not isinstance(source, str) or not source or source == "unknown":
            raise ValueError("close source unavailable")
        mark = _session_mark(collector, symbol, day, now)
        if mark is None:
            raise CloseNotConfirmed("regular session close not confirmed yet")
        holdings.append({"symbol": symbol, "quantity": quantity,
                         "price": _finite(frame["close"].iloc[matches[0]], positive=True),
                         "quote_date": day, "source": source, "observed_at": now.isoformat(), **mark})
    total = cash + sum(row["quantity"] * row["price"] for row in holdings)
    _finite(total, positive=True)
    prior = [row for row in valuations if row["date"][:10] < day]
    baseline = prior[-1] if prior else None
    boundary = datetime.fromisoformat(baseline["measured_at"]) if baseline else cutoff
    flow = sum(amount for at, amount in valid_flows if boundary < at <= cutoff)
    if baseline:
        denominator = _finite(baseline["total_value"], positive=True) + flow
        if denominator <= 0:
            raise ValueError("close interval has no funded baseline")
        previous_index = 1 + _finite(baseline["cumulative_return"]) / 100
        _finite(previous_index, positive=True)
        index = previous_index * total / denominator
        daily = (index / previous_index - 1) * 100
    else:
        index, daily = 1.0, 0.0  # First observation anchors a series, not historical profit.
    peak = max([1.0, index] + [1 + row["cumulative_return"] / 100 for row in prior])
    context = {"valuation_kind": "close", "positions": holdings, "quote_dates": [day],
               "return_method": DIRECT_CLOSE_METHOD, "first_close_in_series": baseline is None,
               "baseline_valuation_id": baseline["id"] if baseline else None,
               "baseline_measured_at": boundary.isoformat(), "ledger_cutoff_at": cutoff.isoformat(),
               "flow_since": flow, "trade_ids": trade_ids, "initial_capital": initial,
               "daily_return_available": baseline is not None, "observation_only": True}
    append_portfolio_valuation(account_key=key, mode="paper", day=day, measured_at=cutoff,
                               total_value=total, cash=cash, cumulative_return=(index - 1) * 100,
                               daily_return=daily, mdd=(1 - index / peak) * 100, context=context)
    return {"basket": name, "status": "recorded", "day": day, "saved": True,
            "total_value": total, "positions": len(holdings), "first_close_in_series": baseline is None}


def _collect_in_order(calendar, name, basket, config, factory, now, days):
    """오래된 거래일부터 적고, 못 적은 날이 나오면 거기서 멈춘다. 다음 실행 때 그날부터 다시 한다.

    종가는 앞 거래일 기록에 이어 붙이므로, 뒤의 날을 먼저 적으면 못 적은 날은 다시 채울 수 없다. 다만 휴장일이
    달력에 빠져 있으면 그날 종가는 끝내 나오지 않는다. 그래서 RETRY_SESSIONS가 지난 날은 비워 두고 넘어간다.
    잠깐 끊긴 것 때문에 넘어가지 않도록, 실패하면 바로 한 번 더 받아 본다.
    """
    rows = []
    for later, day in zip(reversed(range(len(days))), days):
        cutoff = krx_session_hours(day, regular_close=calendar.market_close).close_at
        try:
            try:
                row = _collect_one_close(name, basket, config, factory(), now, cutoff)
            except Exception:
                time.sleep(RETRY_PAUSE)
                collector = factory()
                # 10시 매매 실행은 같은 수집기를 계속 쓴다. 먼저 받아 둔 시세에 그날이 빠져 있으면 지우고 새로 받는다.
                getattr(collector, "clear_krx_ohlcv_range_cache", lambda: None)()
                row = _collect_one_close(name, basket, config, collector, now, cutoff)
        except Exception as exc:
            logger.warning("{} {} 종가를 적지 못했습니다: {}", name, cutoff.date(), exc)
            row = {"basket": name, "status": "unavailable", "saved": False, "day": cutoff.date().isoformat(),
                   "reason": type(exc).__name__}
        rows.append(row)
        if row["status"] == "unavailable" and later <= RETRY_SESSIONS:
            break
    return rows


def collect_basket_closes(config=None, *, now=None, collector_factory=None):
    """After-close observation; missed sessions are recovered from the ledger, oldest first.

    A recovered close never copies today's holdings: quantities and cash replay the
    trade ledger up to that session's own cutoff, and the capture time stays honest.
    With nothing missed, a run before settlement only reads presence.
    """
    from config.config_loader import Config
    from core.trading_hours import TradingHours
    config = config or Config.get()
    observed = _local(now or datetime.now(KST))
    calendar = TradingHours(config)
    completed = _last_completed(calendar, observed)
    ready = completed.date() == observed.date()      # 오늘 종가가 확정됐다
    completed_day = completed.date().isoformat()
    report = {"schema_version": 1, "observed_at": observed.isoformat(), "day": observed.date().isoformat(),
              "expected_session": completed_day, "last_completed_session": completed_day,
              "observation_only": True, "orders_submitted": 0, "rows_saved": 0, "baskets": []}
    if str(config.trading.get("mode", "paper")).lower() == "live":
        return {**report, "status": "disabled", "reason": "paper_ledgers_only"}
    from core.basket_rebalancer import BasketRebalancer
    baskets = BasketRebalancer._load_baskets_config()
    report["coverage"] = _close_coverage(config, baskets, completed_day)
    missed = {row["basket"]: _missed_sessions(calendar, row["latest_close_session"],
                                              observed - timedelta(days=1) if ready else completed)
              for row in report["coverage"]["baskets"]}

    def before_settlement():
        missing = report["coverage"]["status"] != "complete"
        return {**report, "status": "previous_close_missing" if missing else "awaiting_close",
                "reason": "last_completed_session_close_missing" if missing else "same_day_final_close_not_available_yet"}

    if not ready and not any(missed.values()):
        return before_settlement()
    report["recovered"] = []
    from core.data_collector import DataCollector
    factory = collector_factory or (lambda: DataCollector(config))
    with _close_lock() as acquired:
        if not acquired:
            return {**report, "status": "busy", "reason": "close_collection_already_running"}
        for name, basket in baskets.items():
            if basket.get("enabled") is not True:
                continue
            rows = _collect_in_order(calendar, name, basket, config, factory, observed, [*missed[name], *([observed] if ready else [])])
            if ready and rows[-1]["day"] != completed_day:
                rows.append({"basket": name, "status": "unavailable", "saved": False, "day": completed_day,
                             "reason": "earlier_close_missing"})
            for row in rows:
                report["baskets" if ready and row["day"] == completed_day else "recovered"].append(row)
    report["rows_saved"] = sum(row["saved"] for row in report["baskets"] + report["recovered"])
    if not ready:
        report["coverage"] = _close_coverage(config, baskets, completed_day)
        return before_settlement()
    successes = sum(row["status"] in {"recorded", "already_recorded"} for row in report["baskets"])
    report["status"] = "completed" if report["baskets"] and successes == len(report["baskets"]) else ("partial" if successes else "unavailable")
    report["coverage"] = _close_coverage(config, baskets, completed_day)
    return report
