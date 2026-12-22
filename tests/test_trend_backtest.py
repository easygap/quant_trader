"""추세 배분 과거 검증: 계산이 맞는지, 앞날 정보를 쓰지 않는지, 자료가 멀쩡한지."""
import datetime as dt

import numpy as np
import pandas as pd
import pytest

from core.allocation_sim import INCOME_TAX, TREND_LOOKBACKS, simulate, trend_scores
from tools import fetch_trend_history as history
from tools import trend_allocation_backtest as bt


def market(days=1500, columns=5, seed=1):
    """평일만 있는 날짜와 무작위 가격. 마지막 열은 매일 조금씩 오르는 CD다."""
    rng = np.random.default_rng(seed)
    dates, day = [], dt.date(2003, 12, 1)
    while len(dates) < days:
        if day.weekday() < 5:
            dates.append(day.isoformat())
        day += dt.timedelta(days=1)
    risky = np.cumprod(1 + rng.normal(0.0003, 0.01, (days, columns - 1)), axis=0)
    return np.column_stack([risky, np.cumprod(np.full(days, 1 + 0.03 / 252))]), dates


class TestSimulation:
    def test_holding_one_asset_matches_it(self):
        prices, _ = market()
        run = simulate("x", prices, 10, lambda t, nav: [1, 0, 0, 0, 0], taxable=[False] * 5, cost=0, idle=0)
        assert run.nav == pytest.approx(prices[10:, 0] / prices[10, 0])
        assert run.trades == 1

    def test_daily_rebalancing_matches_weighted_returns(self):
        prices, _ = market()
        weight = np.array([0.2, 0.2, 0.2, 0.2, 0.2])
        run = simulate("x", prices, 10, lambda t, nav: weight.tolist(), taxable=[False] * 5, cost=0, idle=0, band=0)
        daily = prices[11:] / prices[10:-1] - 1
        assert run.nav[1:] == pytest.approx(np.cumprod(1 + daily @ weight))

    def test_gain_is_taxed_once_when_sold(self):
        prices = np.ones((4, 2))
        prices[2:, 0] = 2.0
        plan = [[1, 0], [1, 0], [0, 1], [0, 1]]
        run = simulate("x", prices, 0, lambda t, nav: plan[t], taxable=[True, True], cost=0, idle=0)
        assert run.nav[-1] == pytest.approx(2 - INCOME_TAX)
        free = simulate("x", prices, 0, lambda t, nav: plan[t], taxable=[False, False], cost=0, idle=0)
        assert free.nav[-1] == pytest.approx(2.0)

    def test_loss_is_not_deducted(self):
        prices = np.ones((4, 2))
        prices[2:, 0] = 0.5
        plan = [[1, 0], [1, 0], [0, 1], [0, 1]]
        run = simulate("x", prices, 0, lambda t, nav: plan[t], taxable=[True, True], cost=0, idle=0)
        assert run.nav[-1] == pytest.approx(0.5) and run.tax == 0

    def test_never_spends_more_than_it_has(self):
        prices, dates = market()
        run = bt.run_trend("x", prices, dates, 300, taxable=[False, True, True, True, True])
        assert (1 - run.weights.sum(axis=1)).min() > -1e-9


def path(*segments):
    """(거래일 수, 하루 수익률) 구간을 이어 붙인 종가."""
    return 100.0 * np.cumprod(np.concatenate([[1.0], *(np.full(days, 1.0 + daily) for days, daily in segments)]))


class TestTrendScore:
    cash = path((260, 0.0001))

    def score(self, *assets):
        return trend_scores(np.column_stack(assets), self.cash, TREND_LOOKBACKS)[0].round(4).tolist()

    def test_counts_the_periods_that_beat_cash(self):
        assert self.score(path((260, 0.001)), path((260, -0.001)), path((200, 0.004), (60, -0.002)),
                          path((134, -0.003), (126, 0.001))) == [1.0, 0.0, 0.6667, 0.6667]

    def test_beating_zero_is_not_enough(self):
        assert self.score(path((260, 0.00005))) == [0.0]

    @pytest.mark.parametrize("broken", [np.full(261, np.nan), np.zeros(261), np.full(100, 1.0)])
    def test_missing_or_broken_prices_raise(self, broken):
        with pytest.raises(ValueError):
            trend_scores(broken[:, None], self.cash[: len(broken)], TREND_LOOKBACKS)


