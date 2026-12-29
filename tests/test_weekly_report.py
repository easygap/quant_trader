"""build_weekly_summary — 주간 요약 다이제스트 포맷터 단위 테스트(순수 함수)."""

from core.weekly_report import build_weekly_summary


def _eval(**over):
    base = {
        "verdict": "WAIT",
        "progress_days": 22,
        "min_trading_days": 60,
        "snapshot_coverage": 0.95,
        "metrics": {
            "nav_return_pct": -5.47,
            "benchmark_return_pct": 0.71,
            "execution_gap_pct": -2.04,
            "composition_gap_pct": -5.51,
            "total_gap_pct": -6.18,
        },
    }
    base.update(over)
    return base


def _fields(out):
    return {f["name"]: f["value"] for f in out["fields"]}


class TestBuildWeeklySummary:
    def test_title_has_verdict_and_basket(self):
        out = build_weekly_summary(basket_name="kr_diversified_hold", eval_result=_eval())
        assert "kr_diversified_hold" in out["title"]
        assert "검증 중" in out["title"]

    def test_performance_week_and_cumulative(self):
        out = build_weekly_summary(
            basket_name="b", eval_result=_eval(), week_nav_change_pct=-1.2,
        )
        perf = _fields(out)["💰 수익률"]
        assert "이번 주 -1.20%" in perf
        assert "누적 -5.47%" in perf

    def test_attribution_fields_present(self):
        f = _fields(build_weekly_summary(basket_name="b", eval_result=_eval()))
        assert "계좌 -5.47%, 코스피 +0.71%" in f["📊 코스피 대비"]
        assert "체결 -2.04%p" in f["🔎 차이가 난 이유"]
        assert "종목 구성 -5.51%p" in f["🔎 차이가 난 이유"]

    def test_progress_field(self):
        f = _fields(build_weekly_summary(basket_name="b", eval_result=_eval()))
        assert "22/60거래일" in f["📅 모의투자 검증"]
        assert "기록률 95%" in f["📅 모의투자 검증"]

    def test_event_counts_and_no_incident(self):
        f = _fields(build_weekly_summary(
            basket_name="b", eval_result=_eval(), missing_days=0, cycle_errors=0,
        ))
        assert "이상 없음" not in f["🛠 이번 주 운영"]
        assert "주문 거부는 확인 못 함" in f["🛠 이번 주 운영"]

    def test_event_counts_with_incidents(self):
        f = _fields(build_weekly_summary(
            basket_name="b", eval_result=_eval(), missing_days=1, cycle_errors=2,
        ))
        ev = f["🛠 이번 주 운영"]
        assert "기록 누락 1일" in ev and "실행 오류 2건" in ev
        assert "이상 없음" not in ev

    def test_missing_days_counts_distinct_not_events(self):
        # 하루 결측이 여러 SNAPSHOT_GAP 이벤트로 재경보돼도 '1일'로만 집계돼야 한다
        # (호출부가 고유 일수를 넘기는 계약을 포맷터 수준에서 못박음).
        f = _fields(build_weekly_summary(
            basket_name="b", eval_result=_eval(), missing_days=1, cycle_errors=0,
        ))
        assert "기록 누락 1일" in f["🛠 이번 주 운영"]

    def test_missing_week_change_omits_week_term(self):
        f = _fields(build_weekly_summary(basket_name="b", eval_result=_eval()))
        assert "이번 주" not in f["💰 수익률"]
        assert "누적 -5.47%" in f["💰 수익률"]

    def test_text_fallback_contains_fields(self):
        out = build_weekly_summary(basket_name="b", eval_result=_eval())
        for f in out["fields"]:
            assert f["value"] in out["text"]

    def test_missing_attribution_still_builds(self):
        out = build_weekly_summary(
            basket_name="b",
            eval_result={"verdict": "WAIT", "progress_days": 5, "min_trading_days": 60,
                         "snapshot_coverage": 1.0, "metrics": {"nav_return_pct": None}},
        )
        names = [f["name"] for f in out["fields"]]
        assert "🔎 차이가 난 이유" not in names  # 나눠 볼 데이터가 없으면 생략
        assert "🛠 이번 주 운영" in names        # 운영 칸은 항상


