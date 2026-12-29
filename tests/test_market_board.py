"""오늘의 시장: 미래 값을 쓰지 않고, 빠진 자료를 숨기지 않으며, 주문과 이어지지 않는다."""
import copy
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from core import market_board as mb
from core.allocation_sim import TREND_LOOKBACKS, trend_scores

ROOT = Path(__file__).resolve().parents[1]
HOLIDAYS = {"2026-12-25", "2026-12-31"}
NOW = datetime(2026, 12, 22, 10, 9, tzinfo=mb.KST)
INDEX = pd.DatetimeIndex([d for d in pd.bdate_range("2025-01-02", "2026-12-22") if d.date().isoformat() not in HOLIDAYS])
CONFIG = {
    "version": 1, "history_calendar_days": 1000, "styles_since": "2026-12-22",
    "assets": [{"symbol": "069500", "name": "국내 대형주", "etf": "KODEX 200", "role": "index"},
               {"symbol": "148070", "name": "국고채", "etf": "국고채 ETF"},
               {"symbol": "357870", "name": "CD 금리", "etf": "CD ETF", "role": "cash"}],
    "themes": [{"symbol": f"T{i}", "name": f"테마{i}", "etf": f"테마 ETF {i}"} for i in range(4)],
    "background": [{"series": "DGS10", "name": "미국 10년 금리", "unit": "%"}],
    "speculation": {"up": ["UP1", "UP2"], "down": ["DN1", "DN2"]},
    "styles": [
        {"key": "hold", "name": "지수", "about": "보유", "kind": "hold", "weights": {"069500": 1.0}},
        {"key": "trend", "name": "추세", "about": "추세", "kind": "trend", "risk": ["069500", "148070"], "cash": "357870"},
        {"key": "chase", "name": "추격", "about": "추격", "kind": "momentum", "pool": "themes", "lookback_days": 21,
         "pick": "top", "count": 2, "cash": "357870"},
    ],
}
STEPS = {"069500": 0.001, "148070": 0.0002, "357870": 0.0001, "T0": 0.004, "T1": 0.002, "T2": -0.001, "T3": -0.003}


def frame(step, index=INDEX, start=100.0):
    close = start * (1 + step) ** np.arange(len(index))
    return pd.DataFrame({"close": close, "volume": 1e6}, index=index)


def frames():
    return {s: frame(step) for s, step in STEPS.items()}


FLOWS = [{"date": d, "foreign": f, "institution": 10.0, "individual": 20.0} for d, f in zip(
    ("2026-12-21", "2026-12-18", "2026-12-17", "2026-12-16", "2026-12-15", "2026-12-14"), (-50.0, -40.0, -30.0, 5.0, -10.0, 7.0))]
FUNDS = {"deposit": [(f"2026-11-{30 - i:02d}", 80.0 - i) for i in range(25)], "credit": [(f"2026-11-{30 - i:02d}", 20.0 + i / 10) for i in range(25)]}
SIZES = {s: {"size_eok": 1000.0, "price": 100.0, "shares": 1_000_000} for s in [*STEPS, "UP1", "UP2", "DN1", "DN2"]}
RATES = {"DGS10": [(f"2026-12-{18 - i:02d}", 5.0 - i / 10) for i in range(17)] + [("2026-11-30", 4.0)] * 6}


def build(prices=None, *, now=NOW, config=CONFIG, **extra):
    given = {"flows": FLOWS, "funds": FUNDS, "sizes": SIZES, "background": RATES, **extra}
    return mb.build_market_board(config, prices if prices is not None else frames(), now=now, holidays=HOLIDAYS, **given)


# --- 설정 -------------------------------------------------------------------

def test_shipped_config_is_valid_and_styles_use_listed_symbols():
    config = mb.load_board_config()
    known = {str(r["symbol"]) for r in [*config["assets"], *config["themes"]]}
    assert len(config["themes"]) >= 30 and {s["key"] for s in config["styles"]} >= {"trend", "theme_chase", "all_weather"}
    assert all(set(map(str, s.get("weights", {}))) <= known for s in config["styles"])
    assert len(config["speculation"]["up"]) == len(config["speculation"]["down"]) == 5