class TestNoLookAhead:
    def test_future_prices_do_not_change_past_targets(self):
        prices, dates = market()
        before = bt.trend_targets(prices, dates, 300)
        changed = prices.copy()
        changed[900:] *= np.random.default_rng(5).uniform(0.5, 1.5, changed[900:].shape)
        after = bt.trend_targets(changed, dates, 300)
        assert before[:901] == pytest.approx(after[:901])
        assert not np.allclose(before[930:], after[930:])

    def test_decides_once_a_month_on_the_chosen_day(self):
        _, dates = market(400)
        days = bt.decision_days(dates, 0)
        assert [dates[i][:7] for i in days[1:]] == sorted({d[:7] for d in dates} - {dates[0][:7]})
        assert all(dates[i - 1][:7] != dates[i][:7] for i in days[1:])
        third = bt.decision_days(dates, 0, offset=2)
        assert third[1] == days[1] + 2

    def test_targets_add_up_to_one(self):
        prices, dates = market()
        for base in (bt.equal_base, bt.inverse_volatility_base):
            table = bt.trend_targets(prices, dates, 300, base_of=base)
            assert table[300:].sum(axis=1) == pytest.approx(np.ones(len(dates) - 300))
            assert table.min() >= 0


def test_inverse_volatility_cap_spreads_the_excess():
    steps = np.tile([1.0, -1.0], 100)[:, None] * np.array([0.0005, 0.01, 0.01, 0.01, 0.01])
    weights = bt.inverse_volatility_base(np.cumprod(1 + steps, axis=0))
    assert weights[0] == pytest.approx(0.35) and weights[1:] == pytest.approx([0.1625] * 4, rel=0.02)


def test_full_evaluation_judges_every_criterion():
    prices, dates = market(6000, columns=len(bt.ASSETS) + len(bt.EXTRA) + 1)
    out = bt.evaluate(prices, prices[:, 0] * 300, dates, quick=False)
    assert len(out["verdict"]["trend"]) == 7 and len(out["verdict"]["fixed"]) == 6
    assert len(out["settings"]) == 48 and len(out["offsets"]) == 21 and len(out["swaps"]) == 5
    assert all(isinstance(v, (bool, np.bool_)) for v in out["verdict"]["trend"].values())
    average = out["strategies"]["same_average"]["average_weights"]
    assert average == pytest.approx(out["strategies"]["trend"]["average_weights"], abs=0.02)


class TestHistory:
    def parts(self):
        calendar = pd.bdate_range("2003-12-01", "2026-12-21")
        rng = np.random.default_rng(3)

        def walk(start=100.0, vol=0.01, begin="2003-12-01"):
            days = calendar[calendar >= begin]
            return pd.Series(start * np.cumprod(1 + rng.normal(0.0002, vol, len(days))), index=days)

        index = walk()
        months = pd.date_range("2003-11-30", "2026-12-31", freq="ME")
        rate = pd.Series(3.0, index=months)
        etf = index[index.index >= "2014-10-02"] * 2
        return {"KS200": index, "KRW=X": walk(1100, 0.004), "SPY": walk(), "EFA": walk(), "IEF": walk(vol=0.004),
                "GC=F": walk(), "148070.KS": walk(vol=0.003, begin="2011-10-20"), "069500": etf,
                "360750": walk(begin="2020-08-07"), "411060": walk(begin="2021-12-15"),
                "148070": walk(vol=0.003, begin="2014-10-02"), "305080": walk(begin="2018-08-30"),
                "KR10Y": rate, "KR3M": rate, "US3M": rate}

    def test_foreign_prices_arrive_a_day_late(self):
        parts = self.parts()
        frame = history.build(parts)
        won = (parts["SPY"] * parts["KRW=X"]).pct_change()
        mine = frame["US"].pct_change()
        window = slice("2005-01-01", "2019-12-31")
        monday_free = mine[window][mine[window].index.dayofweek > 0]
        assert monday_free.corr(won.shift(1)[monday_free.index]) > 0.99
        assert abs(monday_free.corr(won[monday_free.index])) < 0.1

    def test_no_gaps_and_passes_the_check(self):
        parts = self.parts()
        frame = history.build(parts)
        assert not frame.isna().any().any()
        assert history.check(frame, parts["KS200"]) == []

    def test_check_catches_a_hole_in_the_data(self):
        parts = self.parts()
        etf = parts["069500"]
        parts["069500"] = etf[(etf.index < "2016-02-01") | (etf.index > "2017-11-30")]
        problems = history.check(history.build(parts), parts["KS200"])
        assert any(p.startswith("KR") for p in problems)

    def test_one_day_exchange_rate_errors_are_dropped(self):
        fx = pd.Series([1100.0, 1101.0, 1300.0, 1102.0, 1200.0, 1201.0], index=pd.bdate_range("2020-01-01", periods=6))
        assert history.clean_fx(fx).tolist() == [1100.0, 1101.0, 1102.0, 1200.0, 1201.0]
