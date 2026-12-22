"""주간 요약 리포트 — 판단 주기(주 1회)에 맞춘 다이제스트.

한 달 운영 리뷰(docs/PAPER_MONTH1_REVIEW_AND_PLAN.md P1-7)의 배경: 일일 숫자는
노이즈가 커서 매일 판단하기엔 부적합하다. 주간 요약은 (1) 주간·누적 성과, (2) 성과
귀속(실행 격차/구성 격차 — CLI에만 있던 P1-4 분석을 오너에게 주간 푸시), (3) 일정
대비 진행률·커버리지, (4) 주간 운영 이벤트(결측·스킵·오류)를 한 장으로 모은다.

build_weekly_summary는 순수 함수다 — 입력(평가결과·주간 NAV 변화·이벤트 카운트)을
받아 Discord embed 필드 목록과 텍스트 폴백을 만든다. 데이터 수집은 호출부(main.py
run_weekly_report)가 담당한다.
"""

from __future__ import annotations

from typing import Any

from core.basket_evaluation import progress_label


def build_weekly_opening(market_lines: list[str] | None, desk_fields: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """주간 보고 맨 앞에 보내는 시장 요약, 계좌 상태, 할 일, 일정. 넣을 게 없으면 None."""
    fields = [{"name": "🧭 시장", "value": "\n".join(market_lines)[:1000], "inline": False}] if market_lines else []
    fields += desk_fields or []
    if not fields:
        return None
    title = "🗞 이번 주 시장과 할 일"
    return {"title": title, "fields": fields, "text": "\n".join([title] + [f"{f['name']}: {f['value']}" for f in fields])}


def build_weekly_summary(
    *,
    basket_name: str,
    eval_result: dict[str, Any],
    week_nav_change_pct: float | None = None,
    missing_days: int = 0,
    cycle_errors: int = 0,
    regime: dict[str, Any] | None = None,
    risk: dict[str, Any] | None = None,
    reconstructed_days: int = 0,
    regime_note: str | None = None,
    stress_lines: list[str] | None = None,
) -> dict[str, Any]:
    """주간 다이제스트를 만든다(순수 함수).

    missing_days: 이번 주(최근 영업일) 스냅샷이 빠진 '고유 일수' — SNAPSHOT_GAP 이벤트
      원시 카운트가 아니다(P0-1이 미복구 결측을 매 사이클 재경보하므로 이벤트 수는
      하루 결측을 여러 건으로 부풀린다 → 고유 일수로 집계해야 정확).
    cycle_errors: 이번 주 CYCLE_ERROR 발생 건수.
    reconstructed_days: 이번 주 스냅샷 중 나중에 채운 날 수. 채운 기록은 빈칸을
      잇는 것이지 사이클이 돈 증거가 아니므로 '무사고'로 세지 않는다.
    regime_note: 국면 분해의 한계(지수 자료 지연, 기록 시각 차이 등) 한 줄.
    stress_lines: 지금 보유 구성에 충격 시나리오를 적용한 결과(core.stress_scenarios).
    시장 요약과 할 일은 계좌마다 되풀이하지 않고 build_weekly_opening이 맨 앞에 한 번만 싣는다.

    반환: {"title": str, "fields": [{"name","value","inline"}...], "text": str}
      - fields: notifier.send_embed용
      - text: 임베드 실패 시 폴백 텍스트
    """
    m = (eval_result or {}).get("metrics") or {}
    verdict = (eval_result or {}).get("verdict", "?")
    icon = {"WAIT": "⏳", "PASS_CANDIDATE": "✅", "FAIL_REVIEW": "❌"}.get(verdict, "❓")

    fields: list[dict[str, Any]] = []

    # 1) 성과 — 주간 변화 + 누적
    nav = m.get("nav_return_pct")
    perf = []
    if week_nav_change_pct is not None:
        perf.append(f"이번 주 {week_nav_change_pct:+.2f}%")
    if nav is not None:
        perf.append(f"누적 {nav:+.2f}%")
    # 적립 계좌는 넣은 돈 기준 수익률이 운용 규칙의 수익률(시간가중)과 갈린다 — 같이 보여 준다.
    money_weighted = m.get("money_weighted_return_pct")
    contributed = m.get("contributed_capital")
    # 입금이 없던 계좌는 두 값이 같아서 한 번만 적는다.
    if money_weighted is not None and contributed is not None and (nav is None or f"{money_weighted:.2f}" != f"{nav:.2f}"):
        perf.append(f"투자원금 {contributed:,.0f}원 기준 {money_weighted:+.2f}%")
    if perf:
        fields.append({"name": "💰 수익률", "value": " · ".join(perf), "inline": False})

    # 2) vs KS11 + 귀속 분해(실행/구성)
    bench = m.get("benchmark_return_pct")
    comparison = m.get("close_comparison")
    comparison_nav = comparison.get("nav_return_pct") if comparison else nav
    if comparison:
        bench = comparison.get("benchmark_return_pct")
    exe = m.get("execution_gap_pct")
    comp = m.get("composition_gap_pct")
    if bench is not None and comparison_nav is not None:
        line = f"계좌 {comparison_nav:+.2f}%, 코스피 {bench:+.2f}% (차이 {comparison_nav - bench:+.2f}%p)"
        if comparison:
            line += f" · {comparison['start']} ~ {comparison['end']} 종가 기준"
        fields.append({"name": "📊 코스피 대비", "value": line, "inline": False})
    if exe is not None or comp is not None:
        parts = []
        if exe is not None:
            parts.append(f"체결 {exe:+.2f}%p")
        if comp is not None:
            parts.append(f"종목 구성 {comp:+.2f}%p")
        fields.append({
            "name": "🔎 차이가 난 이유",
            "value": " · ".join(parts) + "\n체결은 줄일 수 있는 차이, 종목 구성은 이 종목들을 골라서 생긴 차이입니다.",
            "inline": False,
        })

    # 2-a) 벤치마크 대비. 같은 주식 비중으로 지수만 들고 있었을 때와 비교하고, 차이를
    #      비중·종목·체결로 나눈다. 코스피와 바로 비교하면 현금 비중 효과가 섞여 판단이 어렵다.
    if m.get("policy_return_pct") is not None:
        from core.policy_benchmark import format_attribution, policy_label
        label = policy_label(m.get("policy_weights") or {})
        lines = format_attribution(m, policy_label=label, market_label=m.get("market_symbol") or "지수")
        if lines:
            fields.append({"name": "🎯 벤치마크 대비", "value": "\n".join(lines), "inline": False})

    # 2-b) 국면 분해 — 방어적 포지션은 하락장에서 항상 좋아 보인다. 상승·하락을
    #      나눠 보고하지 않으면 '방어의 대가'(상승장 미스)가 통째로 숨는다.
    #      실측(2026-08): 전체 +7.81%p 초과성과가 반등 구간 -8.97%p 미스를 덮고 있었다.
    if regime:
        from core.performance_lens import format_regime_line
        value = format_regime_line(regime)
        if regime_note:
            value += f"\n({regime_note})"
        fields.append({
            "name": "🌗 오른 날·내린 날",
            "value": value,
            "inline": False,
        })
    elif regime_note:
        fields.append({"name": "🌗 오른 날·내린 날", "value": regime_note, "inline": False})

    # 2-c) 리스크 지표 — daily_return이 복구되기 전(~2026-08-10)에는 스냅샷의 이 열이
    #      전부 0이라 변동성·샤프를 아예 계산할 수 없었다. 이제 표면화한다.
    if risk:
        from core.performance_lens import format_risk_line
        fields.append({
            "name": "📉 변동성·손실",
            "value": format_risk_line(risk),
            "inline": False,
        })

    # 2-d) 충격 시나리오 — '그 일이 생기면 계좌가 어떤 상태가 되는가'를 미리 본다.
    if stress_lines:
        fields.append({"name": "🧯 급락하면 얼마나 잃나 (현재 보유 기준)", "value": "\n".join(stress_lines), "inline": False})

    # 3) 일정 대비 — 진행률·커버리지
    progress_days = eval_result.get("progress_days") if eval_result else None
    min_days = eval_result.get("min_trading_days") if eval_result else None
    coverage = eval_result.get("snapshot_coverage") if eval_result else None
    if progress_days is not None and min_days:
        cov = f" · 기록률 {coverage:.0%}" if coverage is not None else ""
        fields.append({
            "name": "📅 모의투자 검증",
            "value": f"{progress_label(progress_days, min_days)}{cov}",
            "inline": False,
        })

    # 4) 주간 운영 이벤트 — 결측은 '고유 일수'(이벤트 재경보로 부풀지 않게), 오류는 건수.
    md = int(missing_days or 0)
    ce = int(cycle_errors or 0)
    rd = int(reconstructed_days or 0)
    ev_line = f"기록 누락 {md}일 · 실행 오류 {ce}건"
    rejected = m.get("recent_order_rejections")
    ev_line += f" · 주문 거부 {rejected}건" if rejected is not None else " · 주문 거부는 확인 못 함"
    entry = (eval_result or {}).get("entry_status") or {}
    if entry.get("status") == "BLOCKED":
        fields.append({"name": "⛔ 신규 매수가 막혀 있음", "value": "; ".join(entry.get("reasons") or []) + f" ({entry.get('measured_at')} 확인)", "inline": False})
    if rd:
        ev_line += f" · 나중에 채운 기록 {rd}일(그날 자동매매가 안 돌았음)"
    if md == 0 and ce == 0 and rd == 0 and rejected == 0 and entry.get("status") != "BLOCKED":
        ev_line += " (이상 없음)"
    fields.append({"name": "🛠 이번 주 운영", "value": ev_line, "inline": False})

    state = {"WAIT": "검증 중", "PASS_CANDIDATE": "검토 가능", "FAIL_REVIEW": "재점검 필요"}.get(verdict, verdict)
    title = f"{icon} 주간 요약: {basket_name} ({state})"
    text_lines = [title] + [f"{f['name']}: {f['value']}" for f in fields]
    return {"title": title, "fields": fields, "text": "\n".join(text_lines)}
