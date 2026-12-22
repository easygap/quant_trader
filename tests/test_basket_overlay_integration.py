"""BasketRebalancer × 리스크 오버레이 통합 — 배수가 목표 비중·배치 진단·상태 파일에 반영되는가.

계약
  - 오버레이가 꺼진 바스켓은 기존 동작 그대로(배수 1.0, overlay None).
  - 추세 필터 발동 시 _stock_fraction = 설계 × off_scale, 배치 진단의 design_fraction도 같은 값.
  - 지수 데이터가 부족하면 직전 상태를 유지하고 data_issues를 남긴다.
  - 판단은 상태 파일(QUANT_OVERLAY_STATE_DIR)에 저장돼 다음 실행의 히스테리시스 입력이 된다.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from core.basket_rebalancer import BasketRebalancer, _KST
from core.risk_overlays import load_overlay_state, save_overlay_state, OverlayDecision


class _Collector:
    """실제 시그니처(symbol, start_date, end_date)만 받는 지수 fake."""

    def __init__(self, closes):
        self.closes = closes
        self.calls = []

    def fetch_korean_stock(self, symbol, start_date=None, end_date=None):
        self.calls.append((symbol, start_date, end_date))
        if self.closes is None:
            return pd.DataFrame()
        dates = pd.date_range(end=_previous_session(), periods=len(self.closes), freq="B")
        return pd.DataFrame({"date": dates, "close": self.closes})


def _previous_session():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from core.trading_hours import TradingHours
    day = datetime.now(ZoneInfo("Asia/Seoul")) - timedelta(days=1)
    calendar = TradingHours()
    while not calendar.is_trading_day(day):
        day -= timedelta(days=1)
    return day.date()


def _basket(overlays=None, target=0.6):
    cfg = {
        "name": "t", "enabled": True, "initial_capital": 1_000_000,
        "target_stock_weight": target, "min_cash_ratio": 0.05,
        "holdings": {"005930": 1.0},
        "rebalance": {"trigger": "drift", "drift_threshold": 0.08, "min_trade_amount": 50_000},
    }
    if overlays is not None:
        cfg["overlays"] = overlays
    return cfg


def _make(basket_cfg, closes, cumulative=None):
    with patch.object(BasketRebalancer, "_load_baskets_config", return_value={"t": basket_cfg}):
        rb = BasketRebalancer(basket_name="t")
    rb.data_collector = _Collector(closes)
    frame = pd.DataFrame({"date": pd.bdate_range(end=_previous_session(), periods=len(cumulative)),
                          "cumulative_return": cumulative}) if cumulative is not None else pd.DataFrame()
    rb._nav_frame = frame
    return rb


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_OVERLAY_STATE_DIR", str(tmp_path))
    yield tmp_path


def _patch_snapshots(rb):
    return patch("database.repositories.get_portfolio_snapshots", return_value=rb._nav_frame)


class TestOverlayOff:
    def test_no_overlay_block_keeps_design(self):
        rb = _make(_basket(), closes=[100.0] * 300)
        assert rb.overlay_decision() is None
        assert rb._stock_fraction() == pytest.approx(0.6)
        assert rb.data_collector.calls == []  # 지수 조회조차 하지 않는다


def test_overlay_issue_is_reported_on_change_and_recovery_only(monkeypatch):
    cfg = _basket({"trend_filter": {"enabled": True, "index_symbol": "KS200", "ma_days": 200}})
    events = MagicMock()
    monkeypatch.setattr("core.cycle_observability.record_cycle_event", events)
    first = _make(cfg, closes=None)
    first.overlay_decision()
    again = _make(cfg, closes=None)
    again.overlay_decision()
    assert [c.args[0] for c in events.call_args_list] == ["OVERLAY_DATA_ISSUE"]
    recovered = _make(cfg, closes=[100.] * 220)
    recovered.overlay_decision()
    assert [c.args[0] for c in events.call_args_list] == ["OVERLAY_DATA_ISSUE", "OVERLAY_DATA_RECOVERED"]


class TestTrendFilter:
    overlays = {"trend_filter": {"enabled": True, "index_symbol": "KS200", "ma_days": 200, "band": 0.02, "off_scale": 0.5}}

    def test_below_ma_halves_target_and_saves_state(self, _isolated_state):
        closes = [100.0] * 199 + [90.0]           # 마지막 종가가 200일선 -10%
        rb = _make(_basket(self.overlays), closes)
        with _patch_snapshots(rb):
            decision = rb.overlay_decision()
        assert decision.trend_below is True and decision.scale == pytest.approx(0.5)
        assert rb._stock_fraction() == pytest.approx(0.3)
        assert rb.data_collector.calls[0][0] == "KS200"
        state = load_overlay_state("t", mode="paper")
        assert state["scale"] == pytest.approx(0.5) and state["trend_below"] is True
        # 같은 인스턴스에서는 한 번만 계산한다(plan→execute 사이클 내 동일 값)
        assert rb.overlay_decision() is decision and len(rb.data_collector.calls) == 1

    def test_above_ma_keeps_design(self):
        closes = [100.0] * 199 + [105.0]
        rb = _make(_basket(self.overlays), closes)
        with _patch_snapshots(rb):
            assert rb._stock_fraction() == pytest.approx(0.6)
        assert rb.overlay_decision().reasons == []

    def test_hysteresis_uses_previous_state_file(self):
        # 직전 실행이 '아래' 상태를 남겼고, 오늘은 선 +1% (band 2% 안) → 아래 유지
        save_overlay_state("t", OverlayDecision(scale=0.5, trend_below=True))
        closes = [100.0] * 199 + [101.0]
        rb = _make(_basket(self.overlays), closes)
        with _patch_snapshots(rb):
            assert rb._stock_fraction() == pytest.approx(0.3)

    def test_missing_index_data_keeps_previous_state_and_flags(self):
        save_overlay_state("t", OverlayDecision(scale=0.5, trend_below=True))
        rb = _make(_basket(self.overlays), closes=None)
        with _patch_snapshots(rb):
            decision = rb.overlay_decision()
        assert decision.scale == pytest.approx(0.5)
        # 종가가 아예 없으면 '200일치에 못 미침'이 아니라 '못 받았거나 오래됨'으로 적는다.
        # 오래된 자료라 비었는데 일수가 모자란다고 쓰면 원인을 엉뚱한 데서 찾게 된다(2026-09-23).
        assert decision.data_issues and "못 받았거나 오래됨" in decision.data_issues[0]

    def test_missing_last_close_cannot_look_like_a_trend_recovery(self):
        save_overlay_state("t", OverlayDecision(scale=0.5, trend_below=True))
        rb = _make(_basket(self.overlays), [100.] * 199 + [110., float("nan")])
        with _patch_snapshots(rb):
            decision = rb.overlay_decision()
        assert decision.scale == .5
        assert decision.data_issues

    def test_today_bar_is_excluded(self):
        """오늘 날짜 봉은 전일까지의 정보가 아니므로 제외한다."""
        from datetime import datetime
        closes = [100.0] * 200 + [50.0]
        rb = _make(_basket(self.overlays), closes)
        today = datetime.now(_KST).strftime("%Y-%m-%d")
        dates = list(pd.bdate_range(end=_previous_session(), periods=200)) + [pd.Timestamp(today)]
        rb.data_collector.fetch_korean_stock = lambda symbol, start_date=None, end_date=None: pd.DataFrame({"date": dates, "close": closes})
        got = rb._fetch_index_closes("KS200", 200)
        assert got[-1] == 100.0 and len(got) == 200


class TestDrawdownGuard:
    overlays = {"drawdown_guard": {"enabled": True, "trigger": -0.10, "release": -0.05, "scale": 0.5}}

    def test_deep_drawdown_halves_and_diagnose_reports_both_fractions(self):
        rb = _make(_basket(self.overlays), closes=None, cumulative=[0.0, 3.0, -8.0, -12.0])
        rb._fetch_current_prices = MagicMock(return_value={"005930": 70_000.0})
        rb.portfolio_mgr.get_portfolio_summary = MagicMock(return_value={"total_value": 1_000_000.0, "cash": 400_000.0})
        rb.get_current_weights = MagicMock(return_value={"005930": 0.6})
        with _patch_snapshots(rb):
            diag = rb.diagnose_deployment()
        assert diag["base_stock_fraction"] == pytest.approx(0.6)
        assert diag["design_fraction"] == pytest.approx(0.3)
        assert diag["overlay"]["drawdown_active"] is True
        assert diag["overlay"]["drawdown"] == pytest.approx((1 - 0.12) / 1.03 - 1, abs=1e-4)

    def test_recovery_releases(self):
        save_overlay_state("t", OverlayDecision(scale=0.5, drawdown_active=True))
        rb = _make(_basket(self.overlays), closes=None, cumulative=[0.0, 10.0, 5.0, 6.0])
        with _patch_snapshots(rb):
            assert rb._stock_fraction() == pytest.approx(0.6)   # 낙폭 -3.6% → -5% 안 → 해제


def test_defensive_etf_is_retained_and_gets_released_equity_allocation():
    cfg = _basket({"combination": "minimum", "defensive_symbol": "357870",
                   "trend_filter": {"enabled": True}, "drawdown_guard": {"enabled": True}}, target=.95)
    cfg["holdings"] = {"069500": .5, "357870": .5}
    rb = _make(cfg, closes=[100.]*199+[90.], cumulative=[0., -12.])
    with _patch_snapshots(rb):
        assert rb.overlay_decision().scale == .5
        assert rb._stock_fraction() == pytest.approx(.95)
        targets = rb.get_target_weights()
        assert targets == pytest.approx({"069500": .25, "357870": .75})
        assert targets["357870"] * rb._stock_fraction() == pytest.approx(.7125)


def test_future_index_bar_and_unsorted_rows_cannot_change_signal():
    cfg = _basket({"trend_filter": {"enabled": True, "ma_days": 200}})
    rb = _make(cfg, closes=[])
    from datetime import datetime, timedelta
    future = datetime.now() + timedelta(days=2)
    dates = list(pd.date_range(end=_previous_session(), periods=200, freq="B")) + [future]
    frame = pd.DataFrame({"date":dates,"close":[100.]*200 + [10000.]})
    rb.data_collector.fetch_korean_stock = lambda *a: frame.iloc[::-1]
    assert rb._fetch_index_closes("KS200", 200) == [100.]*200


def test_nav_ignores_today_and_future_snapshots():
    cfg = _basket({"drawdown_guard": {"enabled": True}})
    rb = _make(cfg, closes=[], cumulative=[0., -12., 100.])
    from datetime import datetime, timedelta
    today = datetime.now(_KST).date()
    previous = _previous_session()
    rb._nav_frame["date"] = [previous-timedelta(days=1), previous, today]
    with _patch_snapshots(rb):
        assert rb.overlay_decision().drawdown_active is True


def test_stale_index_cannot_release_defensive_allocation():
    save_overlay_state("t", OverlayDecision(scale=.5, trend_below=True), mode="paper")
    rb = _make(_basket(TestTrendFilter.overlays), [100.] * 199 + [130.])
    stale = pd.DataFrame({"date": pd.bdate_range(end="2020-01-01", periods=200),
                          "close": [100.] * 199 + [130.]})
    rb.data_collector.fetch_korean_stock = lambda *args: stale
    decision = rb.overlay_decision()
    assert decision.scale == .5 and decision.trend_below is True
    assert any("기록이 필요함" in issue for issue in decision.data_issues)
    assert decision.source_dates["지수 종가"] == "2020-01-01"


@pytest.mark.parametrize("fault", ["missing_date", "invalid_date", "duplicate_date", "stale_date"])
def test_bad_nav_dates_cannot_hide_a_loss_or_release_guard(fault):
    save_overlay_state("t", OverlayDecision(scale=.5, drawdown_active=True), mode="paper")
    rb = _make(_basket(TestDrawdownGuard.overlays), None, [0., -12., 0.])
    if fault == "missing_date":
        rb._nav_frame = rb._nav_frame.drop(columns=["date"])
    elif fault == "invalid_date":
        rb._nav_frame["date"] = rb._nav_frame["date"].astype(object)
        rb._nav_frame.loc[1, "date"] = "잘못된 날짜"
    elif fault == "duplicate_date":
        rb._nav_frame.loc[1, "date"] = rb._nav_frame.loc[2, "date"]
    else:
        rb._nav_frame["date"] -= pd.Timedelta(days=30)
    with _patch_snapshots(rb):
        decision = rb.overlay_decision()
    assert decision.scale == .5 and decision.drawdown_active is True
    assert decision.data_issues


def test_previous_session_skips_weekend_and_configured_holiday():
    from datetime import datetime
    rb = _make(_basket(TestTrendFilter.overlays), [])
    # 월요일 8월 17일이 휴장일이라고 가정하면 화요일 판단의 종가는 금요일이다.
    with patch("core.basket_rebalancer.datetime") as clock, patch("core.trading_hours.TradingHours") as calendar:
        clock.now.return_value = datetime(2026, 8, 18, 9)
        calendar.return_value.is_trading_day.side_effect = lambda day: day.weekday() < 5 and day.day != 17
        assert str(rb._overlay_previous_session()) == "2026-08-14"


def test_cached_decision_is_recomputed_on_new_day():
    rb = _make(_basket(TestTrendFilter.overlays), [100.] * 199 + [130.])
    first = rb.overlay_decision()
    rb._overlay_evaluation_date = None
    assert rb.overlay_decision() is not first
    assert len(rb.data_collector.calls) == 2
