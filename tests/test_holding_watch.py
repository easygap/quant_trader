"""손절 전 점검이 실제 손절 판정과 같은 식을 쓰는지, 단계와 재매수 금지일이 맞는지."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace
import random

import pytest

from core.basket_risk import evaluate_basket_stops, relative_stop_basis
from core.holding_watch import blocked_symbols, watch_account

BASKET = {"risk": {"stop_loss_pct": 0.25, "stop_basis": "relative", "stop_benchmark": "069500", "reentry_cooldown_days": 60}}
DAYS = [(date(2026, 1, 5) + timedelta(days=i)).isoformat() for i in range(140)]
AS_OF, TODAY = DAYS[-1], date.fromisoformat(DAYS[-1])


def _trade(day, symbol, action, quantity, price, reason="", number=0):
    return {"id": number, "executed_at": f"{day} 10:08:00", "symbol": symbol, "action": action,
            "quantity": quantity, "price": price, "reason": reason, "account_key": "a"}


def _flat(price, **changes):
    return {d: float(changes.get(d, price)) for d in DAYS}


def _watch(trades, closes, basket=BASKET):
    return watch_account(basket, trades, closes, as_of=AS_OF, today=TODAY, names={"A": "가나다"})


def _single(stock_end, market_end):
    closes = {"A": _flat(100, **{AS_OF: stock_end}), "069500": _flat(200, **{AS_OF: market_end})}
    return _watch([_trade(DAYS[0], "A", "BUY", 3, 100)], closes)["holdings"][0]


@pytest.mark.parametrize("stock, stage", [(86, "ok"), (85, "review"), (81, "review"), (80, "warn"), (76, "warn"), (75, "stop")])
def test_stages_follow_the_share_of_the_stop_width(stock, stage):
    assert _single(stock, 200)["stage"] == stage


def test_a_falling_market_alone_never_raises_a_stage():
    row = _single(60, 120)                              # 종목도 시장도 40% 하락
    assert (row["return_pct"], row["market_pct"], row["relative_pct"], row["stage"]) == (-40.0, -40.0, 0.0, "ok")


def test_room_is_the_extra_fall_that_reaches_the_stop():
    row = _single(90, 200)
    assert 90 * (1 + row["room_pct"] / 100) == pytest.approx(75, abs=0.1)


def test_stop_stage_matches_the_real_stop_rule():
    """점검표의 '손절 기준 도달'과 리밸런서의 손절 판정이 어긋나면 화면을 믿을 수 없다."""
    rng = random.Random(20261222)
    stops = 0
    for _ in range(300):
        market = {d: rng.uniform(60, 140) for d in DAYS}
        closes = {"A": {d: rng.uniform(40, 140) for d in DAYS}, "069500": market}
        trades, held = [], 0
        for i, day in enumerate(sorted(rng.sample(DAYS[:-1], 6))):
            action = "BUY" if held == 0 or rng.random() < 0.6 else "SELL"
            quantity = rng.randint(1, 5) if action == "BUY" else rng.randint(1, held)
            held += quantity if action == "BUY" else -quantity
            trades.append(_trade(day, "A", action, quantity, rng.uniform(60, 120), number=i))
        rows = _watch(trades, closes)["holdings"]
        assert bool(rows) == (held > 0)
        if not held:
            continue
        # 장부처럼 평균 매입가를 구해 실제 손절 함수에 넣는다.
        average, quantity = 0.0, 0
        for t in trades:
            if t["action"] == "BUY":
                average = (average * quantity + t["price"] * t["quantity"]) / (quantity + t["quantity"])
                quantity += t["quantity"]
            else:
                quantity -= t["quantity"]
                average = average if quantity else 0.0
        basis = relative_stop_basis([SimpleNamespace(**{**t, "executed_at": datetime.fromisoformat(t["executed_at"])}) for t in trades], market)
        hits = evaluate_basket_stops(BASKET, [SimpleNamespace(symbol="A", avg_price=average, quantity=quantity, highest_price=0)],
                                     {"A": closes["A"][AS_OF]},
                                     {"benchmark": "069500", "price": market[AS_OF], "basis": {"A": basis["A"]["basis"]}})
        assert (rows[0]["stage"] == "stop") == bool(hits)
        stops += bool(hits)
    assert 30 < stops < 270                              # 두 경우가 모두 나왔다


def test_missing_prices_are_reported_not_guessed():
    trades = [_trade(DAYS[0], "A", "BUY", 1, 100)]
    for closes in ({"069500": _flat(200)}, {"A": _flat(100)}, {"A": _flat(100), "069500": {AS_OF: 200.0}}):
        result = _watch(trades, closes)
        assert result["holdings"] == [] and "계산하지 못했습니다" in result["issues"][0]


def test_only_stop_exits_block_buying_and_the_release_day_is_free():
    trades = [_trade("2026-04-01", "A", "BUY", 1, 100), _trade("2026-04-10", "A", "SELL", 1, 70, "RISK_EXIT STOP_LOSS: 시장 대비 손절"),
              _trade("2026-04-01", "B", "BUY", 2, 100), _trade("2026-04-10", "B", "SELL", 1, 120, "비중 조정")]
    assert blocked_symbols(BASKET, trades, date(2026, 4, 9)) == {}
    assert blocked_symbols(BASKET, trades, date(2026, 6, 8)) == {"A": {"sold": "2026-04-10", "release": "2026-06-09"}}
    assert blocked_symbols(BASKET, trades, date(2026, 6, 9)) == {}


def test_long_laggards_are_marked_even_when_the_purchase_looks_fine():
    stock = {d: 200.0 if i < 20 else 150.0 for i, d in enumerate(DAYS)}
    closes = {"A": {**stock, DAYS[0]: 100.0}, "069500": _flat(200)}
    row = _watch([_trade(DAYS[0], "A", "BUY", 1, 100)], closes)["holdings"][0]
    assert row["stage"] == "ok" and row["lag_100d_pct"] == 0.0 and row["lagging"] is False
    closes["A"] = {**{d: 200.0 for d in DAYS}, DAYS[0]: 100.0, AS_OF: 150.0}
    row = _watch([_trade(DAYS[0], "A", "BUY", 1, 100)], closes)["holdings"][0]
    assert row["stage"] == "ok" and row["lag_100d_pct"] == -25.0 and row["lagging"] is True


def test_accounts_without_a_stop_have_nothing_to_watch():
    result = _watch([_trade(DAYS[0], "A", "BUY", 1, 100)], {"A": _flat(100), "069500": _flat(200)}, {"risk": {"stop_loss_pct": 0}})
    assert result["stop_pct"] is None and result["holdings"] == [] and result["issues"] == []
