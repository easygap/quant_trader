"""손절 전 점검 — 보유 종목이 손절선까지 얼마나 남았는지 끝난 거래일의 종가로 잰다.

손절은 한 종목이 산 뒤 KODEX 200보다 25% 넘게 뒤처지면 그날 바로 나간다. 전문 운용사는 그 전에
단계를 두고 왜 빠졌는지부터 적는다(국민연금 운용규정 시행규칙 26조의4). 여기서는 손절폭의 60%와
80%에서 알린다. 2021년부터의 실제 가격으로 돌려 보니 손절까지 간 종목의 98~100%가 18~40거래일
먼저 첫 단계에 걸렸다.

이 모듈은 알리기만 한다. 점검 기록이 비어 있어도 매도와 재매수를 막지 않고, 실제 손절은
core.basket_risk.evaluate_basket_stops가 매일 아침 장중 가격으로 따로 판정한다.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from core.basket_risk import (
    _REENTRY_BLOCKING_ACTIONS, basket_risk_config, reentry_cooldown_days, relative_stop_basis, stop_basis,
)

REVIEW_SHARE = 0.6                               # 손절폭 25%면 시장보다 15% 뒤처졌을 때
WARN_SHARE = 0.8                                 # 20% 뒤처졌을 때
LAG_SESSIONS, LAG_PCT = 100, -10.0               # 오래 들고 있어 매입일 기준으로는 멀쩡해 보이는 종목


def _in_order(trades: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(trades, key=lambda t: (str(t["executed_at"]), t.get("id") or 0))


def _positions(trades: list[Mapping[str, Any]]) -> dict[str, dict]:
    """장부와 같은 규칙으로 수량과 평균 매입가를 되살린다. 매도는 평균을 바꾸지 않는다."""
    book: dict[str, dict] = {}
    for t in trades:
        symbol, quantity = str(t["symbol"]), int(t["quantity"])
        entry = book.setdefault(symbol, {"quantity": 0, "average": 0.0, "since": None})
        if str(t["action"]).upper() == "SELL":
            entry["quantity"] -= quantity
            if entry["quantity"] <= 0:
                book.pop(symbol)
            continue
        total = entry["quantity"] + quantity
        entry["average"] = (entry["average"] * entry["quantity"] + float(t["price"]) * quantity) / total
        entry["since"] = entry["since"] or str(t["executed_at"])[:10]
        entry["quantity"] = total
    return book


def still_held(rows: Iterable[Mapping[str, Any]], trades: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """점검표를 만든 뒤에 판 종목을 뺀다. 팔았다가 다시 산 종목도 매수일이 달라졌으므로 뺀다."""
    held = _positions(_in_order(trades))
    return [row for row in rows if (held.get(row["symbol"]) or {}).get("since") == row["since"]]


def blocked_symbols(basket: Mapping[str, Any], trades: Iterable[Mapping[str, Any]], day: date) -> dict[str, dict]:
    """그날 재매수가 막혀 있던 종목 → 판 날과 풀리는 날. 손절·트레일링으로 나간 종목만 해당한다."""
    days = reentry_cooldown_days(dict(basket))
    blocked: dict[str, dict] = {}
    for t in trades:
        if str(t["action"]).upper() != "SELL" or not any(tag in str(t.get("reason") or "") for tag in _REENTRY_BLOCKING_ACTIONS):
            continue
        sold = date.fromisoformat(str(t["executed_at"])[:10])
        release = sold + timedelta(days=days)
        if sold <= day < release:
            blocked[str(t["symbol"])] = {"sold": sold.isoformat(), "release": release.isoformat()}
    return blocked


def _stage(relative: float, stop: float) -> str:
    if relative <= -stop:                               # 실제 손절 판정과 똑같이 비교한다
        return "stop"
    share = round(-relative / stop, 9)                  # 80%가 소수점 오차로 79.999…%가 되지 않게
    return "warn" if share >= WARN_SHARE else "review" if share >= REVIEW_SHARE else "ok"


def watch_account(
    basket: Mapping[str, Any], trades: Iterable[Mapping[str, Any]], closes: Mapping[str, Mapping[str, float]], *,
    as_of: str, today: date, names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """계좌 하나의 종목별 점검표. trades는 그 계좌의 첫 매매부터 모두, closes는 종목 → {날짜: 종가}."""
    trades = _in_order(trades)
    names = names or {}
    stop = basket_risk_config(dict(basket))["stop_loss_pct"]
    kind, benchmark = stop_basis(dict(basket))
    result: dict[str, Any] = {"as_of": as_of, "stop_pct": None if stop is None else round(stop * 100, 1),
                              "basis": kind, "benchmark": benchmark, "holdings": [], "issues": [],
                              "reentry": [{"symbol": s, "name": names.get(s, s), **when}
                                          for s, when in blocked_symbols(basket, trades, today).items()]}
    if stop is None:
        return result

    market = closes.get(benchmark) or {} if benchmark else {}
    basis = relative_stop_basis(
        [SimpleNamespace(**{**t, "executed_at": datetime.fromisoformat(str(t["executed_at"]))}) for t in trades], market)
    sessions = sorted(d for d in market if d <= as_of)
    for symbol, held in _positions(trades).items():
        name = names.get(symbol, symbol)
        price = (closes.get(symbol) or {}).get(as_of)
        start = (basis.get(symbol) or {}).get("basis")
        if not price or (benchmark and (not market.get(as_of) or not start)):
            result["issues"].append(f"{name}: {as_of} 종가나 매수일 지수가 없어 계산하지 못했습니다")
            continue
        own = price / held["average"] - 1.0
        moved = market[as_of] / start - 1.0 if benchmark else 0.0
        relative = (1.0 + own) / (1.0 + moved) - 1.0
        row = {"symbol": symbol, "name": name, "quantity": held["quantity"], "since": held["since"], "price": price,
               "return_pct": round(own * 100, 1), "market_pct": round(moved * 100, 1) if benchmark else None,
               "relative_pct": round(relative * 100, 1), "stage": _stage(relative, stop),
               # 지금부터 (시장보다) 이만큼 더 빠지면 손절된다.
               "room_pct": round(((1.0 - stop) / (1.0 + relative) - 1.0) * 100, 1), "lag_100d_pct": None, "lagging": False}
        if benchmark and len(sessions) > LAG_SESSIONS:
            past = sessions[-1 - LAG_SESSIONS]
            if (closes.get(symbol) or {}).get(past):
                lag = (price / closes[symbol][past]) / (market[as_of] / market[past]) - 1.0
                row.update(lag_100d_pct=round(lag * 100, 1), lagging=lag * 100 <= LAG_PCT)
        result["holdings"].append(row)
    result["holdings"].sort(key=lambda r: r["relative_pct"])
    return result
