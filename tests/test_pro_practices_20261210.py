"""정책 기준 성과 분해·충격 시나리오·시장 국면판 테스트 (2026-12-10)."""
from datetime import date, timedelta

import pytest

from core.market_regime_board import (
    build_regime_board, format_regime_board, leadership, stress_level, trend_votes,
)
from core.policy_benchmark import (
    active_risk, attribution, format_attribution, policy_daily_returns,
    policy_return_pct, policy_weights,
)
from core.stress_scenarios import format_stress, replay_window_returns, run_stress
from core.weekly_report import build_weekly_summary


# ── 정책 기준 ──────────────────────────────────────────────────────────

HOLD = {"holdings": {"005930": 1, "005380": 1, "105560": 1}}
POCKET = {
    "holdings": {"069500": 0.475, "357870": 0.475},
    "overlays": {"defensive_symbol": "357870"},
}


def test_policy_weights_puts_equity_share_into_index_etf():
    assert policy_weights(HOLD, 0.6) == {"069500": pytest.approx(0.6)}


def test_policy_weights_keeps_defensive_share_as_defensive():
    weights = policy_weights(POCKET, 0.95)
    assert weights["357870"] == pytest.approx(0.475)
    assert weights["069500"] == pytest.approx(0.475)


def test_policy_weights_respects_configured_equity_benchmark():
    cfg = {**HOLD, "benchmark": {"equity_symbol": "102110"}}
    assert set(policy_weights(cfg, 0.6)) == {"102110"}


def test_policy_weights_empty_when_nothing_to_hold():
    assert policy_weights({"holdings": {}}, 0.6) == {}
    assert policy_weights(HOLD, 0.0) == {}


def test_policy_return_requires_every_symbol():
    weights = {"069500": 0.6}
    assert policy_return_pct(weights, {"069500": -10.0}) == pytest.approx(-6.0)
    assert policy_return_pct(weights, {"069500": None}) is None
    assert policy_return_pct({}, {"069500": 1.0}) is None


def test_attribution_effects_add_up_to_total_vs_market():
    effects = attribution(actual_pct=-8.0, design_pct=-7.0, policy_pct=-6.0, market_pct=-10.0)
    assert effects["allocation_effect_pct"] == pytest.approx(4.0)
    assert effects["selection_effect_pct"] == pytest.approx(-1.0)
    assert effects["execution_effect_pct"] == pytest.approx(-1.0)
    total = sum(effects[k] for k in ("allocation_effect_pct", "selection_effect_pct", "execution_effect_pct"))
    assert total == pytest.approx(effects["total_vs_market_pct"])


def test_attribution_leaves_unknown_effects_empty():
    effects = attribution(actual_pct=-8.0, design_pct=None, policy_pct=-6.0, market_pct=None)
    assert effects["selection_effect_pct"] is None
    assert effects["execution_effect_pct"] is None
    assert effects["active_return_pct"] == pytest.approx(-2.0)


def test_policy_daily_returns_skips_days_without_both_closes():
    d = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
    closes = {"069500": {d[0]: 100.0, d[1]: 110.0}}
    out = policy_daily_returns(d, {"069500": 0.5}, closes)
    assert out == [(d[1], pytest.approx(5.0))]


def test_active_risk_needs_twenty_days_and_reports_years_for_t2():
    assert active_risk([(0.1, 0.0)] * 19)["tracking_error_pct"] is None
    pairs = [(0.05 + (1.0 if i % 2 else -1.0), 0.0) for i in range(252)]
    risk = active_risk(pairs)
    assert risk["observations"] == 252
    assert risk["information_ratio"] > 0
    assert risk["years_for_t2"] == pytest.approx(4 / risk["information_ratio"] ** 2, rel=0.05)


