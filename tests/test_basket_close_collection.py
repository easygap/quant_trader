"""Forward close observations without orders or operating NAV rewrites."""
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from core.basket_close import collect_basket_closes, finalize_basket_closes, DIRECT_CLOSE_METHOD


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    import database.models as models
    from config.config_loader import Config
    monkeypatch.setenv("QUANT_DB_PATH", str(tmp_path / "close.db"))
    monkeypatch.setenv("QUANT_RUNTIME_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setattr(Config, "_instance", None)
    monkeypatch.setattr("core.basket_close.RETRY_PAUSE", 0)
    for name in ("_engine", "_ScopedSession", "_SessionFactory"):
        monkeypatch.setattr(models, name, None)
    models.init_database()
    monkeypatch.setattr("core.basket_rebalancer.BasketRebalancer._load_baskets_config", lambda: {
        "test": {"enabled": True, "initial_capital": 1000}, "off": {"enabled": False, "initial_capital": 1000},
    })
    monkeypatch.setattr("socket.socket.connect", lambda *a, **k: pytest.fail("no network in close tests"))
    monkeypatch.setattr("core.order_executor.OrderExecutor.execute_buy", lambda *a, **k: pytest.fail("no orders"))
    monkeypatch.setattr("core.order_executor.OrderExecutor.execute_buy_quantity", lambda *a, **k: pytest.fail("no orders"))
    monkeypatch.setattr("core.order_executor.OrderExecutor.execute_sell", lambda *a, **k: pytest.fail("no orders"))
    with models.get_session() as session:
        session.add(models.TradeHistory(account_key="basket_rebalance:test", mode="paper", symbol="005930", action="BUY",
                                        price=100, quantity=5, total_amount=500, commission=1, tax=0,
                                        executed_at=datetime(2026, 10, 13, 10)))
        session.add(models.Position(account_key="basket_rebalance:test", mode="paper", symbol="005930", quantity=5,
                                    avg_price=100, total_invested=500))
        session.commit()
    yield models
    if models._engine:
        models._engine.dispose()


def prices(value=110, wrong_day=None):
    return SimpleNamespace(fetch_korean_stock=lambda symbol, start, end: pd.DataFrame({"date": [wrong_day or start], "close": [value]}),
                           get_last_source_info=lambda: {"source": "fixture"})


def _by_day(table, calls=None):
    def fetch(symbol, start, end):
        if calls is not None:
            calls.append(start)
        return pd.DataFrame({"date": [start], "close": [table[start]]}) if start in table else pd.DataFrame()
    return lambda: SimpleNamespace(fetch_korean_stock=fetch, get_last_source_info=lambda: {"source": "fixture"})


@pytest.mark.parametrize("hour", [8, 10, 15])
def test_intraday_only_reads_missing_coverage_without_orm_or_prices(ledger, monkeypatch, hour):
    from config.config_loader import Config
    database = Path(Config.get().database["sqlite_path"])
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    monkeypatch.setattr("database.models.get_session", lambda: pytest.fail("no ORM access before settlement"))
    result = collect_basket_closes(Config.get(), now=datetime(2026, 10, 13, hour, 30),
                                    collector_factory=lambda: pytest.fail("no provider before settlement"))
    assert result["status"] == "previous_close_missing" and result["rows_saved"] == 0
    assert result["last_completed_session"] == "2026-10-12"
    assert result["coverage"]["missing"] == 1
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_weekend_reports_friday_gap_and_detects_existing_close_read_only(ledger, monkeypatch):
    from config.config_loader import Config
    from database.repositories import append_portfolio_valuation
    now = datetime(2026, 10, 17, 8, 30)
    result = collect_basket_closes(now=now, collector_factory=lambda: pytest.fail("no holiday prices"))
    assert result["status"] == "previous_close_missing"
    assert result["expected_session"] == "2026-10-16"
    append_portfolio_valuation(account_key="basket_rebalance:test", mode="paper", day="2026-10-16",
        measured_at=datetime(2026, 10, 16, 15, 30), total_value=1049, cash=499, cumulative_return=0,
        daily_return=0, mdd=0, context={"valuation_kind": "close"})
    database = Path(Config.get().database["sqlite_path"])
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    monkeypatch.setattr("database.models.get_session", lambda: pytest.fail("coverage must not initialize ORM"))
    result = collect_basket_closes(now=now, collector_factory=lambda: pytest.fail("no holiday prices"))
    assert result["status"] == "awaiting_close" and result["coverage"]["present"] == 1
    assert result["coverage"]["verification"] == "presence_only"
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_missing_schema_is_reported_without_migration(tmp_path, monkeypatch):
    from config.config_loader import Config
    database = tmp_path / "old.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sentinel (id INTEGER)")
    monkeypatch.setenv("QUANT_DB_PATH", str(database))
    monkeypatch.setattr(Config, "_instance", None)
    monkeypatch.setattr("core.basket_rebalancer.BasketRebalancer._load_baskets_config", lambda: {"test": {"enabled": True}})
    before = database.read_bytes()
    result = collect_basket_closes(now=datetime(2026, 10, 13, 8, 30))
    assert result["status"] == "previous_close_missing"
    assert result["coverage"]["reason"] == "close_schema_missing"
    assert database.read_bytes() == before