@pytest.mark.parametrize("change", [
    lambda c: c.update(version=2),
    lambda c: c.update(themes=[]),
    lambda c: c["themes"][0].update(symbol="069500"),
    lambda c: c["assets"][2].pop("role"),
    lambda c: c.update(history_calendar_days=100),
    lambda c: c.update(styles_since="언젠가"),
    lambda c: c.update(speculation={"up": ["A"], "down": ["A"]}),
    lambda c: c.update(background=[{"series": "DGS10"}]),
    lambda c: c["styles"][0].update(weights={"069500": 0.9}),
    lambda c: c["styles"][0].update(weights={"999999": 1.0}),
    lambda c: c["styles"][1].update(cash="999999"),
    lambda c: c["styles"][2].update(count=0),
    lambda c: c["styles"][2].update(kind="magic"),
    lambda c: c["styles"][1].update(key="hold"),
])
def test_broken_config_is_rejected(change):
    config = copy.deepcopy(CONFIG)
    change(config)
    with pytest.raises(ValueError):
        mb.validate_config(config)


# --- 날짜 -------------------------------------------------------------------

@pytest.mark.parametrize("moment, expected", [
    ("2026-12-22T10:09", "2026-12-21"),
    ("2026-12-22T15:59", "2026-12-21"),
    ("2026-12-22T16:00", "2026-12-22"),
    ("2026-12-25T18:00", "2026-12-24"),        # 성탄절
    ("2026-12-26T09:00", "2026-12-24"),        # 토요일
])
def test_only_finished_sessions_are_used(moment, expected):
    now = datetime.fromisoformat(moment).replace(tzinfo=mb.KST)
    assert mb.finished_session(now, HOLIDAYS) == expected


def test_todays_unfinished_bar_is_ignored():
    prices = frames()
    prices["069500"].loc[pd.Timestamp("2026-12-22"), "close"] = 1.0
    board = build(prices)
    assert board["as_of"] == "2026-12-21" and board["assets"][0]["returns"]["week"] > 0


# --- 흐름 계산 ---------------------------------------------------------------

def test_returns_cover_exact_session_counts_and_short_history_stays_empty():
    row = mb.describe_series(CONFIG["assets"][0], frame(0.01, INDEX[-64:]), INDEX[-1].date().isoformat(), {"quarter": 0.0})
    assert row["returns"]["week"] == round((1.01 ** 5 - 1) * 100, 1)
    assert row["returns"]["quarter"] == round((1.01 ** 63 - 1) * 100, 1)
    assert row["returns"]["half"] is None and row["trend"] == [True, None, None] and row["trend_score"] == 1.0
    assert row["above_200d"] is None and row["status"] == "ready"
    json.dumps(row)


def test_missing_theme_is_reported_instead_of_dropped():
    prices = frames()
    prices["T1"] = prices["T1"].iloc[:-3]
    del prices["T2"]
    board = build(prices)
    state = {t["symbol"]: t["status"] for t in board["themes"]}
    assert state == {"T0": "ready", "T1": "stale", "T2": "unavailable", "T3": "ready"}
    assert board["status"] == "partial" and any("테마 ETF 2" in issue for issue in board["issues"])


def test_theme_states_and_overheating():
    def row(month, quarter, activity=1.0):
        return {"returns": {"month": month, "quarter": quarter}, "activity": activity}
    assert [mb.theme_state(row(*v)) for v in ((5, 5), (5, -5), (-5, 5), (-5, -5), (None, 1))] == ["상승", "반등", "조정", "하락", None]
    assert mb.is_hot(row(26, 0)) and mb.is_hot(row(0, 41)) and mb.is_hot(row(16, 0, 2.1))
    assert not mb.is_hot(row(16, 0)) and not mb.is_hot(row(None, None))


def test_average_lines_show_distance_from_each_line():
    lines = mb.average_lines(pd.Series([100.0] * 60 + [110.0] * 20))
    assert [(l["days"], l["level"], l["distance_pct"]) for l in lines] == [(20, 110.0, 0.0), (60, 103.3, 6.5)]


# --- 투자 방식 비교 ------------------------------------------------------------

def targets(prices, style):
    symbols = list(STEPS)
    table, listed = mb._matrix(prices, symbols, INDEX)
    return symbols, table, mb.style_targets(style, table, listed, symbols, INDEX, 260, ["T0", "T1", "T2", "T3"])


def test_monthly_picks_never_see_the_day_they_trade_on():
    prices = frames()
    start = next(i for i in mb._month_starts(INDEX, 260) if i > 260)
    symbols, _, before = targets(prices, CONFIG["styles"][2])
    assert {s for s, w in zip(symbols, before[start]) if w} == {"T0", "T1"}
    prices["T3"].iloc[start:, 0] *= 100                       # 고르는 날 당일부터 폭등
    _, _, after = targets(prices, CONFIG["styles"][2])
    assert (before[start] == after[start]).all()
    following = next(i for i in mb._month_starts(INDEX, 260) if i > start)
    assert after[following][symbols.index("T3")] == 0.5       # 다음 달에는 반영된다