def test_format_attribution_lines():
    metrics = {"attribution_nav_pct": -8.0, "policy_return_pct": -6.0, "market_return_pct": -10.0,
               **attribution(-8.0, -7.0, -6.0, -10.0),
               "active_risk": {"observations": 30, "active_return_annual_pct": -3.0, "tracking_error_pct": 5.0,
                               "information_ratio": -0.6, "t_stat": -0.2, "years_for_t2": None}}
    lines = format_attribution(metrics, policy_label="069500 60% + 현금 40%", market_label="069500")
    assert lines[0].startswith("계좌 -8.00% · 정책 기준(069500 60% + 현금 40%) -6.00%")
    assert "비중 +4.00%p" in lines[1] and "실행 -1.00%p" in lines[1]
    assert "추적오차 5.0%" in lines[2]
    assert format_attribution({"nav_return_pct": 1.0}, policy_label="x") == []


# ── 충격 시나리오 ──────────────────────────────────────────────────────

POSITIONS = [
    {"symbol": "005930", "quantity": 10, "price": 100_000},   # 1,000,000 (반도체)
    {"symbol": "105560", "quantity": 5, "price": 100_000},    # 500,000
    {"symbol": "357870", "quantity": 1, "price": 500_000},    # 500,000 (방어)
]


def _by_key(report):
    return {row["key"]: row for row in report["scenarios"]}


def test_uniform_shock_leaves_cash_and_defensive_untouched():
    report = run_stress(POSITIONS, 1_000_000, defensive={"357870"},
                        scenarios=[{"key": "x", "name": "x", "kind": "uniform", "equity": -0.10}])
    row = _by_key(report)["x"]
    assert report["nav"] == 3_000_000
    assert row["loss"] == -150_000
    assert row["loss_pct"] == pytest.approx(-5.0)


def test_semis_shock_hits_semis_harder_and_blends_index_etfs():
    positions = POSITIONS + [{"symbol": "069500", "quantity": 1, "price": 1_000_000}]
    report = run_stress(positions, 0, defensive={"357870"}, index_etfs={"069500"}, semis_share=0.5,
                        scenarios=[{"key": "s", "name": "s", "kind": "semis", "semis": -0.5, "other": -0.2}])
    # 005930 -500,000 / 105560 -100,000 / 069500 -(0.5*0.5+0.5*0.2)=-35% → -350,000
    assert _by_key(report)["s"]["loss"] == -950_000


def test_single_name_shock_targets_largest_risky_position():
    report = run_stress(POSITIONS, 0, defensive={"357870"},
                        scenarios=[{"key": "one", "name": "one", "kind": "single", "shock": -0.3}])
    assert report["largest_position"] == "005930"
    assert _by_key(report)["one"]["loss"] == -300_000


def test_replay_without_data_is_reported_not_guessed():
    report = run_stress(POSITIONS, 0, defensive={"357870"},
                        scenarios=[{"key": "r", "name": "r", "kind": "replay"}],
                        replay_returns={"r": {"005930": -0.4}})
    row = _by_key(report)["r"]
    assert row["available"] is False
    assert row["missing"] == ["105560"]
    assert "자료 부족" in format_stress(report)[0]


def test_rebuy_to_target_and_funding():
    report = run_stress(POSITIONS, 100_000, target_stock_fraction=0.75, defensive={"357870"},
                        scenarios=[{"key": "g", "name": "g", "kind": "uniform", "equity": -0.5}])
    row = _by_key(report)["g"]
    # 충격 뒤 NAV 100,000 + 750,000 + 500,000 = 1,350,000, 목표 주식 1,012,500 → 262,500 필요
    assert row["rebuy_to_target"] == 262_500
    assert row["rebuy_funded"] is True   # 현금 + 방어 자산 600,000
    poor = run_stress(POSITIONS[:2], 0, target_stock_fraction=1.0,
                      scenarios=[{"key": "g", "name": "g", "kind": "uniform", "equity": -0.5}])
    assert _by_key(poor)["g"]["rebuy_to_target"] == 0


def test_replay_window_returns_uses_first_and_last_close_inside_window():
    d0 = date(2026, 6, 22)
    closes = {"069500": {d0 - timedelta(days=1): 1.0, d0: 100.0, d0 + timedelta(days=10): 60.0,
                         d0 + timedelta(days=200): 1.0},
              "thin": {d0: 1.0}}
    out = replay_window_returns(closes, d0, d0 + timedelta(days=30))
    assert out == {"069500": pytest.approx(-0.4)}


