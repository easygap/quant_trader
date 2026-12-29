"""저녁 거래가 섞인 개별 종목 일봉을 정규장 기준으로 바로잡는지 확인한다."""
import types
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests

import core.http_session as http_session
import core.regular_session as rs

KST = ZoneInfo("Asia/Seoul")
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=KST)
EVENING = datetime(2026, 12, 22, 16, 30, tzinfo=KST)


def frame(rows, upper=False):
    names = ["open", "high", "low", "close", "volume"]
    data = pd.DataFrame([row[1:] for row in rows], columns=[n.title() if upper else n for n in names],
                        index=pd.to_datetime([row[0] for row in rows]))
    data.index.name = "date"
    return data


def bar(o, h, l, c, v):
    return {"open": o, "high": h, "low": l, "close": c, "volume": v}


# 2026-12-21 현대차: 정규장 종가 314,000원, 저녁 거래를 포함한 네이버 종가 320,000원
MIXED = [("2026-09-11", 100, 110, 90, 105, 10), ("2026-12-21", 273500, 320500, 273500, 320000, 2311283),
         ("2026-12-22", 317000, 327500, 315000, 321000, 686427)]
REGULAR = {date(2026, 9, 11): bar(100, 110, 90, 999, 10),
           date(2026, 12, 21): bar(273500, 316000, 273500, 314000, 2197102),
           date(2026, 12, 22): bar(317000, 325000, 315000, 321500, 600000)}      # 저녁 거래가 끝나기 전의 오늘 줄


@pytest.fixture
def regular(monkeypatch):
    calls = []

    def fetch(symbol, since):
        calls.append((symbol, since))
        return REGULAR

    monkeypatch.setattr(rs, "fetch_regular_bars", fetch)
    monkeypatch.setattr(rs, "fetch_regular_price", lambda symbol, day: 319000.0)
    return calls


@pytest.mark.parametrize("upper", [False, True])
def test_finished_session_uses_the_regular_bar(regular, upper):
    fixed, unverified = rs.to_regular_session("005380", frame(MIXED, upper), NOON)
    assert fixed.iloc[1].tolist() == [273500, 316000, 273500, 314000, 2197102]
    assert unverified == set() and regular == [("005380", date(2026, 12, 21))]


def test_other_days_stay_as_they_were(regular):
    source = frame(MIXED)
    fixed, _ = rs.to_regular_session("005380", source, NOON)
    assert fixed["close"].tolist()[::2] == [105, 321000]          # 저녁 거래가 생기기 전 날과 오늘 장중 값
    assert source["close"].iloc[1] == 320000                      # 받은 자료는 고치지 않는다


def test_today_counts_as_finished_only_after_evening_trading_starts(regular):
    assert rs.last_finished_session(NOON) == date(2026, 12, 21)
    assert rs.last_finished_session(datetime(2026, 12, 22, 15, 59, tzinfo=KST)) == date(2026, 12, 21)
    assert rs.last_finished_session(EVENING) == date(2026, 12, 22)


def test_todays_close_comes_from_the_separate_regular_price(regular):
    fixed, unverified = rs.to_regular_session("005380", frame(MIXED), EVENING)
    assert fixed["close"].tolist() == [105, 314000, 319000] and unverified == set()
    assert REGULAR[date(2026, 12, 22)]["close"] == 321500                  # 받은 자료는 고치지 않는다


@pytest.mark.parametrize("price", [0.0, requests.ConnectionError("down")])
def test_today_stays_unverified_without_a_regular_price(monkeypatch, regular, price):
    def ask(symbol, day):
        if isinstance(price, Exception):
            raise price
        return price

    monkeypatch.setattr(rs, "fetch_regular_price", ask)
    fixed, unverified = rs.to_regular_session("005380", frame(MIXED), EVENING)
    assert fixed["close"].tolist() == [105, 314000, 321000] and unverified == {date(2026, 12, 22)}