def test_trend_style_uses_the_same_rule_as_the_backtest():
    symbols, table, weights = targets(frames(), CONFIG["styles"][1])
    risk, cash = [symbols.index("069500"), symbols.index("148070")], symbols.index("357870")
    score = trend_scores(table[:260, risk], table[:260, cash], TREND_LOOKBACKS)[0]
    assert np.allclose(weights[260][risk], score / 2) and np.allclose(weights.sum(axis=1)[260:], 1.0)


def test_track_record_starts_at_registration_and_survives_the_one_year_window():
    fresh = build(now=datetime(2026, 12, 22, 17, tzinfo=mb.KST))["styles"][0]
    assert fresh["since"] is None and fresh["since_sessions"] == 0         # 등록한 날은 출발점일 뿐이다
    old = copy.deepcopy(CONFIG)
    old["styles_since"] = INDEX[100].date().isoformat()                     # 1년보다 먼저 등록했다면
    row = build(config=old)["styles"][0]
    held = INDEX.get_loc(pd.Timestamp("2026-12-21")) - 100
    assert row["since_sessions"] == held and abs(row["since"] - (1.001 ** held - 1) * 100) < 0.5
    old["styles_since"] = "2024-06-03"                                      # 받아 온 가격보다 앞이면 셈하지 않는다
    assert build(config=old)["styles"][0]["since"] is None


def test_editing_rules_without_a_new_start_date_is_flagged(tmp_path):
    mb.save_market_board(build(), tmp_path)
    changed = copy.deepcopy(CONFIG)
    assert not mb._rules_changed(changed, tmp_path)
    changed["styles"][0]["about"] = "설명만 고침"
    assert not mb._rules_changed(changed, tmp_path)
    changed["styles"][2]["lookback_days"] = 42
    assert mb._rules_changed(changed, tmp_path)
    changed["styles_since"] = "2027-01-04"
    assert not mb._rules_changed(changed, tmp_path)
    assert not mb._rules_changed(CONFIG, tmp_path / "없음")


# --- 돈의 움직임 ----------------------------------------------------------------

def test_flows_count_the_remainder_as_corporate_buying_and_the_streak():
    result = mb.summarize_flows(FLOWS)
    assert result["days"][0]["corporate"] == 20.0 and result["foreign_streak"] == -3
    assert result["sum_5d"] == {"foreign": -125.0, "institution": 50.0, "individual": 100.0, "corporate": -25.0}
    assert "sum_20d" not in result and mb.summarize_flows([])["status"] == "unavailable"


def test_flow_history_stops_at_the_first_gap():
    def row(day, foreign):
        return {"date": f"{day} 00:00:00", "foreignStraightPurchasePrice": foreign, "institutionStraightPurchasePrice": 1e8, "individualStraightPurchasePrice": 1e8}
    payload = {"data": [row("2026-12-22", 9e10), row("2026-12-21", -5e10), row("2026-12-18", 2e10), row("2026-12-16", 1e10)]}
    days = mb.fetch_flows(["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"], get=lambda _url: payload)
    assert [(d["date"], d["foreign"]) for d in days] == [("2026-12-21", -500), ("2026-12-18", 200)]
    assert mb.fetch_flows(["2026-12-21"], get=lambda _url: {"error": "차단"}) == []


def test_deposits_and_credit_need_both_series():
    def post(_url, body):
        value = 85_300_000 if body["dmSearch"]["OBJ_NM"] == mb.FUNDS["deposit"] else 25_800_000
        return {"ds1": [{"TMPV1": "20261217", "TMPV2": value - 1_000_000}, {"TMPV1": "20261218", "TMPV2": value}]}
    rows = mb.fetch_funds("2026-12-21", post=post)
    assert rows["deposit"][0] == ("2026-12-18", 85.3)
    assert mb.summarize_funds(rows)["credit"] == {"value": 25.8, "high": 25.8, "change_20d": None}
    assert mb.fetch_funds("2026-12-21", post=lambda *_: {"ds1": []}) is None and mb.summarize_funds(None)["status"] == "unavailable"


