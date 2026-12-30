"""할 일 목록: 비중이 며칠째 벗어났는지, 기한, 임시 설정, 계좌 상태, 일정."""
import ast
import copy
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from core import operations_desk as desk

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 22)
HOLD = {
    "holdings": {"A": 0.25, "B": 0.25, "C": 0.25, "D": 0.25}, "holding_names": {"A": "가", "B": "나", "C": "다", "D": "라"},
    "risk": {"stop_loss_pct": 0.25, "stop_basis": "relative", "reentry_cooldown_days": 60},
    "rebalance": {"deployment_band": 0.03, "min_trade_amount": 10},
}


@pytest.fixture
def config():
    return desk.load_desk_config()


def _valuation(day, weights, *, target=0.6, kind="intraday", total=10_000.0, time="10:08", shares=100):
    stock = sum(weights.values())
    assets = [{"asset": "equity", "label": "주식", "actual": stock, "target": target, "gap": stock - target}]
    return {"date": day, "measured_at": f"{day}T{time}:00", "kind": kind, "total_value": total, "context": {
        "allocation": {"status": "OK", "assets": assets},
        "positions": [{"symbol": s, "quantity": shares, "price": w * total / shares} for s, w in weights.items() if w]}}


def _days(count, end=TODAY):
    days, day = [], end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return days[::-1]


def _stop(symbol, day):
    return {"symbol": symbol, "action": "SELL", "executed_at": f"{day} 10:08:00", "reason": "RISK_EXIT STOP_LOSS: 시장 대비 손절"}


FULL = {"A": .15, "B": .15, "C": .15, "D": .15}
EMPTY_D = {"A": .15, "B": .15, "C": .15, "D": 0}


# --- 비중 이탈 일수 -------------------------------------------------

def test_a_slot_left_empty_after_a_stop_is_not_counted_until_buying_is_allowed_again():
    """2026년 11월 현대모비스: 재매수 금지가 풀린 뒤에도 비어 있던 날만 이탈로 센다."""
    days = _days(12)
    sold = (date.fromisoformat(days[6]) - timedelta(days=60)).isoformat()          # 일곱째 날에 금지가 풀린다
    values = [_valuation(d, EMPTY_D) for d in days]
    before = desk.weight_drift(values[:6], HOLD, [_stop("D", sold)], today=date.fromisoformat(days[5]))
    assert before["out_of_range"] and before["sessions"] == 0 and before["waiting"] == ["D"] and before["empty"] == []
    after = desk.weight_drift(values, HOLD, [_stop("D", sold)], today=TODAY)
    assert (after["sessions"], after["since"], after["empty"], after["waiting"]) == (6, days[6], ["D"], [])
    assert after["gap_pct"] == after["fixable_pct"] == -15.0


def test_days_without_a_verdict_do_not_restart_the_count():
    days = _days(6)
    values = [_valuation(d, EMPTY_D) for d in days]
    values[3]["context"] = {}
    result = desk.weight_drift(values, HOLD, [], today=TODAY)
    assert result["sessions"] == 5 and result["since"] == days[0]


def test_the_last_measurement_of_the_day_and_not_the_close_decides():
    day = TODAY.isoformat()
    values = [_valuation(day, EMPTY_D, time="10:08"), _valuation(day, FULL, time="11:08"), _valuation(day, EMPTY_D, kind="close", time="16:30")]
    assert desk.weight_drift(values, HOLD, [], today=TODAY)["sessions"] == 0


def test_too_much_stock_counts_as_well():
    result = desk.weight_drift([_valuation(d, {k: .17 for k in "ABCD"}) for d in _days(2)], HOLD, [], today=TODAY)
    assert result["sessions"] == 2 and result["fixable_pct"] == 8.0


def test_a_gap_smaller_than_half_a_share_cannot_be_fixed():
    basket = {"holdings": {"069500": 1.0}, "rebalance": {"deployment_band": 0.03, "min_trade_amount": 50_000}}
    value = _valuation(TODAY.isoformat(), {"069500": 0.225}, target=0.30, total=360_000.0, shares=1)
    result = desk.weight_drift([value], basket, [], today=TODAY)
    assert result["gap_pct"] == -7.5 and result["limit_pct"] == 11.2 and result["sessions"] == 0