def test_adjusted_prices_are_left_alone(regular):
    """분배금·액면분할로 값이 조정된 날은 시가가 달라서 바꾸면 안 된다."""
    adjusted = frame([("2026-12-21", 54700, 64100, 54700, 64000, 11556415)])
    fixed, unverified = rs.to_regular_session("005380", adjusted, NOON)
    assert fixed["close"].iloc[0] == 64000 and unverified == {date(2026, 12, 21)}


def test_failed_lookup_keeps_prices_and_stops_asking(monkeypatch):
    calls = []

    def fail(symbol, since):
        calls.append(symbol)
        raise requests.ConnectionError("down")

    monkeypatch.setattr(rs, "fetch_regular_bars", fail)
    for _ in range(4):
        fixed, unverified = rs.to_regular_session("005380", frame(MIXED), NOON)
        assert fixed["close"].iloc[1] == 320000 and unverified == {date(2026, 12, 21)}
    assert len(calls) == rs.MAX_FAILURES


def test_a_short_outage_does_not_switch_the_check_off_for_good(monkeypatch):
    """계속 켜 두는 프로그램에서 잠깐 끊겼다고 그 뒤로 내내 저녁 가격이 섞인 값을 쓰면 안 된다."""
    clock, down, calls = [1000.0], [True], []

    def fetch(symbol, since):
        calls.append(clock[0])
        if down[0]:
            raise requests.ConnectionError("down")
        return REGULAR

    monkeypatch.setattr(rs, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(rs, "fetch_regular_bars", fetch)
    for _ in range(4):
        rs.to_regular_session("005380", frame(MIXED), NOON)
    clock[0] += rs.RETRY_AFTER                                    # 쉬고 나서 한 번 물었는데 아직 끊겨 있다
    for _ in range(3):
        rs.to_regular_session("005380", frame(MIXED), NOON)
    down[0] = False
    clock[0] += rs.RETRY_AFTER
    for _ in range(2):
        assert rs.to_regular_session("005380", frame(MIXED), NOON)[0]["close"].iloc[1] == 314000
    assert calls == [1000.0, 1000.0, 1300.0, 1600.0, 1600.0]


def test_old_history_never_asks(regular):
    rs.to_regular_session("005380", frame(MIXED[:1]), NOON)
    assert regular == []


@pytest.fixture
def real():
    """conftest가 막아 둔 함수 대신 원래 함수를 다시 읽어 온다."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("regular_session_real", rs.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("quote", "expected"), [
    ({"date": "2026-12-22", "regularTradePrice": 319000.0, "tradePrice": 321500.0}, 319000.0),
    ({"date": "2026-12-22", "regularTradePrice": None, "tradePrice": 321500.0}, 0.0),
    ({"date": "2026-12-21", "regularTradePrice": 314000.0}, 0.0),          # 다른 날의 값
    ({}, 0.0),
])
def test_regular_price_is_read_only_for_the_asked_day(monkeypatch, real, quote, expected):
    answer = types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: quote)
    monkeypatch.setattr(real, "session", lambda: types.SimpleNamespace(get=lambda *a, **k: answer))
    assert real.fetch_regular_price("005380", date(2026, 12, 22)) == expected


def test_reads_pages_until_the_first_needed_day(monkeypatch, real):
    days = pd.bdate_range(end="2026-12-21", periods=150)[::-1]
    asked = []

    class FakeSession:
        def get(self, url, params, headers, timeout):
            asked.append(params["page"])
            part = days[(params["page"] - 1) * 100: params["page"] * 100]
            rows = [{"date": f"{d.date()} 00:00:00", "openingPrice": 1, "highPrice": 2, "lowPrice": 1,
                     "tradePrice": 2, "accTradeVolume": 3} for d in part]
            return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": rows})

    monkeypatch.setattr(real, "session", FakeSession)
    assert len(real.fetch_regular_bars("005380", date(2026, 12, 1))) == 100 and asked == [1]
    assert len(real.fetch_regular_bars("005380", date(2026, 6, 1))) == 150 and asked == [1, 1, 2]


class TestCollector:
    @staticmethod
    def collector(monkeypatch, settings=None, risk_params=None):
        import core.data_collector as dc

        monkeypatch.setattr(dc, "HAS_FDR", True)
        monkeypatch.setattr(dc, "HAS_YF", False)
        monkeypatch.setattr(dc.DataCollector, "_try_fdr", lambda self, symbol, start, end: frame(MIXED[:2]))
        return dc.DataCollector(types.SimpleNamespace(settings=settings or {}, risk_params=risk_params or {}))

    def test_stock_close_is_corrected_and_marked(self, monkeypatch, regular):
        collector = self.collector(monkeypatch)
        assert collector.fetch_korean_stock("005380", "2026-12-21", "2026-12-21")["close"].tolist() == [314000]
        assert collector.is_regular_close("005380", "2026-12-21") is True

    def test_unverified_close_is_marked(self, monkeypatch):
        collector = self.collector(monkeypatch)
        assert collector.fetch_korean_stock("005380", "2026-12-21", "2026-12-21")["close"].tolist() == [320000]
        assert collector.is_regular_close("005380", "2026-12-21") is False
        assert collector.is_regular_close("005380", "2026-12-18") is True

    def test_etf_is_not_asked(self, monkeypatch, regular):
        etf = {"instrument_classes": {"krx_etf_symbols": ["069500"]}}
        self.collector(monkeypatch, risk_params=etf).fetch_korean_stock("069500", "2026-12-21", "2026-12-21")
        off = {"data_source": {"regular_session": False}}
        self.collector(monkeypatch, settings=off).fetch_korean_stock("005380", "2026-12-21", "2026-12-21")
        assert regular == []


class TestReusedConnection:
    def test_same_session_and_default_timeout(self, monkeypatch):
        seen = []
        fake = types.SimpleNamespace(get=lambda url, **kwargs: seen.append((url, kwargs)))
        monkeypatch.setattr(http_session, "session", lambda: fake)
        proxy = http_session._ReusingRequests()
        proxy.get("https://example.test/a")
        proxy.get("https://example.test/b", timeout=3)
        assert seen == [("https://example.test/a", {"timeout": http_session.DEFAULT_TIMEOUT}),
                        ("https://example.test/b", {"timeout": 3})]
        assert proxy.exceptions is requests.exceptions

    def test_each_thread_has_its_own_session(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(1) as pool:
            other = pool.submit(http_session.session).result()
        assert http_session.session() is http_session.session() and other is not http_session.session()

    def test_naver_reader_is_patched_once(self):
        from FinanceDataReader.naver import data as reader

        assert http_session.reuse_fdr_connections() is True
        patched = reader.requests
        assert http_session.reuse_fdr_connections() is True and reader.requests is patched


def test_first_trading_day_of_2027_opens_at_ten():
    from core.krx_session import krx_session_hours

    hours = krx_session_hours(datetime(2027, 1, 4, 9, 30))
    assert (hours.open_at.hour, hours.close_at.hour, hours.close_at.minute) == (10, 15, 30)
    assert krx_session_hours(datetime(2027, 1, 5, 9, 30)).open_at.hour == 9


def test_orders_wait_for_the_late_opening():
    from core.trading_hours import TradingHours

    calendar = TradingHours()
    assert calendar.can_place_order(datetime(2027, 1, 4, 9, 30)) == {
        "allowed": False, "reason": "장 운영 시간 외 (현재: 09:30, 장: 10:00:00~15:30:00)"}
    assert calendar.is_pre_market(datetime(2027, 1, 4, 9, 30)) is True
    assert calendar.can_place_order(datetime(2027, 1, 4, 10, 9))["allowed"] is True
    assert calendar.can_place_order(datetime(2027, 1, 5, 9, 30))["allowed"] is True
    assert calendar.is_market_open(datetime(2026, 11, 19, 16, 0)) is True      # 수능일은 16:30 마감