def test_etf_money_counts_new_shares_not_price_gains(tmp_path):
    listing = {"result": {"etfItemList": [{"itemcode": "A", "nowVal": 200, "marketSum": 1000}, {"itemcode": "B", "nowVal": 0, "marketSum": 5}]}}
    sizes = mb.fetch_etf_sizes({"A", "B"}, get=lambda _url: listing)
    assert sizes == {"A": {"size_eok": 1000.0, "price": 200.0, "shares": 500_000_000}}
    past = {"week": {"A": {"shares": 450_000_000, "price": 100.0}}}
    assert mb.etf_money(sizes, past) == {"A": {"week": 100.0}}              # 값이 두 배가 된 몫은 빠진다
    assert mb.fetch_etf_sizes({"A"}, get=lambda _url: {}) == {}

    sessions = [d.date().isoformat() for d in INDEX[-30:-1]]
    folder = tmp_path / "history"
    folder.mkdir()
    (folder / f"{sessions[-6]}.json").write_text(json.dumps({"etf_sizes": past["week"]}), encoding="utf-8")
    assert mb.read_past_sizes(tmp_path, sessions) == past


def test_speculation_waits_for_a_month_of_records():
    bets = CONFIG["speculation"]
    assert mb.speculation(bets, SIZES, None) == {"status": "collecting", "up": None, "down": None}
    past = {s: {"shares": 1_000_000} for s in ("UP1", "UP2", "DN1", "DN2")}
    past["UP1"] = {"shares": 800_000}
    assert mb.speculation(bets, SIZES, past) == {"status": "ready", "up": 25.0, "down": 0.0, "score": 25.0}
    del past["DN2"]
    assert mb.speculation(bets, SIZES, past)["status"] == "collecting"
    assert mb.speculation(bets, {}, None)["status"] == "unavailable"


def test_background_series_skip_holidays_and_show_monthly_change():
    text = "observation_date,DGS10\n2026-12-16,4.9\n2026-12-17,.\n2026-12-18,\n"
    assert mb.fetch_background(["DGS10"], "2026-12-21", get=lambda _name: text) == {"DGS10": [("2026-12-16", 4.9)]}
    assert mb.fetch_background(["DGS10"], "2026-12-21", get=lambda _name: "<html>") == {}
    row = mb.summarize_background(CONFIG["background"], RATES)[0]
    assert row["value"] == 5.0 and row["change_month"] == 1.0 and row["as_of"] == "2026-12-18"


# --- 저장과 읽기 ------------------------------------------------------------------

def test_complete_board_is_ready_and_strictly_json(tmp_path):
    board = build()
    assert board["status"] == "ready" and board["research_only"] is True and not board["issues"]
    assert board["market"]["breadth"] == {"total": 4, "above_200d": 2}
    assert any("테마0" in line for line in board["headline"]) and len(board["headline"]) == 5
    target = mb.save_market_board(board, tmp_path)
    assert json.loads(target.read_text(encoding="utf-8")) == json.loads(json.dumps(board, allow_nan=False))
    assert (tmp_path / "history" / "2026-12-21.json").is_file() and not list(tmp_path.glob(".*.tmp"))


def test_missing_reference_prices_make_the_board_unavailable():
    prices = frames()
    prices["069500"] = prices["069500"].iloc[:-2]
    board = build(prices)
    assert board["status"] == "unavailable" and "themes" not in board and board["issues"]


def test_headline_does_not_name_a_winner_when_every_theme_fell():
    falling = {s: frame(-0.002 if s.startswith("T") else step) for s, step in STEPS.items()}
    line = build(falling)["headline"][-1]
    assert "모두 석 달 전보다 빠졌습니다" in line and "오른 테마는 하나도 없습니다" in line and "테마0" not in line


def test_missing_side_data_is_named():
    board = build(flows=[], funds=None, sizes={}, background={})
    assert board["status"] == "partial" and len(board["issues"]) == 4
    assert len(board["headline"]) == 3


def test_reader_reports_age_damage_and_absence(tmp_path):
    assert mb.read_market_board(tmp_path / "없음.json")["status"] == "not_started"
    path = mb.save_market_board(build(), tmp_path)
    assert mb.read_market_board(path, now=NOW)["status"] == "ready"
    assert mb.read_market_board(path, now=datetime(2026, 12, 22, 23, tzinfo=mb.KST))["status"] == "ready"
    assert mb.read_market_board(path, now=datetime(2026, 12, 23, 9, tzinfo=mb.KST))["status"] == "stale"
    path.write_text(path.read_text(encoding="utf-8").replace('"research_only":true', '"research_only":false'), encoding="utf-8")
    assert mb.read_market_board(path, now=NOW)["status"] == "unavailable"
    path.write_text("{", encoding="utf-8")
    assert mb.read_market_board(path, now=NOW)["status"] == "unavailable"