def test_first_direct_close_requires_no_intraday_seed_and_preserves_operating_ledger(ledger):
    from database.repositories import get_portfolio_valuations
    result = collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=prices)
    assert result["status"] == "completed" and result["rows_saved"] == 1
    close = get_portfolio_valuations("basket_rebalance:test", kind="close")[0]
    assert close["cash"] == 499 and close["total_value"] == 1049
    assert close["cumulative_return"] == 0 and close["context"]["first_close_in_series"]
    assert close["daily_return"] is None and close["context"]["daily_return_available"] is False
    assert close["context"]["return_method"] == DIRECT_CLOSE_METHOD
    assert close["context"]["baseline_valuation_id"] is None
    with ledger.get_session() as session:
        assert session.query(ledger.PortfolioSnapshot).count() == 0
        assert session.query(ledger.TradeHistory).count() == 1
        assert session.query(ledger.CashFlow).count() == 0
        assert session.query(ledger.Position).one().quantity == 5
    again = collect_basket_closes(now=datetime(2026, 10, 13, 17), collector_factory=prices)
    assert again["rows_saved"] == 0 and again["baskets"][0]["status"] == "already_recorded"


@pytest.mark.parametrize(("first_day", "next_day", "seen", "next_price", "expected_daily"), [
    ("2026-11-19", "2026-11-23", "2026-11-25", 120, None),  # 금요일 종가를 끝내 못 받아 사흘 뒤에야 월요일 종가를 적었다
    ("2026-11-20", "2026-11-23", "2026-11-23", 120, (1099 / 1049 - 1) * 100),
    ("2026-12-24", "2026-12-28", "2026-12-28", 110, 0.0),  # Christmas and the weekend
])
def test_daily_return_requires_adjacent_krx_closes(ledger, first_day, next_day, seen, next_price, expected_daily):
    from database.repositories import get_portfolio_valuations
    key = "basket_rebalance:test"
    for day, at, price in [(first_day, first_day, 110), (next_day, seen, next_price)]:
        result = collect_basket_closes(now=datetime.fromisoformat(at + "T17:00"), collector_factory=_by_day({day: price}))
        assert result["rows_saved"] == 1
    close = get_portfolio_valuations(key, day=next_day, kind="close")[0]
    assert close["total_value"] == 499 + 5 * next_price
    assert close["cumulative_return"] == pytest.approx((close["total_value"] / 1049 - 1) * 100)
    with ledger.get_session() as session:
        stored = session.get(ledger.PortfolioValuation, close["id"])
        assert stored.daily_return == close["daily_return"]
        assert json.loads(stored.detail)["daily_return_available"] is (expected_daily is not None)
    if expected_daily is None:
        assert close["daily_return"] is None
    else:
        assert close["daily_return"] == pytest.approx(expected_daily)
    assert close["context"]["daily_return_available"] is (expected_daily is not None)


@pytest.mark.parametrize("linked", [False, True])
def test_later_recovery_does_not_change_a_legacy_close_return(ledger, linked):
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations
    key = "basket_rebalance:test"
    for day, seen in ((19, 19), (23, 25)):         # 20일 시세는 끝내 받지 못했다
        source = _by_day({f"2026-11-{day}": 110})
        assert collect_basket_closes(now=datetime(2026, 11, seen, 17), collector_factory=source)["rows_saved"] == 1
    # Reproduce the original source format on this fixture's isolated database.
    with ledger.get_session() as session:
        row = session.query(ledger.PortfolioValuation).order_by(ledger.PortfolioValuation.id.desc()).first()
        context = json.loads(row.detail)
        context["daily_return_available"] = True
        if linked:
            context.pop("first_close_in_series")
            context.update(return_method="linked_measurements_start_period_flows", baseline_measured_at="2026-11-23T10:00:00")
        row.daily_return, row.detail = -3.0, json.dumps(context)
        session.commit()
        original = (row.daily_return, row.detail, row.fingerprint, row.recorded_at)
        row_id = row.id

    append_portfolio_valuation(account_key=key, mode="paper", day="2026-11-20", measured_at=datetime(2026, 11, 20, 15, 30),
        total_value=1049, cash=499, cumulative_return=0, daily_return=0, mdd=0, context={"valuation_kind": "close"})
    for day in (None, "2026-11-23"):
        close = next(r for r in get_portfolio_valuations(key, kind="close", day=day) if r["id"] == row_id)
        assert close["daily_return"] is None and close["context"]["daily_return_available"] is False
        assert close["total_value"] == 1049 and close["cumulative_return"] == 0
    with ledger.get_session() as session:
        row = session.get(ledger.PortfolioValuation, row_id)
        assert (row.daily_return, row.detail, row.fingerprint, row.recorded_at) == original