def test_no_records_means_no_verdict():
    assert desk.weight_drift([], HOLD, [], today=TODAY) is None


# --- 할 일과 기한 ---------------------------------------------------

def _account(**extra):
    return {"key": "basket_rebalance:h", "name": "대형주", "basket": HOLD, "overlay": None, "design_fraction": 0.6,
            "valuations": [], "trades": [], "missing_deposits": [], **extra}


def _build(config, today=TODAY, accounts=None, board=None):
    return desk.build_desk(config, today=today, holidays={"2026-12-25", "2026-12-31", "2027-01-01"},
                           accounts=accounts if accounts is not None else [_account()], board=board)


@pytest.mark.parametrize("sessions, state", [(2, None), (3, "soon"), (5, "soon"), (6, "overdue")])
def test_a_persistent_gap_becomes_a_task_and_then_overdue(config, sessions, state):
    result = _build(config, accounts=[_account(valuations=[_valuation(d, EMPTY_D) for d in _days(sessions)])])
    tasks = [t for t in result["todos"] if t["id"].startswith("drift:")]
    assert [t["state"] for t in tasks] == ([state] if state else [])
    if state:
        assert f"{sessions}거래일째" in tasks[0]["title"] and "아직 못 산 종목: 라" in tasks[0]["detail"]
    if state == "overdue":
        assert result["todos"][0] is tasks[0]                 # 기한이 지난 일이 맨 위


def test_items_move_up_as_their_due_date_approaches(config):
    for item in config["items"]:
        item.pop("done", None)                                # 실제 목록에서 끝낸 일이 늘어도 기한 계산만 본다
    today = date(2026, 12, 29)
    states = {t["id"]: t["state"] for t in _build(config, today)["todos"]}
    assert states["krx-site-change"] == "overdue" and states["smtp-password"] == "open"
    assert {t["id"]: t["state"] for t in _build(config, date(2027, 1, 3))["todos"]}["smtp-password"] == "soon"


def test_future_items_wait_and_finished_items_disappear(config):
    ids = {t["id"] for t in _build(config)["todos"]}
    assert "quarterly-review" not in ids and "evening-closes" not in ids
    assert "quarterly-review" in {t["id"] for t in _build(config, date(2027, 3, 2))["todos"]}
    done = copy.deepcopy(config)
    next(i for i in done["items"] if i["id"] == "dart-key")["done"] = TODAY
    assert "dart-key" not in {t["id"] for t in _build(done)["todos"]}


def test_an_expired_exception_asks_for_a_decision_and_is_never_reverted(config):
    before = (ROOT / "config" / "baskets.yaml").read_bytes()
    assert not [t for t in _build(config)["todos"] if t["kind"] == "exception"]
    tasks = [t for t in _build(config, date(2027, 3, 20))["todos"] if t["kind"] == "exception"]
    assert len(tasks) == 2 and all(t["state"] == "overdue" and "임시 설정 재검토" in t["title"] and "되돌리는 방법" in t["detail"] for t in tasks)
    assert (ROOT / "config" / "baskets.yaml").read_bytes() == before


def test_missing_deposits_are_one_task(config):
    missing = [{"month": f"2026-{m:02d}", "due": True, "shortfall": 100_000.0} for m in (9, 10, 11)]
    task = next(t for t in _build(config, accounts=[_account(missing_deposits=missing)])["todos"] if t["id"].startswith("deposit:"))
    assert "9월, 10월, 11월" in task["title"] and "300,000원" in task["detail"]


def _trade(day, action, number=1):
    return {"id": number, "executed_at": f"{day} 10:08:00", "symbol": "A", "action": action, "quantity": 1, "price": 100.0, "reason": ""}


BOUGHT = [_trade("2026-12-01", "BUY")]