def test_trades_are_read_only_and_a_missing_database_is_not_created(tmp_path):
    import sqlite3
    with pytest.raises(FileNotFoundError):
        mb.read_trades(tmp_path / "없음.db")
    assert not list(tmp_path.iterdir())
    path = tmp_path / "trades.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trade_history (id INTEGER, executed_at TEXT, symbol TEXT, action TEXT, quantity INTEGER, price REAL, reason TEXT, account_key TEXT, mode TEXT)")
        db.executemany("INSERT INTO trade_history VALUES (?,?,?,?,?,?,?,?,?)", [
            (1, "2026-12-01 10:07:00", "069500", "BUY", 1, 100.0, "이유", "basket_rebalance:kr_pocket", "paper"),
            (2, "2026-12-01 10:07:00", "069500", "BUY", 1, 100.0, "이유", "basket_rebalance:kr_pocket@archived-1", "paper"),
            (3, "2026-12-01 10:07:00", "069500", "BUY", 1, 100.0, "이유", "basket_rebalance:kr_pocket", "live"),
            (4, "2026-12-01 10:07:00", "069500", "BUY", 1, 100.0, "이유", "scalping", "paper")])
    db.close()
    assert [t["id"] for t in mb.read_trades(path)] == [1]


def test_collection_joins_every_source_without_network(tmp_path):
    class Collector:
        def fetch_korean_stock(self, symbol, start, end):
            assert end == "2026-12-21"
            if symbol == "T3":
                raise RuntimeError("https://비밀주소")
            return frame(STEPS.get(symbol, 0.0)).reset_index(names="date")

    flows = {"data": [{"date": f"{d['date']} 00:00:00", "foreignStraightPurchasePrice": d["foreign"] * 1e8,
                       "institutionStraightPurchasePrice": 1e9, "individualStraightPurchasePrice": 1e9} for d in FLOWS]}
    listing = {"result": {"etfItemList": [{"itemcode": s, "nowVal": 100, "marketSum": 10} for s in SIZES]}}
    board = mb.collect_market_board(
        copy.deepcopy(CONFIG), now=NOW, collector=Collector(), flow_get=lambda _url: flows, funds_post=lambda *_: {"ds1": []},
        size_get=lambda _url: listing, background_get=lambda name: f"d,{name}\n2026-12-18,4.98\n", db_path=tmp_path / "없음.db", directory=tmp_path)
    assert board["flows"]["days"][0]["foreign"] == -50 and board["background"][0]["value"] == 4.98
    assert set(board["etf_sizes"]) == set(SIZES) and board["speculation"]["status"] == "collecting"
    assert "비밀주소" not in json.dumps(board, ensure_ascii=False)
    assert {"T3 가격 조회 실패(RuntimeError)", "매매 기록을 읽지 못했습니다(FileNotFoundError)", "예탁금과 신용융자 잔고를 받지 못했습니다"} <= set(board["issues"])


def test_share_counts_saved_earlier_that_day_survive_a_failed_request(tmp_path):
    """지난 날짜의 주식 수는 다시 받을 수 없다. 저녁 조회가 실패해도 낮에 저장한 값은 남아야 한다."""
    class Collector:
        def fetch_korean_stock(self, symbol, start, end):
            return frame(STEPS.get(symbol, 0.0)).reset_index(names="date")

    def collect(**sizes):
        listing = {"result": {"etfItemList": [{"itemcode": s, "nowVal": 100, "marketSum": size} for s, size in sizes.items()]}}
        return mb.collect_market_board(
            copy.deepcopy(CONFIG), now=NOW, collector=Collector(), flow_get=lambda _url: {}, funds_post=lambda *_: {"ds1": []},
            size_get=lambda _url: listing, background_get=lambda _name: "", db_path=tmp_path / "없음.db", directory=tmp_path)

    first = collect(**dict.fromkeys(SIZES, 10))
    mb.save_market_board(first, tmp_path)
    failed = collect()
    assert failed["etf_sizes"] == first["etf_sizes"] and "ETF 순자산을 받지 못했습니다" not in failed["issues"]
    mb.save_market_board(collect(UP1=20), tmp_path)                        # 한 종목만 새로 받았다
    saved = mb.read_sizes(tmp_path, "2026-12-21")
    assert set(saved) == set(SIZES) and saved["UP1"]["size_eok"] == 20 and saved["UP2"] == first["etf_sizes"]["UP2"]


