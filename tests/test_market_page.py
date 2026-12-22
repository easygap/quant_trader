"""오늘의 시장과 할 일이 화면과 알림에 이어지는지."""
from pathlib import Path

import pytest

from core import market_board, operations_desk
from core.weekly_report import build_weekly_opening
from monitoring import research_dashboard as page

ROOT = Path(__file__).resolve().parents[1]
TODO = {"kind": "check", "detail": "", "state": "soon"}
DESK = {
    "status": "ready", "today": "2026-12-22",
    "accounts": [{"key": "hold", "name": "대형주", "stance": {"now": "주식 60%를 유지합니다."}, "holdings": [{"symbol": "051910"}]},
                 {"key": "pocket", "name": "적립", "stance": {"now": "절반으로 줄였습니다."}, "holdings": []}],
    "todos": [{**TODO, "id": "dart-key", "kind": "owner", "title": "인증키 받기", "due": "2026-12-20", "days_left": -2, "state": "overdue"},
              {**TODO, "id": "watch:051910", "title": "LG화학: 손절 임박", "due": None, "days_left": None},
              {**TODO, "id": "drift:pocket", "title": "적립: 비중이 낮습니다", "due": None, "days_left": 1},
              {**TODO, "id": "krx", "title": "시세 확인", "due": "2026-12-23", "days_left": 1},
              {**TODO, "id": "later", "title": "먼 일", "due": "2027-03-12", "days_left": 80, "state": "open"}],
    "calendar": [{"date": "2026-12-25", "title": "휴장"}, {"date": "2027-01-08", "title": "먼 일정"}],
}


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setattr(market_board, "read_market_board", lambda: {"status": "ready", "headline": ["내림세"], "etf_sizes": {"1": 1}})
    monkeypatch.setattr(operations_desk, "read_desk", lambda mode: {"status": "ready", "mode": mode})


def test_page_data_joins_market_and_desk_without_internal_tables(ready):
    data = page.get_market_json()
    assert data["market"] == {"status": "ready", "headline": ["내림세"]} and data["desk"]["status"] == "ready"
    assert data["research_only"] is True


def test_one_broken_source_does_not_hide_the_other(ready, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(operations_desk, "read_desk", broken)
    data = page.get_market_json()
    assert data["market"]["status"] == "ready" and data["desk"] == {"status": "unavailable", "todos": [], "accounts": []}
    monkeypatch.setattr(market_board, "read_market_board", broken)
    assert page.get_market_json()["market"]["status"] == "unavailable"
    assert "secret" not in str(page.get_market_json())


def test_page_has_every_section_the_script_fills():
    html = (ROOT / "monitoring/templates/dashboard.html").read_text(encoding="utf-8")
    script = (ROOT / "monitoring/static/market.js").read_text(encoding="utf-8")
    import re
    ids = set(re.findall(r'\$\("([A-Za-z]+)"\)', script))
    assert ids and all(html.count(f'id="{name}"') == 1 for name in ids)
    for link in re.findall(r'<a href="#([a-z]+)"', html):
        assert f'id="{link}"' in html
    assert "/static/market.js" in html


def test_daily_alert_carries_only_what_needs_attention_today():
    assert operations_desk.daily_lines(DESK, "hold", general=True) == ["LG화학: 손절 임박", "시세 확인"]
    assert operations_desk.daily_lines(DESK, "pocket") == ["적립: 비중이 낮습니다"]


def test_weekly_opening_lists_overdue_work_first_and_skips_the_distant():
    fields = {f["name"]: f["value"] for f in operations_desk.weekly_fields(DESK)}
    assert fields["📌 할 일"].splitlines() == ["[기한 지남] 인증키 받기", "LG화학: 손절 임박", "적립: 비중이 낮습니다", "12월 23일까지: 시세 확인"]
    assert fields["🗓 일정"] == "12월 25일 휴장"
    assert fields["⚖️ 계좌 상태"].splitlines()[1] == "적립: 절반으로 줄였습니다."
    opening = build_weekly_opening(["내림세"], operations_desk.weekly_fields(DESK))
    assert [f["name"] for f in opening["fields"]][0] == "🧭 시장" and "내림세" in opening["text"]
    assert build_weekly_opening(None, []) is None


def test_weekly_market_lines_prefer_the_saved_board(ready, monkeypatch):
    import main
    monkeypatch.setattr(main, "_fetch_symbol_closes", lambda *a: pytest.fail("저장된 요약이 있으면 시세를 다시 받지 않는다"))
    assert main._build_market_board_lines(None) == ["내림세"]
    monkeypatch.setattr(market_board, "read_market_board", lambda: {"status": "stale"})
    monkeypatch.setattr(main, "_fetch_symbol_closes", lambda *a: {})
    from datetime import datetime
    assert main._build_market_board_lines(datetime(2026, 12, 22)) == []


def test_summary_names_the_best_and_worst_style_without_advice():
    style = lambda name, month: {"name": name, "returns": {"month": month}}
    lines = market_board.summary_lines({"headline": ["첫 문장"], "styles": [style("가", 1.0), style("나", -2.0), style("다", None)]})
    assert lines[0] == "첫 문장" and "'가'(+1.0%)" in lines[1] and "'나'(-2.0%)" in lines[1] and "갈아타지" in lines[1]
    assert market_board.summary_lines({"headline": ["첫 문장"], "styles": [style("가", 1.0)]}) == ["첫 문장"]


def test_no_registered_item_is_silently_missing_from_the_page_on_its_due_date():
    config = operations_desk.load_desk_config()
    for item in config["items"]:
        if item.get("done") and item["kind"] != "defect":
            continue
        desk = operations_desk.build_desk(config, today=operations_desk._date(item["due"]), holidays=set(), accounts=[])
        assert item["id"] in {row["id"] for part in ("todos", "exceptions", "defects") for row in desk[part]}