def _board(stage, relative, *, status="ready", **changes):
    row = {"symbol": "A", "name": "가", "since": "2026-12-01", "stage": stage, "relative_pct": relative, "return_pct": relative,
           "market_pct": 0.0, "room_pct": -5.0, **changes}
    return {"status": status, "holdings": {
        "basket_rebalance:h": {"as_of": "2026-12-21", "stop_pct": 25.0, "holdings": [row], "reentry": [], "issues": []}}}


def _watched(config, board, trades=BOUGHT):
    result = _build(config, accounts=[_account(trades=trades)], board=board)
    return [t for t in result["todos"] if t["id"].startswith("watch:")], result["accounts"][0]["holdings"]


def test_a_written_review_quiets_the_first_stage_only(config):
    noted = {**config, "holding_notes": [{"symbol": "A", "date": date(2026, 12, 20), "why": "업황 둔화"}]}
    watched = lambda c, *a: [t["title"] for t in _watched(c, _board(*a))[0]]
    assert watched(config, "ok", -3.0) == []
    assert "점검" in watched(config, "review", -16.0)[0]
    assert watched(noted, "review", -16.0) == []
    assert "손절 임박" in watched(noted, "warn", -21.0)[0]
    old = {**config, "holding_notes": [{"symbol": "A", "date": date(2026, 6, 1), "why": "업황 둔화"}]}
    assert watched(old, "review", -16.0)                    # 석 달이 지난 기록은 다시 쓴다


@pytest.mark.parametrize("later", [[_trade("2026-12-22", "SELL", 2)], [_trade("2026-12-22", "SELL", 2), _trade("2026-12-22", "BUY", 3)]])
def test_a_stock_sold_after_the_table_was_made_leaves_the_list(config, later):
    """점검표는 전날 종가로 만든다. 아침에 손절한 종목을 같은 날 알림이 '손절 기준 도달'이라고 하면 안 된다."""
    board = _board("stop", -26.0)
    assert len(_watched(config, board)[0]) == 1
    assert _watched(config, board, list(reversed(BOUGHT + later))) == ([], [])      # DB는 최근 매매부터 준다


def test_accounts_read_from_the_database_know_what_is_still_held(config, tmp_path, monkeypatch):
    import database.models as models
    from config.config_loader import Config
    monkeypatch.setenv("QUANT_DB_PATH", str(tmp_path / "desk.db"))
    monkeypatch.setattr(Config, "_instance", None)
    for field in ("_engine", "_ScopedSession", "_SessionFactory"):
        monkeypatch.setattr(models, field, None)
    models.init_database()
    monkeypatch.setattr("core.basket_rebalancer.BasketRebalancer._load_baskets_config", lambda: {"h": {**HOLD, "enabled": True, "name": "대형주"}})

    def add(day, action):
        with models.get_session() as session:
            session.add(models.TradeHistory(account_key="basket_rebalance:h", mode="paper", symbol="A", action=action, quantity=1, price=100,
                                            total_amount=100, executed_at=datetime.fromisoformat(f"{day}T10:08:00")))
            session.commit()

    def warned():
        return [t for t in _build(config, accounts=desk.read_accounts(today=TODAY), board=_board("stop", -26.0))["todos"] if t["id"] == "watch:A"]

    add("2026-12-01", "BUY")
    assert len(warned()) == 1
    add("2026-12-22", "SELL")
    assert warned() == []
    models._engine.dispose()


def test_an_old_table_says_which_close_it_used(config):
    assert "12월 21일" not in _watched(config, _board("warn", -21.0))[0][0]["title"]
    assert _watched(config, _board("warn", -21.0, status="stale"))[0][0]["title"] == "가: 손절 임박 (12월 21일 종가 기준 시장 대비 -21.0%)"
    kept = _board("warn", -21.0, as_of="2026-12-18")                                 # 그 종목만 시세를 못 받았다
    assert _watched(config, kept)[0][0]["title"] == "가: 손절 임박 (12월 18일 종가 기준 시장 대비 -21.0%)"