def test_a_holding_without_a_price_keeps_its_last_check(tmp_path, monkeypatch):
    """보유 종목 하나의 시세나 매매 기록을 한 번 못 읽었다고 손절 경고까지 지우면 안 된다."""
    key, db = "basket_rebalance:kr_diversified_hold", tmp_path / "ledger.db"
    with closing(sqlite3.connect(db)) as ledger:
        ledger.execute("CREATE TABLE trade_history(id INTEGER PRIMARY KEY, mode TEXT, executed_at TEXT, symbol TEXT, "
                       "action TEXT, quantity INTEGER, price REAL, reason TEXT, account_key TEXT)")
        ledger.executemany("INSERT INTO trade_history(mode, executed_at, symbol, action, quantity, price, account_key) VALUES('paper',?,?,'BUY',1,?,?)",
                           [("2026-12-01 10:08:00", "005930", 130.0, key), ("2026-12-01 10:08:00", "035420", 100.0, key)])
        ledger.commit()

    def collect(day, *broken, db_path=db):
        def fetch(symbol, start, end):
            if symbol in broken:
                raise ConnectionError("down")
            return frame(STEPS.get(symbol, 0.0)).loc[:end].reset_index(names="date")

        board = mb.collect_market_board(
            copy.deepcopy(CONFIG), now=NOW.replace(day=day), collector=SimpleNamespace(fetch_korean_stock=fetch), flow_get=lambda _url: {},
            funds_post=lambda *_: {"ds1": []}, size_get=lambda _url: {}, background_get=lambda _name: "", db_path=db_path, directory=tmp_path)
        mb.save_market_board(board, tmp_path)
        return {row["symbol"]: (row["stage"], row.get("as_of")) for row in board["holdings"][key]["holdings"]}

    assert collect(22) == {"005930": ("warn", None), "035420": ("ok", None)}
    assert collect(23, "005930") == {"005930": ("warn", "2026-12-21"), "035420": ("ok", None)}
    assert collect(23, "005930") == {"005930": ("warn", "2026-12-21"), "035420": ("ok", None)}      # 다시 못 받아도 처음 날짜 그대로다
    assert collect(23, db_path=tmp_path / "없음.db") == {"005930": ("warn", "2026-12-21"), "035420": ("ok", "2026-12-22")}
    assert collect(23) == {"005930": ("warn", None), "035420": ("ok", None)}
    with closing(sqlite3.connect(db)) as ledger:
        ledger.execute("INSERT INTO trade_history(mode, executed_at, symbol, action, quantity, price, account_key) VALUES('paper','2026-12-23 10:08:00','005930','SELL',1,100,?)", (key,))
        ledger.commit()
    assert collect(23, "005930") == {"035420": ("ok", None)}                # 판 종목은 남기지 않는다


def test_a_failed_collection_keeps_the_last_usable_board(tmp_path, monkeypatch, capsys):
    """KODEX 200 시세를 한 번 못 받았다고 화면을 비우면 손절 경고까지 사라진다."""
    from tools import market_board as tool

    monkeypatch.setenv("QUANT_MARKET_BOARD_DIR", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["market_board.py"])
    broken = frames()
    del broken["069500"]
    monkeypatch.setattr(mb, "collect_market_board", lambda: build(broken))
    assert tool.main() == 1 and mb.read_market_board()["status"] == "unavailable"      # 남길 자료가 없으면 실패를 그대로 적는다
    saved = mb.save_market_board(build()).read_bytes()
    assert tool.main() == 1 and (tmp_path / "latest.json").read_bytes() == saved
    assert "앞서 저장한 자료를 그대로 둡니다" in capsys.readouterr().out


def test_summary_survives_a_style_whose_etf_has_no_price():
    prices = frames()
    del prices["148070"]
    board = build(prices)
    assert board["status"] == "partial" and [s["status"] for s in board["styles"]] == ["ready", "unavailable", "ready"]
    assert "투자 방식 2가지" in mb.summary_lines(board)[-1]


def test_order_code_never_reads_the_board():
    for name in ("core/basket_rebalancer.py", "core/order_executor.py", "core/risk_overlays.py", "core/integer_allocation.py"):
        assert "core.market_board" not in (ROOT / name).read_text(encoding="utf-8")