def test_weekly_summary_shows_money_weighted_return_next_to_twr():
    """적립 계좌: 시간가중(운용 규칙)과 넣은 돈 기준(금액가중)을 함께 보여 준다."""
    from core.weekly_report import build_weekly_summary

    out = build_weekly_summary(
        basket_name="kr_pocket",
        eval_result={"verdict": "WAIT", "metrics": {
            "nav_return_pct": -9.89, "money_weighted_return_pct": -9.81, "contributed_capital": 400_000.0,
        }},
    )
    perf = next(f for f in out["fields"] if f["name"] == "💰 수익률")["value"]
    assert "누적 -9.89%" in perf
    assert "투자원금 400,000원 기준 -9.81%" in perf


def test_weekly_summary_does_not_repeat_the_same_return_or_overshoot_progress():
    """입금이 없던 계좌는 수익률을 한 번만, 기준을 넘긴 검증 기간은 '134/60 (223%)' 대신 채웠다고 적는다."""
    from core.weekly_report import build_weekly_summary

    out = build_weekly_summary(
        basket_name="kr_diversified_hold",
        eval_result={"verdict": "PASS_CANDIDATE", "progress_days": 134, "min_trading_days": 60, "snapshot_coverage": 1.0,
                     "metrics": {"nav_return_pct": -14.84, "money_weighted_return_pct": -14.841, "contributed_capital": 10_000_000.0}},
    )
    fields = {f["name"]: f["value"] for f in out["fields"]}
    assert fields["💰 수익률"] == "누적 -14.84%"
    assert fields["📅 모의투자 검증"] == "134거래일 (기준 60일 충족) · 기록률 100%"


def test_money_weighted_metrics_match_modified_dietz():
    from datetime import date

    from core.basket_evaluation import money_weighted_metrics

    # 7/10 30만 원 시작, 8/26 10만 원 입금, 10/20 평가 365,267원
    flows = [(date(2026, 8, 26), 100_000.0)]
    m = money_weighted_metrics(300_000.0, flows, date(2026, 7, 10), date(2026, 10, 20), 365_267.0)
    weight = (date(2026, 10, 20) - date(2026, 8, 26)).days / (date(2026, 10, 20) - date(2026, 7, 10)).days
    expected = (365_267 - 400_000) / (300_000 + 100_000 * weight) * 100
    assert m["contributed_capital"] == 400_000.0
    assert abs(m["money_weighted_return_pct"] - expected) < 1e-9
    # 입금이 없으면 단순 수익률과 같다
    plain = money_weighted_metrics(10_000_000.0, [], date(2026, 6, 10), date(2026, 10, 20), 8_647_654.0)
    assert abs(plain["money_weighted_return_pct"] - (8_647_654 / 10_000_000 - 1) * 100) < 1e-9
    assert money_weighted_metrics(300_000.0, [], date(2026, 7, 10), date(2026, 10, 20), None)["money_weighted_return_pct"] is None


def test_the_log_keeps_the_line_the_scheduled_task_searches_for(tmp_path, monkeypatch):
    """예약 작업은 로그에서 '주간 요약 — <바스켓>'을 찾는다. 디스코드 제목을 고쳐도 이 줄은 남아야 한다."""
    from loguru import logger

    import database.models as models
    import main

    monkeypatch.setenv("QUANT_DB_PATH", str(tmp_path / "weekly.db"))
    monkeypatch.setattr("config.config_loader.Config._instance", None)
    for field in ("_engine", "_ScopedSession", "_SessionFactory"):
        monkeypatch.setattr(models, field, None)
    sent, lines = [], []
    monkeypatch.setattr("core.notifier.Notifier", lambda config: type("Fake", (), {
        "send_embed": lambda self, title, text, fields: sent.append(title)})())
    monkeypatch.setattr("core.basket_rebalancer.BasketRebalancer.get_enabled_baskets", lambda: ["kr_pocket"])
    monkeypatch.setattr("core.basket_evaluation.collect_basket_paper_evaluation", lambda **_: (_eval(), "kr_pocket"))
    monkeypatch.setattr("core.operations_desk.read_desk", lambda *a, **k: {"accounts": [], "todos": [], "calendar": []})
    monkeypatch.setattr(main, "_build_market_board_lines", lambda now: [])
    sink = logger.add(lambda message: lines.append(str(message)), format="{message}")
    try:
        assert main.run_weekly_report() == 0
    finally:
        logger.remove(sink)
        if models._engine:
            models._engine.dispose()
    assert sum("주간 요약 — kr_pocket" in line for line in lines) == 1
    assert len(sent) == 1 and "—" not in sent[0]