def test_an_account_measured_from_its_purchase_price_has_no_market_comparison(config):
    """시장과 비교하지 않는 계좌에는 시장 수익률이 없다. 그 때문에 할 일 전체가 사라지면 안 된다."""
    task = _watched(config, _board("review", -13.0, market_pct=None, room_pct=-8.0))[0][0]
    assert task["title"] == "가: 점검 (매수 후 -13.0%)" and task["detail"].startswith("여기서 8.0% 더 빠지면 자동으로 손절합니다.")
    assert "시장" not in task["detail"] and "KODEX" not in task["detail"]


# --- 계좌 상태 -------------------------------------------------------

def _pocket():
    return {"overlays": {"combination": "minimum", "defensive_symbol": "357870",
                         "trend_filter": {"enabled": True, "index_symbol": "KS200", "ma_days": 200, "band": 0.02, "off_scale": 0.5},
                         "drawdown_guard": {"enabled": True, "trigger": -0.10, "release": -0.05, "scale": 0.5}}}


def test_stance_says_what_would_change_it():
    held = desk.stance(HOLD, None, 0.6)
    assert held["now"] == "시장이 오르든 내리든 주식 비중 60%를 유지합니다." and "KODEX 200보다 25% 넘게 밀린 종목" in held["changes"][0]
    overlay = {"scale": 0.5, "trend_below": True, "trend_rel_to_ma": -0.15, "drawdown_active": True, "drawdown": -0.12}
    cut = desk.stance(_pocket(), overlay, 0.95, 0.25)
    assert "절반으로" in cut["now"] and "20.0% 오르면" in cut["changes"][0]            # 1.02 / 0.85
    assert "8.0% 회복하면" in cut["changes"][1] and "32%쯤" in cut["changes"][1]      # 0.95 / 0.88, 주식 25%
    assert "두 조건이 다 풀려야" in cut["changes"][2]
    full = desk.stance(_pocket(), {"scale": 1.0, "trend_below": False, "trend_rel_to_ma": 0.10, "drawdown_active": False, "drawdown": -0.02}, 0.95)
    assert "그대로 유지" in full["now"] and "10.9% 빠지면" in full["changes"][0] and "10% 빠지면" in full["changes"][1]
    assert desk.stance(_pocket(), None, 0.95)["scale"] is None


# --- 일정·설정 ------------------------------------------------------

def test_calendar_lists_closed_days_late_openings_and_events(config):
    rows = {(r["date"], r["title"]) for r in _build(config)["calendar"]}
    assert {("2026-12-25", "휴장"), ("2026-12-29", "배당락일"), ("2026-12-31", "휴장"), ("2027-01-04", "10시 개장")} <= rows
    assert all(d >= "2026-12-22" for d, _ in rows) and [r["date"] for r in _build(config)["calendar"]] == sorted(r["date"] for r in _build(config)["calendar"])


def test_register_documents_exist(config):
    for entry in config["research"]:
        if entry.get("doc"):
            assert (ROOT / entry["doc"]).is_file(), entry["doc"]


@pytest.mark.parametrize("change", [
    lambda c: c.update(version=2), lambda c: c.update(soon_days=0),
    lambda c: c["items"][0].update(kind="etc"), lambda c: c["items"].append(dict(c["items"][0])),
    lambda c: c["items"][0].update(due=date(2020, 1, 1)),
    lambda c: next(i for i in c["items"] if i["kind"] == "exception").pop("revert"),
    lambda c: c["research"][0].update(status="maybe"), lambda c: c["research"][0].pop("decided"),
    lambda c: c.update(holding_notes=[{"symbol": "A", "date": "2026-12-22"}]),
])
def test_broken_registers_are_refused(config, change):
    broken = copy.deepcopy(config)
    change(broken)
    with pytest.raises((ValueError, KeyError)):
        desk.validate_config(broken)


def test_order_code_never_reads_the_desk():
    for name in ("core/basket_rebalancer.py", "core/order_executor.py", "core/basket_risk.py", "core/risk_overlays.py"):
        imported = {node.module or "" for node in ast.walk(ast.parse((ROOT / name).read_text(encoding="utf-8"))) if isinstance(node, ast.ImportFrom)}
        assert not imported & {"core.operations_desk", "core.holding_watch"}, name