def test_both_writers_share_real_os_lock_and_leave_no_duplicate(ledger):
    from core.basket_close import _close_lock
    from database.repositories import get_portfolio_valuations
    with _close_lock() as acquired:
        assert acquired
        result = collect_basket_closes(now=datetime(2026, 10, 13, 16, 30),
                                      collector_factory=lambda: pytest.fail("locked collector must not price"))
        assert result["status"] == "busy" and result["rows_saved"] == 0
        assert finalize_basket_closes(SimpleNamespace(), datetime(2026, 10, 13, 16, 30)) == []
    assert get_portfolio_valuations("basket_rebalance:test", kind="close") == []
    assert collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=prices)["rows_saved"] == 1


@pytest.mark.parametrize("bad", ["null_cost", "fractional_quantity", "future_flow"])
def test_incomplete_cost_or_invalid_ledger_fails_before_price_fetch(ledger, bad):
    from database.repositories import get_portfolio_valuations
    with ledger.get_session() as session:
        if bad == "null_cost":
            session.query(ledger.TradeHistory).one().commission = None
        elif bad == "fractional_quantity":
            session.query(ledger.Position).one().quantity = 5.5
        else:
            session.add(ledger.CashFlow(account_key="basket_rebalance:test", mode="paper", amount=100,
                                        occurred_at=datetime(2026, 10, 14, 10)))
        session.commit()
    provider = prices()
    provider.fetch_korean_stock = lambda *a: pytest.fail("invalid ledger must not price")
    result = collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=lambda: provider)
    assert result["status"] == "unavailable" and result["rows_saved"] == 0
    assert get_portfolio_valuations("basket_rebalance:test", kind="close") == []


def test_after_close_trade_and_deposit_are_excluded_from_close_cutoff(ledger):
    from database.repositories import get_portfolio_valuations
    with ledger.get_session() as session:
        session.add(ledger.TradeHistory(account_key="basket_rebalance:test", mode="paper", symbol="005930", action="SELL",
                                        quantity=2, price=120, total_amount=240, commission=1, tax=1,
                                        executed_at=datetime(2026, 10, 13, 16)))
        session.query(ledger.Position).one().quantity = 3
        session.add(ledger.CashFlow(account_key="basket_rebalance:test", mode="paper", amount=100,
                                    occurred_at=datetime(2026, 10, 13, 16)))
        session.commit()
    result = collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=prices)
    assert result["rows_saved"] == 1
    close = get_portfolio_valuations("basket_rebalance:test", kind="close")[0]
    assert close["cash"] == 499 and close["context"]["positions"][0]["quantity"] == 5
    assert close["total_value"] == 1049
    # The next true close includes both the later trade and contribution.
    result = collect_basket_closes(now=datetime(2026, 10, 14, 16, 30), collector_factory=prices)
    assert result["rows_saved"] == 1
    second = get_portfolio_valuations("basket_rebalance:test", kind="close")[-1]
    assert second["cash"] == 837 and second["total_value"] == 1167
    assert second["context"]["flow_since"] == 100
    assert second["cumulative_return"] == pytest.approx((1167 / 1149 - 1) * 100)


