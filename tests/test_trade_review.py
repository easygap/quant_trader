"""매매 복기: 매수와 매도를 같은 기준으로 비교하고, 건수가 적으면 판단하지 않는다."""
from core.trade_review import HORIZONS, MIN_SAMPLE, _sentence, reason_group, review_trades

DAYS = [f"2026-{m:02d}-{d:02d}" for m in range(1, 13) for d in range(1, 29)]
CD = "357870"


def path(start, step):
    """날마다 step씩 오르는 가격."""
    return {d: start * (1 + step) ** i for i, d in enumerate(DAYS)}


def trade(i, day, symbol, action, *, quantity=1, price=100.0, reason="리밸런싱: 비중 부족", account="hold"):
    return {"id": i, "executed_at": f"{day} 10:07:00", "symbol": symbol, "action": action, "quantity": quantity,
            "price": price, "reason": reason, "account_key": account}


def test_recorded_reasons_map_to_plain_names():
    cases = {
        "리밸런싱: 배치율 보충 (집계 54.9% → 설계 60.0%)": ("BUY", "주식 비중 확대"),
        "리밸런싱: 비중 부족 (0.0% → 10.0%, +10.0%)": ("BUY", "리밸런싱 매수"),
        "리밸런싱: 비중 초과 (15.3% → 10.0%, -5.3%) | PnL: 19,327원 (9.91%)": ("SELL", "리밸런싱 매도"),
        "리밸런싱: 배치율 초과 조정 (집계 56.8% → 설계 60.0%) | PnL: -48,465원 (-15.86%)": ("SELL", "주식 비중 축소"),
        "리밸런싱: RISK_EXIT STOP_LOSS: 손절: 현재가 373,500": ("SELL", "손절"),
        "손으로 판 것 | PnL: 익절 1,000원": ("SELL", "기타 매도"),
        None: ("BUY", "기타 매수"),
    }
    for text, (action, expected) in cases.items():
        assert reason_group(text, action) == expected


def test_buy_and_sell_are_scored_with_opposite_signs_from_the_closing_price():
    closes = {"069500": path(100, 0.0), "A": path(100, 0.01)}
    # 체결가 80원은 결과에 영향을 주지 않는다. 하루 안의 움직임은 체결비용에서 본다.
    result = review_trades([trade(1, DAYS[0], "A", "BUY", quantity=2, price=80.0), trade(2, DAYS[5], "A", "SELL", price=80.0)], closes)
    sell, buy = result["trades"]
    grown = round((1.01 ** HORIZONS["month"] - 1) * 100, 2)
    assert buy["after"]["month"]["return_pct"] == buy["after"]["month"]["edge_pct"] == grown
    assert sell["after"]["month"]["edge_pct"] == -grown
    assert "kept_edge_pct" not in buy["after"]["month"]


def test_sold_stock_is_compared_with_what_the_account_kept():
    closes = {"069500": path(100, 0.0), "A": path(100, -0.01), "B": path(100, 0.02), "C": path(100, 0.0), "OTHER": path(100, 0.5),
              CD: path(100, 0.0001)}
    trades = [trade(1, DAYS[0], "A", "BUY"), trade(2, DAYS[0], "B", "BUY"), trade(3, DAYS[0], "C", "BUY"),
              trade(4, DAYS[0], CD, "BUY"), trade(5, DAYS[0], "OTHER", "BUY", account="pocket"),
              trade(6, DAYS[3], "A", "SELL"), trade(7, DAYS[3], "C", "SELL")]          # C도 같은 날 다 팔았다
    sold = next(r for r in review_trades(trades, closes, ignore={CD})["trades"] if r["id"] == 6)
    kept = (1.02 ** HORIZONS["month"] - 1) * 100                                       # 남은 것은 B뿐이다
    assert sold["after"]["month"]["kept_pct"] == round(kept, 2)
    assert abs(sold["after"]["month"]["kept_edge_pct"] - (kept - (0.99 ** HORIZONS["month"] - 1) * 100)) < 0.02


def test_unfinished_horizons_stay_empty():
    closes = {"069500": path(100, 0.0), "A": path(100, 0.01)}
    last, recent = review_trades([trade(1, DAYS[-3], "A", "BUY"), trade(2, DAYS[-1], "A", "BUY")], closes)["trades"]
    assert last["latest"] is None and recent["latest"]["date"] == DAYS[-1]
    assert all(v is None for r in (last, recent) for v in r["after"].values())


def test_missing_prices_never_become_a_result():
    closes = {"069500": path(100, 0.0), "A": {d: 100.0 for d in DAYS if d != DAYS[0]}}
    row = review_trades([trade(1, DAYS[0], "A", "BUY")], closes)["trades"][0]
    assert row["latest"] is None and set(row["after"].values()) == {None}
    assert review_trades([trade(1, DAYS[0], "A", "BUY")], {"A": path(1, 0)})["status"] == "unavailable"
    assert review_trades([], closes)["status"] == "empty"


def test_verdict_waits_for_enough_three_month_results():
    closes = {"069500": path(100, 0.0), "A": path(100, 0.001)}
    few = review_trades([trade(i, DAYS[i], "A", "BUY") for i in range(MIN_SAMPLE - 1)], closes)
    enough = review_trades([trade(i, DAYS[i], "A", "BUY") for i in range(MIN_SAMPLE)], closes)
    assert not few["groups"][0]["enough"] and "참고만" in few["summary"][0]
    assert enough["groups"][0]["enough"] and enough["summary"][0].endswith("잘한 매매였습니다.")
    # 한 달 결과가 아무리 많아도 석 달이 안 지났으면 판단하지 않는다.
    late = review_trades([trade(i, DAYS[-30], "A", "BUY") for i in range(MIN_SAMPLE + 5)], closes)
    assert late["groups"][0]["horizons"]["month"]["count"] == MIN_SAMPLE + 5 and not late["groups"][0]["enough"]


def test_larger_trades_weigh_more_and_sentences_read_both_ways():
    closes = {"069500": path(100, 0.0), "UP": path(100, 0.01), "DOWN": path(100, -0.01)}
    group = review_trades([trade(1, DAYS[0], "UP", "BUY", quantity=9), trade(2, DAYS[0], "DOWN", "BUY")], closes)["groups"][0]
    assert group["horizons"]["month"]["edge_pct"] > 15 and group["horizons"]["month"]["helped"] == 1

    def say(action, edge, enough=True):
        result = {"count": 50, "edge_pct": edge}
        return _sentence({"action": action, "group": "손절", "enough": enough, "horizons": {"quarter": result}})

    assert say("SELL", 3.0) == "손절 50건은 석 달 뒤 시장보다 평균 3.0%p 덜 올랐습니다. 잘한 매매였습니다."
    assert say("SELL", -3.0).endswith("더 올랐습니다. 안 팔았으면 더 나았습니다.")
    assert say("BUY", -3.0).endswith("덜 올랐습니다. KODEX 200을 샀다면 더 나았습니다.")
    assert say("BUY", 0.2).endswith("시장과 비슷하게 움직였습니다. KODEX 200을 샀어도 비슷했습니다.")
    assert say("SELL", -0.2).endswith("시장과 비슷하게 움직였습니다. 안 팔았어도 비슷했습니다.")