def test_format_stress_mentions_rebuy_only_when_needed():
    report = run_stress(POSITIONS, 1_000_000, target_stock_fraction=0.4, defensive={"357870"},
                        scenarios=[{"key": "x", "name": "하루 -10%", "kind": "uniform", "equity": -0.10}])
    line = format_stress(report)[0]
    assert line.startswith("하루 -10%: -150,000원 (-5.0%)")
    assert "매수 필요" not in line   # 충격 뒤 주식 47.4% — 목표 40%보다 높다
    report = run_stress(POSITIONS, 1_000_000, target_stock_fraction=0.6, defensive={"357870"},
                        scenarios=[{"key": "x", "name": "x", "kind": "uniform", "equity": -0.10}])
    assert "매수 필요(현금 있음)" in format_stress(report)[0]


# ── 시장 국면판 ────────────────────────────────────────────────────────

def _series(n, start=100.0, step=0.001):
    out = [start]
    for _ in range(n - 1):
        out.append(out[-1] * (1 + step))
    return out


def test_trend_votes_up_down_and_insufficient():
    assert trend_votes(_series(300, step=0.002))["label"] == "상승 추세"
    assert trend_votes(_series(300, step=-0.002))["label"] == "하락 추세"
    short = trend_votes(_series(60))
    assert short["total"] < 4 and short["label"].startswith("판단 보류")


def test_trend_votes_mixed_when_long_up_short_down():
    closes = _series(260, step=0.003) + _series(40, start=_series(260, step=0.003)[-1], step=-0.006)[1:]
    assert trend_votes(closes)["label"] == "혼조"


def test_stress_level_rises_with_drawdown():
    assert stress_level(_series(30))["level"] is None
    assert stress_level(_series(300, step=0.001))["level"] == 0
    crash = _series(250, step=0.001) + _series(60, start=_series(250, step=0.001)[-1], step=-0.009)[1:]
    level = stress_level(crash)
    assert level["drawdown_pct"] < -40
    assert level["level"] == 3 and level["name"] == "위기"


def test_stress_level_flags_volatility_spike_without_drawdown():
    calm = [100.0]
    for i in range(259):
        calm.append(calm[-1] * (1.005 if i % 2 else 0.996))
    wild = calm[:]
    for i in range(20):
        wild.append(wild[-1] * (1.03 if i % 2 else 0.975))
    level = stress_level(wild)
    assert level["drawdown_pct"] > -10
    assert level["level"] >= 1
    assert level["volatility_ratio"] >= 1.5


RESEARCH = {
    "as_of": "2026-12-09", "status": "ready", "ranking_horizon": 60,
    "breadth": [{"cohort": "sector_etfs", "above_sma60_pct": 20.0}],
    "observations": [
        {"symbol": "A", "name": "헬스케어", "cohort": "sector_etfs", "rank": 1, "volatility_20d_pct": 30.0,
         "horizons": {"60": {"excess_pct": 22.6, "return_pct": -4.0}, "120": {"return_pct": 10.0}}},
        {"symbol": "B", "name": "반도체", "cohort": "sector_etfs", "rank": 2, "volatility_20d_pct": 82.0,
         "horizons": {"60": {"excess_pct": -7.8, "return_pct": -34.0}, "120": {"return_pct": -20.0}}},
        {"symbol": "C", "name": "조선", "cohort": "sector_etfs", "rank": 3, "volatility_20d_pct": 40.0,
         "horizons": {"60": {"excess_pct": -9.0, "return_pct": -36.0}, "120": {"return_pct": 75.0}}},
        {"symbol": "X", "name": "개별", "cohort": "basket_equities", "rank": 1, "volatility_20d_pct": 90.0,
         "horizons": {"60": {"excess_pct": 50.0}, "120": {"return_pct": 200.0}}},
    ],
}