def test_csat_close_waits_and_includes_trades_through_the_delayed_close(ledger):
    from config.config_loader import Config
    from core import paper_validation as validation
    collect_basket_closes(now=datetime(2026, 11, 18, 16, 30), collector_factory=prices)
    key = "basket_rebalance:test"
    with ledger.get_session() as session:
        session.add(ledger.TradeHistory(account_key=key, mode="paper", symbol="005930", action="SELL",
            quantity=1, price=120, total_amount=120, commission=1, tax=1, executed_at=datetime(2026, 11, 19, 16, 10)))
        session.query(ledger.Position).one().quantity = 4
        session.add_all([ledger.CashFlow(account_key=key, mode="paper", amount=amount, occurred_at=at)
                         for amount, at in [(20, datetime(2026, 11, 19, 16, 5)), (100, datetime(2026, 11, 19, 16, 45))]])
        session.commit()
    waiting = collect_basket_closes(now=datetime(2026, 11, 19, 16, 59, 59),
                                   collector_factory=lambda: pytest.fail("provisional quote requested"))
    assert (waiting["status"], waiting["expected_session"], waiting["rows_saved"]) == ("awaiting_close", "2026-11-18", 0)
    assert collect_basket_closes(now=datetime(2026, 11, 19, 17), collector_factory=prices)["rows_saved"] == 1
    assert collect_basket_closes(now=datetime(2026, 11, 19, 18, 30), collector_factory=prices)["rows_saved"] == 0
    db, _ = validation._read_database(Path(Config.get().database["sqlite_path"]).resolve())
    previous, row = sorted(db["portfolio_valuations"], key=lambda r: r["id"])
    assert (row["measured_at"][:16], row["cash"], row["total_value"]) == ("2026-11-19 16:30", 637, 1077)
    # The isolated writer uses the test host clock. Audit against simulated recording times.
    previous["recorded_at"] = "2026-11-18T16:30:02"
    row["recorded_at"] = "2026-11-19T17:00:02"
    by_id = {r["id"]: r for r in (previous, row)}
    now = datetime(2026, 11, 19, 17, 1, tzinfo=validation.KST)
    source = validation._source_close(row, by_id, now, initial_capital=1000)
    assert source["close_flow_since"] == 20 and source["positions"][0]["quantity"] == 4
    with pytest.raises(ValueError, match="close_timestamp_invalid"):
        validation._source_close({**row, "measured_at": "2026-11-19T15:30:00"}, by_id, now, initial_capital=1000)
    detail = json.loads(row["detail"])
    detail["positions"][0]["observed_at"] = "2026-11-19T16:59:59"
    with pytest.raises(ValueError, match="close_quote_unverified"):
        validation._source_close({**row, "detail": json.dumps(detail)}, by_id, now, initial_capital=1000)