def test_leadership_separates_run_up_from_volatility():
    lead = leadership(RESEARCH)
    assert [r["name"] for r in lead["leaders"]] == ["헬스케어", "반도체", "조선"]
    assert [r["name"] for r in lead["overheated"]] == ["조선"]      # 120일 +75%
    assert [r["name"] for r in lead["volatile"]] == ["반도체"]      # 떨어지는 중이라도 변동성만 표시
    assert leadership(None)["available"] is False


def test_regime_board_is_research_only_and_says_so():
    board = build_regime_board(_series(300, step=-0.002), as_of="2026-12-10", market_research=RESEARCH)
    assert board["research_only"] is True
    lines = format_regime_board(board)
    assert lines[0].startswith("KODEX 200 2026-12-10: 하락 추세")
    assert any(line.startswith("급등 업종: 조선") for line in lines)
    assert any("변동성 큰 업종: 반도체 82%" in line for line in lines)
    assert lines[-1].startswith("※ 참고용")


# ── 주간 보고 배선 ─────────────────────────────────────────────────────

def test_weekly_summary_includes_policy_stress_and_market_fields():
    metrics = {"nav_return_pct": -8.0, "attribution_nav_pct": -8.0, "policy_return_pct": -6.0,
               "market_return_pct": -10.0, "policy_weights": {"069500": 0.6}, "market_symbol": "069500",
               **attribution(-8.0, -7.0, -6.0, -10.0)}
    summary = build_weekly_summary(
        basket_name="kr_diversified_hold", eval_result={"verdict": "WAIT", "metrics": metrics},
        stress_lines=["하루 -10%: -1원"], market_lines=["KODEX 200: 하락 추세"],
    )
    names = {f["name"]: f["value"] for f in summary["fields"]}
    assert "069500 60% + 현금 40%" in names["🎯 정책 기준 대비"]
    assert "\n" in names["🎯 정책 기준 대비"]
    assert names["🧯 충격 시나리오(지금 보유 기준)"] == "하루 -10%: -1원"
    assert names["🧭 시장 국면"] == "KODEX 200: 하락 추세"


def test_weekly_summary_without_new_inputs_has_no_new_fields():
    summary = build_weekly_summary(basket_name="b", eval_result={"verdict": "WAIT", "metrics": {}})
    names = {f["name"] for f in summary["fields"]}
    assert not names & {"🎯 정책 기준 대비", "🧯 충격 시나리오(지금 보유 기준)", "🧭 시장 국면"}


def test_policy_label_keeps_half_percent_weights():
    from core.policy_benchmark import policy_label

    assert policy_label({"069500": 0.475, "357870": 0.475}) == "069500 47.5% + 357870 47.5% + 현금 5%"
    assert policy_label({"069500": 0.6}) == "069500 60% + 현금 40%"
    assert policy_label({"069500": 1.0}) == "069500 100% + 현금 0%"


def test_format_attribution_never_prints_minus_zero():
    metrics = {"attribution_nav_pct": -3.44, "policy_return_pct": -6.29, "market_return_pct": -13.76,
               "allocation_effect_pct": 7.47, "selection_effect_pct": -0.0004, "execution_effect_pct": 2.85,
               "active_risk": {"observations": 37, "active_return_annual_pct": -0.04, "tracking_error_pct": 16.4,
                               "information_ratio": -0.001, "t_stat": 0.0, "years_for_t2": None}}
    text = "\n".join(format_attribution(metrics, policy_label="x"))

    assert "종목 +0.00%p" in text
    assert "연환산 +0.0%p" in text and "정보비율 +0.00" in text
    assert "-0.0" not in text


def test_weekly_and_evaluation_use_the_same_policy_label():
    m = {"policy_return_pct": -6.29, "attribution_nav_pct": -3.44, "market_return_pct": -13.76,
         "policy_weights": {"069500": 0.475, "357870": 0.475}, "market_symbol": "069500"}
    summary = build_weekly_summary(basket_name="kr_pocket", eval_result={"verdict": "WAIT", "metrics": m})
    field = next(f for f in summary["fields"] if f["name"] == "🎯 정책 기준 대비")
    assert "정책 기준(069500 47.5% + 357870 47.5% + 현금 5%)" in field["value"]