def test_recovery_uses_the_missed_sessions_hours_and_actual_capture_time(ledger):
    from config.config_loader import Config
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations
    key = "basket_rebalance:test"
    collect_basket_closes(now=datetime(2026, 11, 18, 17), collector_factory=prices)
    append_portfolio_valuation(account_key=key, mode="paper", day="2026-11-19",
        measured_at=datetime(2026, 11, 19, 16, 10), total_value=999, cash=499, cumulative_return=0,
        daily_return=0, mdd=0, context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5}]})
    basket = SimpleNamespace(config=Config.get(), account_key=key, data_collector=prices(),
                             portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")
    assert finalize_basket_closes(basket, datetime(2026, 11, 19, 16, 59)) == []
    assert finalize_basket_closes(basket, datetime(2026, 11, 20, 8, 30)) == ["2026-11-19"]
    recovered = get_portfolio_valuations(key, day="2026-11-19", kind="close")[0]
    assert recovered["measured_at"] == "2026-11-19T16:30:00"
    assert recovered["context"]["positions"][0]["observed_at"] == "2026-11-20T08:30:00"
    assert recovered["daily_return"] == 0 and recovered["context"]["daily_return_available"] is True


def test_recovered_close_after_a_gap_preserves_nav_and_capture_time(ledger):
    from config.config_loader import Config
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations
    key = "basket_rebalance:test"
    assert collect_basket_closes(now=datetime(2026, 11, 19, 17), collector_factory=prices)["rows_saved"] == 1
    append_portfolio_valuation(account_key=key, mode="paper", day="2026-11-23",
        measured_at=datetime(2026, 11, 23, 10), total_value=999, cash=499, cumulative_return=0,
        daily_return=0, mdd=0, context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5}]})
    basket = SimpleNamespace(config=Config.get(), account_key=key, data_collector=_by_day({"2026-11-23": 120})(),
                             portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")
    assert finalize_basket_closes(basket, datetime(2026, 11, 26, 8, 30)) == ["2026-11-23"]
    close = get_portfolio_valuations(key, kind="close", day="2026-11-23")[0]
    assert close["daily_return"] is None and close["context"]["daily_return_available"] is False
    assert close["total_value"] == 1099 and close["cumulative_return"] == pytest.approx((1099 / 1049 - 1) * 100)
    assert close["context"]["positions"][0]["observed_at"] == "2026-11-26T08:30:00"
    with ledger.get_session() as session:
        assert session.get(ledger.PortfolioValuation, close["id"]).daily_return is None


def test_intraday_recovery_continues_direct_series_without_old_profit_jump(ledger):
    from config.config_loader import Config
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations
    collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=prices)
    append_portfolio_valuation(account_key="basket_rebalance:test", mode="paper", day="2026-10-14",
        measured_at=datetime(2026, 10, 14, 10), total_value=999, cash=499, cumulative_return=80,
        daily_return=0, mdd=0, context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5, "price": 100}]})
    rb = SimpleNamespace(config=Config.get(), account_key="basket_rebalance:test", data_collector=prices(120),
                         portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")
    assert finalize_basket_closes(rb, datetime(2026, 10, 15, 8, 30)) == ["2026-10-14"]
    close = get_portfolio_valuations(rb.account_key, kind="close")[-1]
    assert close["total_value"] == 1099
    assert close["cumulative_return"] == pytest.approx((1099 / 1049 - 1) * 100)
    assert close["daily_return"] == pytest.approx(close["cumulative_return"])
    assert close["context"]["return_method"] == DIRECT_CLOSE_METHOD
    assert close["context"]["initial_capital"] == 1000
    assert len(close["context"]["trade_ids"]) == 1


def test_actual_writer_rows_pass_paper_validation_with_deposit_and_recovery(ledger):
    from config.config_loader import Config
    import core.paper_validation as validation
    from database.repositories import append_portfolio_valuation
    key = "basket_rebalance:test"
    assert collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=prices)["rows_saved"] == 1
    with ledger.get_session() as session:
        session.add(ledger.CashFlow(account_key=key, mode="paper", amount=100, occurred_at=datetime(2026, 10, 14, 9)))
        session.commit()
    assert collect_basket_closes(now=datetime(2026, 10, 14, 16, 30), collector_factory=lambda: prices(120))["rows_saved"] == 1
    append_portfolio_valuation(account_key=key, mode="paper", day="2026-10-15", measured_at=datetime(2026, 10, 15, 10),
        total_value=1099, cash=599, cumulative_return=80, daily_return=0, mdd=0,
        context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5, "price": 100}]})
    rb = SimpleNamespace(config=Config.get(), account_key=key, data_collector=prices(130),
                         portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")
    assert finalize_basket_closes(rb, datetime(2026, 10, 16, 8, 30)) == ["2026-10-15"]
    # The fixture clock is ahead of wall time. Set only this isolated fixture's
    # recording timestamps to follow each simulated observation.
    with ledger.get_session() as session:
        for row in session.query(ledger.PortfolioValuation):
            observed = [datetime.fromisoformat(p["observed_at"]) for p in json.loads(row.detail).get("positions", []) if "observed_at" in p]
            row.recorded_at = max([row.measured_at] + observed) + timedelta(minutes=1)
        session.commit()
    database, issues = validation._read_database(Path(Config.get().database["sqlite_path"]).resolve())
    assert not issues
    by_id = {row["id"]: row for row in database["portfolio_valuations"]}
    closes = sorted((row for row in by_id.values() if row["kind"] == "close"), key=lambda row: row["date"])
    previous = None
    for row in closes:
        source = validation._source_close(row, by_id, datetime(2026, 10, 16, 17, tzinfo=validation.KST), initial_capital=1000)
        end = validation._dt(source["measured_at"])
        _, issues = validation._ledger_interval(database, key, previous or end, end, source)
        assert not issues
        previous = end
    assert len(closes) == 3


@pytest.mark.parametrize("bad", ["stale", "missing", "positions"])
def test_unverified_prices_or_ledger_never_make_a_close(ledger, bad):
    from database.repositories import get_portfolio_valuations
    if bad == "positions":
        with ledger.get_session() as session:
            session.query(ledger.Position).one().quantity = 6
            session.commit()
    provider = prices(wrong_day="2026-10-12") if bad == "stale" else prices()
    if bad == "missing":
        provider.fetch_korean_stock = lambda *a: pd.DataFrame()
    result = collect_basket_closes(now=datetime(2026, 10, 13, 16, 30), collector_factory=lambda: provider)
    assert result["status"] == "unavailable" and result["rows_saved"] == 0
    assert get_portfolio_valuations("basket_rebalance:test", kind="close") == []


@pytest.mark.parametrize("now", [datetime(2026, 11, 16, 8, 50), datetime(2026, 11, 16, 16, 30)])
def test_sessions_missed_while_the_computer_was_off_are_recovered_in_order(ledger, now):
    """11월 12일(목)과 13일(금)에 컴퓨터가 꺼져 있었다. 월요일 실행이 두 날의 종가를 원장으로 되살린다."""
    from database.repositories import get_portfolio_valuations
    key = "basket_rebalance:test"
    assert collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)["rows_saved"] == 1
    with ledger.get_session() as session:          # 13일 장중에 한 주를 더 샀다. 12일 종가에는 들어가면 안 된다.
        session.add(ledger.TradeHistory(account_key=key, mode="paper", symbol="005930", action="BUY", price=120, quantity=1,
                                        total_amount=120, commission=0, tax=0, executed_at=datetime(2026, 11, 13, 10)))
        session.query(ledger.Position).filter_by(account_key=key).one().quantity = 6
        session.commit()
    result = collect_basket_closes(now=now, collector_factory=_by_day({"2026-11-12": 120, "2026-11-13": 130, "2026-11-16": 125}))
    after_close = now.hour > 15
    assert result["status"] == ("completed" if after_close else "awaiting_close")
    assert [(row["day"], row["status"]) for row in result["recovered"]] == [("2026-11-12", "recorded"), ("2026-11-13", "recorded")]
    assert result["rows_saved"] == (3 if after_close else 2) and result["coverage"]["status"] == "complete"
    closes = get_portfolio_valuations(key, kind="close")
    assert [row["date"][:10] for row in closes][:3] == ["2026-11-11", "2026-11-12", "2026-11-13"]
    assert closes[1]["total_value"] == 499 + 5 * 120 and closes[2]["total_value"] == 499 - 120 + 6 * 130
    assert closes[1]["context"]["baseline_valuation_id"] == closes[0]["id"] and closes[2]["context"]["baseline_valuation_id"] == closes[1]["id"]
    assert closes[1]["measured_at"] == "2026-11-12T15:30:00"
    assert closes[1]["context"]["positions"][0]["observed_at"] == now.isoformat()      # 늦게 적은 사실은 숨기지 않는다
    assert collect_basket_closes(now=now, collector_factory=_by_day({}))["rows_saved"] == 0


def test_recovered_sessions_count_as_forward_evidence(ledger):
    from config.config_loader import Config
    import core.paper_validation as validation
    key, now = "basket_rebalance:test", datetime(2026, 11, 16, 8, 50)
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    collect_basket_closes(now=now, collector_factory=_by_day({"2026-11-12": 120, "2026-11-13": 130}))
    with ledger.get_session() as session:
        for row in session.query(ledger.PortfolioValuation):
            observed = [datetime.fromisoformat(p["observed_at"]) for p in json.loads(row.detail)["positions"]]
            row.recorded_at = max([row.measured_at] + observed) + timedelta(minutes=1)
        session.commit()
    database, issues = validation._read_database(Path(Config.get().database["sqlite_path"]).resolve())
    by_id, previous = {row["id"]: row for row in database["portfolio_valuations"]}, None
    closes = sorted(by_id.values(), key=lambda row: row["date"])
    for row in closes:
        source = validation._source_close(row, by_id, datetime(2026, 11, 16, 9, tzinfo=validation.KST), initial_capital=1000)
        end = validation._dt(source["measured_at"])
        assert not validation._ledger_interval(database, key, previous or end, end, source)[1]
        previous = end
    assert len(closes) == 3 and not issues


def test_a_missing_price_leaves_the_gap_visible_and_is_retried(ledger):
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    failed = collect_basket_closes(now=datetime(2026, 11, 13, 8, 50), collector_factory=_by_day({}))
    assert failed["status"] == "previous_close_missing" and failed["rows_saved"] == 0
    assert failed["recovered"][0]["reason"] == "ValueError"
    assert collect_basket_closes(now=datetime(2026, 11, 13, 10), collector_factory=_by_day({"2026-11-12": 120}))["status"] == "awaiting_close"


def test_a_close_not_confirmed_that_day_waits_until_morning(ledger):
    """종가 기록은 고칠 수 없다. 저녁 거래가 섞였을 수 있는 값은 당일에 적지 않고 다음 날 확정된 값으로 적는다."""
    from config.config_loader import Config
    from database.repositories import append_portfolio_valuation, get_portfolio_valuations
    key = "basket_rebalance:test"

    def collector(value, confirmed):
        return SimpleNamespace(**vars(prices(value)), is_regular_close=lambda symbol, day: confirmed)

    evening = collect_basket_closes(now=datetime(2026, 11, 23, 16, 30), collector_factory=lambda: collector(130, False))
    assert evening["status"] == "unavailable" and evening["rows_saved"] == 0
    assert evening["baskets"][0]["reason"] == "CloseNotConfirmed"
    append_portfolio_valuation(account_key=key, mode="paper", day="2026-11-23", measured_at=datetime(2026, 11, 23, 10),
        total_value=999, cash=499, cumulative_return=0, daily_return=0, mdd=0,
        context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5}]})
    basket = SimpleNamespace(config=Config.get(), account_key=key, data_collector=collector(130, False),
                             portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")
    assert finalize_basket_closes(basket, datetime(2026, 11, 23, 18, 30)) == []
    assert get_portfolio_valuations(key, kind="close") == []
    basket.data_collector = collector(110, True)
    assert finalize_basket_closes(basket, datetime(2026, 11, 24, 8, 30)) == ["2026-11-23"]
    close = get_portfolio_valuations(key, kind="close")[0]
    assert close["total_value"] == 499 + 5 * 110 and close["context"]["positions"][0]["regular_close"] is True


@pytest.mark.parametrize("confirmed", [True, False])
def test_the_next_morning_records_with_an_honest_mark(ledger, confirmed):
    """하루가 지나도 확인할 길이 없으면 빈칸으로 두지 않고, 확인하지 못했다는 표시를 남긴다."""
    from database.repositories import get_portfolio_valuations
    collect_basket_closes(now=datetime(2026, 11, 20, 16, 30), collector_factory=prices)

    def morning():
        return SimpleNamespace(**vars(prices(120)), is_regular_close=lambda symbol, day: confirmed)

    result = collect_basket_closes(now=datetime(2026, 11, 24, 8, 30), collector_factory=morning)
    assert [(row["day"], row["status"]) for row in result["recovered"]] == [("2026-11-23", "recorded")]
    close = get_portfolio_valuations("basket_rebalance:test", kind="close")[-1]
    assert close["context"]["positions"][0]["regular_close"] is confirmed


def test_recovery_reaches_back_only_ten_sessions(ledger):
    calls = []
    collect_basket_closes(now=datetime(2026, 10, 14, 16, 30), collector_factory=prices)
    table = {f"2026-11-{day:02d}": 110 for day in range(1, 14)}
    collect_basket_closes(now=datetime(2026, 11, 16, 8, 50), collector_factory=_by_day(table, calls))
    assert len(calls) == 10 and calls[0] == "2026-11-02" and calls[-1] == "2026-11-13"


# --- 빠진 날이 있으면 그날부터 ----------------------------------------------

WEEK = {"2026-11-12": 120, "2026-11-13": 130, "2026-11-16": 125, "2026-11-17": 126, "2026-11-18": 127}


def _closed_days():
    from database.repositories import get_portfolio_valuations
    return [row["date"][:10] for row in sorted(get_portfolio_valuations("basket_rebalance:test", kind="close"), key=lambda row: row["id"])]


def _without(*days):
    return _by_day({day: price for day, price in WEEK.items() if day not in days})


def _ten_oclock(table):
    from config.config_loader import Config
    return SimpleNamespace(config=Config.get(), account_key="basket_rebalance:test", data_collector=_by_day(table)(),
                           portfolio_mgr=SimpleNamespace(initial_capital=1000), _ledger_mode=lambda: "paper")


def _intraday(day):
    from database.repositories import append_portfolio_valuation
    append_portfolio_valuation(account_key="basket_rebalance:test", mode="paper", day=day, measured_at=datetime.fromisoformat(day + "T10:00"),
        total_value=999, cash=499, cumulative_return=0, daily_return=0, mdd=0,
        context={"valuation_kind": "intraday", "positions": [{"symbol": "005930", "quantity": 5}]})


@pytest.mark.parametrize("now", [datetime(2026, 11, 16, 8, 50), datetime(2026, 11, 16, 16, 30)])
def test_a_failed_day_is_filled_before_any_later_day(ledger, now):
    """12일 시세를 한 번 못 받았다고 13일부터 적으면 12일은 다시 채울 수 없다."""
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    failed = collect_basket_closes(now=now, collector_factory=_without("2026-11-12"))
    assert failed["rows_saved"] == 0 and [row["day"] for row in failed["recovered"]] == ["2026-11-12"]
    if now.hour > 15:
        assert failed["status"] == "unavailable"
        assert [(row["day"], row["reason"]) for row in failed["baskets"]] == [("2026-11-16", "earlier_close_missing")]
    collect_basket_closes(now=datetime(2026, 11, 16, 18, 30), collector_factory=_without())
    assert _closed_days() == ["2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16"]


def test_one_blocked_account_is_not_reported_as_completed(ledger, monkeypatch):
    monkeypatch.setattr("core.basket_rebalancer.BasketRebalancer._load_baskets_config", lambda: {
        "test": {"enabled": True, "initial_capital": 1000}, "cash": {"enabled": True, "initial_capital": 1000}})
    collect_basket_closes(now=datetime(2026, 11, 12, 16, 30), collector_factory=_without())
    result = collect_basket_closes(now=datetime(2026, 11, 16, 16, 30), collector_factory=_without("2026-11-13"))
    assert result["status"] == "partial" and result["coverage"]["missing"] == 1
    assert [(row["basket"], row["status"]) for row in result["baskets"]] == [("test", "unavailable"), ("cash", "recorded")]


def test_a_day_that_never_gets_a_price_does_not_block_the_record_forever(ledger):
    """달력에 없던 휴장일이면 종가가 끝내 나오지 않는다. 검증에서 인정하는 기간까지만 기다린다."""
    import yaml
    from core.basket_close import RETRY_SESSIONS
    protocol = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "paper_validation.yaml").read_text(encoding="utf-8"))
    assert RETRY_SESSIONS == protocol["maximum_capture_delay_sessions"]
    collect_basket_closes(now=datetime(2026, 11, 12, 16, 30), collector_factory=_without())
    for day in (16, 17):                            # 13일이 막힌 채로 이틀
        collect_basket_closes(now=datetime(2026, 11, day, 16, 30), collector_factory=_without("2026-11-13"))
        assert _closed_days() == ["2026-11-12"]
    collect_basket_closes(now=datetime(2026, 11, 18, 16, 30), collector_factory=_without("2026-11-13"))
    assert _closed_days() == ["2026-11-12", "2026-11-16", "2026-11-17", "2026-11-18"]


def test_the_ten_oclock_run_asks_again_instead_of_reusing_what_it_got(ledger, monkeypatch):
    """10시 매매 실행은 수집기 하나를 계속 쓴다. 처음 받은 시세에 하루가 빠져 있으면 새로 받아야 채워진다."""
    from config.config_loader import Config
    from core.data_collector import DataCollector
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    answers = []

    def download(self, symbol, start, end):
        answers.append((start, end))
        days = [day for day in WEEK if start <= day <= end and not (day == "2026-11-13" and len(answers) < 3)]
        self._record_source(symbol, "FinanceDataReader")
        return pd.DataFrame({"close": [WEEK[day] for day in days]}, index=pd.to_datetime(days))

    monkeypatch.setattr(DataCollector, "_fetch_korean_stock_uncached", download)
    monkeypatch.setattr(DataCollector, "is_regular_close", lambda self, symbol, day: True)
    basket = _ten_oclock({})
    basket.data_collector = DataCollector(Config.get())
    _intraday("2026-11-18")
    assert finalize_basket_closes(basket, datetime(2026, 11, 19, 10, 9)) == list(WEEK)
    assert _closed_days() == ["2026-11-11", *WEEK]


def test_one_failed_request_never_leaves_a_day_empty(ledger):
    """며칠 꺼져 있다 켜면 밀린 날을 한꺼번에 받는다. 요청 하나가 끊겼다고 그날을 비우면 안 된다."""
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    asked = []

    def flaky():
        source = _without()()

        def fetch(symbol, start, end):
            asked.append(start)
            if asked.count(start) == 1:             # 날마다 첫 요청은 끊긴다
                raise ConnectionError("down")
            return source.fetch_korean_stock(symbol, start, end)

        return SimpleNamespace(fetch_korean_stock=fetch, get_last_source_info=source.get_last_source_info)

    collect_basket_closes(now=datetime(2026, 11, 18, 16, 30), collector_factory=flaky)
    assert _closed_days() == ["2026-11-11", *WEEK]
    assert asked == [day for day in WEEK for _ in range(2)]


def test_the_ten_oclock_run_fills_the_day_the_computer_was_off_first(ledger):
    """12일은 컴퓨터가 꺼져 있었고 13일은 10시 실행만 돌았다. 13일만 적으면 12일이 영영 빈다."""
    collect_basket_closes(now=datetime(2026, 11, 11, 16, 30), collector_factory=prices)
    _intraday("2026-11-13")
    held = {day: price for day, price in WEEK.items() if day != "2026-11-12"}
    assert finalize_basket_closes(_ten_oclock(held), datetime(2026, 11, 16, 10, 9)) == []
    assert _closed_days() == ["2026-11-11"]
    with ledger.get_session() as session:
        note = session.query(ledger.OperationEvent).filter_by(event_type="CLOSE_VALUATION_MISSING_PRICE").one()
        assert note.detail == "2026-11-12:ValueError"
    assert finalize_basket_closes(_ten_oclock(WEEK), datetime(2026, 11, 16, 10, 9)) == ["2026-11-12", "2026-11-13"]


def test_a_given_up_day_is_never_inserted_behind_later_closes(ledger):
    """뒤늦게 끼워 넣으면 이미 적은 다음 날 기록까지 검증에서 실패한다."""
    collect_basket_closes(now=datetime(2026, 11, 12, 16, 30), collector_factory=_without())
    _intraday("2026-11-13")
    collect_basket_closes(now=datetime(2026, 11, 18, 16, 30), collector_factory=_without("2026-11-13"))
    assert finalize_basket_closes(_ten_oclock(WEEK), datetime(2026, 11, 19, 10, 9)) == []
    assert _closed_days() == ["2026-11-12", "2026-11-16", "2026-11-17", "2026-11-18"]


def test_the_first_close_comes_from_the_intraday_record_and_the_rest_follow_in_order(ledger):
    _intraday("2026-11-12")
    _intraday("2026-11-16")
    assert finalize_basket_closes(_ten_oclock(WEEK), datetime(2026, 11, 17, 10, 9)) == ["2026-11-12", "2026-11-13", "2026-11-16"]
    assert _closed_days() == ["2026-11-12", "2026-11-13", "2026-11-16"]
