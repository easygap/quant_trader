"""바스켓 paper 운영 평가 — "높은 수익을 안정적으로"의 구체 기준과 자동 판정.

수익성 검증의 정착된 결론(docs/PROFITABILITY_FINDINGS.md): broad KOSPI 대형주에서
단순 알파는 EW buy&hold를 이기지 못한다. 따라서 바스켓(베타 전략)의 성공 기준은
"시장을 이겼는가"가 아니라 **"벤치마크(베타)를 비용 최소로, 운영 사고 없이,
안정적으로 추종했는가"**다. 시장 수익률 자체는 통제 변수가 아니다.

paper → live 승격 판정 기준 (자세한 근거: docs/BASKET_PAPER_EVALUATION.md):
  D. 데이터 충분성: 운영 영업일 ≥ min_trading_days(기본 60). 미달이면 WAIT.
  A. 운영 무결성:
     - NAV 스냅샷 커버리지 ≥ 95% (운영 기간 KRX 영업일 대비 — 일일 사이클 생존 증명)
     - 미해결 실패 주문(dead-letter pending) 0건
  B. 실행 품질: 누적 거래비용(수수료+세금+슬리피지) 연환산 ≤ 1.0% (초기자본 대비)
     — 초기 매입 비용은 일회성이라 연환산은 기간 충족 시점에만 판정한다.
  C. 성과 기록(판정 기준 아님, 참고): NAV 누적수익률 / 같은 기간 KS11 수익률.

verdict:
  WAIT           — 기간 미충족(진행률·중간 이슈 표기). 이슈가 있어도 기간 전엔 WAIT.
  PASS_CANDIDATE — 기간 충족 + A·B 모두 충족. live 전환은 운영자 최종 승인 +
                   별도 live gate(basket_rebalance:<name>)를 다시 통과해야 한다.
  FAIL_REVIEW    — 기간 충족했으나 A 또는 B 미충족. 원인 검토 후 재운영.

판정(evaluate_basket_paper_operation)은 순수 함수로 외부 상태를 읽지 않는다
(테스트 용이). DB·설정에서 입력을 모으는 수집(collect_basket_paper_evaluation)은
별도 함수로 분리돼 있고, CLI(tools/basket_paper_evaluation.py)와 바스켓 live gate
(core/live_readiness.py)가 같은 수집·판정 경로를 공유한다.
"""

from __future__ import annotations

import math
from typing import Any

from loguru import logger

TRADING_DAYS_PER_YEAR = 252


def evaluate_basket_paper_operation(
    *,
    operation_start: Any,
    today: Any,
    trading_days_total: int,
    snapshot_days: int,
    pending_failed_orders: int,
    reconstructed_days: int = 0,
    total_costs: float,
    initial_capital: float,
    nav_return_pct: float | None = None,
    benchmark_return_pct: float | None = None,
    min_trading_days: int = 60,
    min_snapshot_coverage: float = 0.95,
    max_annual_cost_drag: float = 0.01,
) -> dict[str, Any]:
    """바스켓 paper 운영 데이터를 승격 판정으로 환원한다. 반환 dict 키:

    verdict, progress_days, progress_pct, snapshot_coverage, cost_drag_cum,
    cost_drag_annualized, issues(list), metrics(dict — 참고 지표)
    """
    trading_days_total = max(int(trading_days_total), 0)
    snapshot_days = max(int(snapshot_days), 0)
    reconstructed_days = max(0, min(int(reconstructed_days), snapshot_days))
    measured_days = snapshot_days - reconstructed_days
    issues: list[str] = []

    # A. 운영 무결성
    # 합격 기준은 '제때 남긴' 스냅샷 비율로 본다. 이 기준은 일일 실행이 조용히 멈추지
    # 않았다는 증거인데, 나중에 채운 기록까지 세면 빠진 날을 매번 채워 100%가 되니
    # 기준이 의미가 없어진다(채우는 건 기록을 잇기 위한 것이지 돌았다는 증거가 아니다).
    # 전체 커버리지(snapshot_coverage)는 표시용으로 그대로 둔다.
    coverage = (snapshot_days / trading_days_total) if trading_days_total > 0 else 0.0
    measured_coverage = (measured_days / trading_days_total) if trading_days_total > 0 else 0.0
    if trading_days_total > 0 and measured_coverage < min_snapshot_coverage:
        issues.append(
            f"제때 남긴 기록이 {measured_coverage:.0%}로 기준 {min_snapshot_coverage:.0%}에 못 미칩니다"
            f"({trading_days_total}거래일 중 {measured_days}일"
            + (f", 나중에 채운 {reconstructed_days}일 제외" if reconstructed_days else "")
            + "). 자동 실행이 빠진 날이 있습니다"
        )
    if pending_failed_orders > 0:
        issues.append(f"아직 처리하지 못한 실패 주문 {pending_failed_orders}건")

    # B. 실행 품질 (연환산은 기간 충족 시점에만 판정 — 초기 매입 비용 왜곡 방지)
    cost_cum = (total_costs / initial_capital) if initial_capital > 0 else 0.0
    cost_annualized = (
        cost_cum * (TRADING_DAYS_PER_YEAR / trading_days_total)
        if trading_days_total > 0 else 0.0
    )
    period_complete = trading_days_total >= min_trading_days
    if period_complete and cost_annualized > max_annual_cost_drag:
        issues.append(
            f"거래 비용이 연 {cost_annualized:.2%}로 기준 {max_annual_cost_drag:.2%}를 넘었습니다. 매매 횟수와 체결 가격을 확인하세요"
        )

    if not period_complete:
        verdict = "WAIT"
    elif issues:
        verdict = "FAIL_REVIEW"
    else:
        verdict = "PASS_CANDIDATE"

    return {
        "verdict": verdict,
        "operation_start": str(operation_start),
        "today": str(today),
        "progress_days": trading_days_total,
        "snapshot_days": snapshot_days,
        "reconstructed_days": reconstructed_days,
        "measured_days": measured_days,
        "measured_coverage": round(measured_coverage, 4),
        "min_trading_days": min_trading_days,
        "progress_pct": min(1.0, trading_days_total / min_trading_days) if min_trading_days > 0 else 1.0,
        "snapshot_coverage": round(coverage, 4),
        "cost_drag_cum": round(cost_cum, 6),
        "cost_drag_annualized": round(cost_annualized, 6),
        "issues": issues,
        "metrics": {
            "nav_return_pct": nav_return_pct,
            "benchmark_return_pct": benchmark_return_pct,
            "pending_failed_orders": pending_failed_orders,
            "total_costs": round(float(total_costs), 2),
            "initial_capital": initial_capital,
        },
    }


def format_evaluation_report(result: dict[str, Any], basket_name: str = "") -> str:
    """평가 결과를 사람이 읽는 텍스트로 포맷한다."""
    icon = {"WAIT": "⏳", "PASS_CANDIDATE": "✅", "FAIL_REVIEW": "❌"}.get(result["verdict"], "❓")
    m = result["metrics"]
    lines = [
        "=" * 60,
        f"  {icon} 모의투자 평가{f': {basket_name}' if basket_name else ''}",
        "=" * 60,
        f"  판정: {result['verdict']}"
        + (
            f" ({result['progress_days']}/{result['min_trading_days']}거래일,"
            f" {result['progress_pct']:.0%})" if result["verdict"] == "WAIT" else ""
        ),
        f"  운영 기간: {result['operation_start']} ~ {result['today']}",
        f"  자산 기록률: {result['snapshot_coverage']:.0%}"
        + (
            f" (제때 기록 {result['measured_days']}일 {result['measured_coverage']:.0%}"
            f" + 나중에 채운 {result['reconstructed_days']}일)"
            if result.get("reconstructed_days") else ""
        ),
        f"  거래 비용: 누적 {result['cost_drag_cum']:.4%} | 연환산 {result['cost_drag_annualized']:.4%}"
        + (
            " (첫 매수 비용 때문에 연환산이 부풀려져 기간을 채우기 전에는 판정하지 않음)"
            if result["progress_days"] < result["min_trading_days"] else ""
        ),
    ]
    if m.get("nav_return_pct") is not None:
        bench = (
            f" | 코스피 {m['benchmark_return_pct']:+.2f}%"
            if m.get("benchmark_return_pct") is not None else ""
        )
        lines.append(f"  수익률(참고): 계좌 {m['nav_return_pct']:+.2f}%{bench}")
        lines.append("    ※ 시장을 이겼는지는 합격 기준이 아닙니다. 비용, 기록 누락, 규칙대로 돌았는지를 봅니다")
        # 성과 귀속(있을 때만): 벤치마크 격차를 실행 격차/구성 격차로 분해.
        if m.get("design_return_pct") is not None:
            exe = m.get("execution_gap_pct")
            comp = m.get("composition_gap_pct")
            lines.append(f"  차이가 난 이유: 설계대로 샀다면 {m['design_return_pct']:+.2f}%")
            if exe is not None:
                lines.append(f"    - 체결 {exe:+.2f}%p (못 산 종목, 매수 시점, 비용)")
            if comp is not None:
                lines.append(f"    - 종목 구성 {comp:+.2f}%p (종목을 고르게 담아서 시가총액 비중인 지수와 생긴 차이)")
        if m.get("policy_return_pct") is not None:
            from core.policy_benchmark import format_attribution, policy_label
            label = policy_label(m.get("policy_weights") or {})
            lines.append("  벤치마크 대비:")
            for text in format_attribution(m, policy_label=label, market_label=m.get("market_symbol") or "지수"):
                lines.append(f"    {text}")
            lines.append("    ※ 비중: 현금과 CD금리 ETF를 둬서 생긴 차이, 종목: 지수 대신 고른 종목에서 생긴 차이,"
                         " 체결: 1주 단위·비용·주문 거부" + ("·비중 축소 규칙" if m.get("attribution_includes_overlay") else "") + "에서 생긴 차이")
    errors = m.get("paper_order_errors")
    if m.get("comparison_basis_note"):
        lines.append("  비교: " + m["comparison_basis_note"])
    close = m.get("close_comparison")
    if close:
        bench = close.get("benchmark_return_pct")
        lines.append(f"  종가 기준 {close['start']} ~ {close['end']}: 계좌 {close['nav_return_pct']:+.2f}%" + (f" | 코스피 {bench:+.2f}%" if bench is not None else " | 같은 기간 코스피 종가 없음"))
    entry = result.get("entry_status") or {}
    if entry:
        lines.append(f"  신규 매수 가능 여부: {entry.get('status')} ({entry.get('measured_at') or '시각 없음'} 확인)")
        lines.append(f"    {entry.get('note', '')}")
    rejected = m.get("recent_order_rejections")
    lines.append(f"  최근 7일 주문 거부: {f'{rejected}건' if rejected is not None else '확인 안 됨'} (같은 날 같은 이유는 한 번만 셈)")
    if errors:
        lines.append(
            f"  참고: 주문·실행 오류 {errors}건 (합격 판정에는 넣지 않지만 원인은 확인해야 함)"
        )
    rw = result.get("rules_window")
    if rw:
        lines.append(
            f"  바뀐 규칙({rw['since']}~): {rw['trading_days']}/{rw['min_trading_days']}거래일"
            f" · 제때 기록 {rw['measured_coverage']:.0%}"
        )
    if m.get("attribution_window"):
        lines.append(
            f"  차이 분석 기간: {m['attribution_window'][0]} ~ {m['attribution_window'][1]}"
            " (현재 설계로 바꾼 뒤)"
        )
    if result["issues"]:
        lines.append("  확인할 점:")
        for issue in result["issues"]:
            lines.append(f"    - {issue}")
    if result["verdict"] == "PASS_CANDIDATE":
        lines.append("  다음 단계: 직접 승인하고 실전 전환 점검(basket_rebalance:<name>)을 통과하면 실전으로 바꿀 수 있습니다")
    lines.append("=" * 60)
    return "\n".join(lines)


def progress_label(days: int, target: int) -> str:
    """모의투자 진행 일수. 기준을 넘기면 '134/60일 (223%)' 대신 채웠다고 적는다."""
    if target <= 0:
        return f"{days}거래일"
    if days >= target:
        return f"{days}거래일 (기준 {target}일 충족)"
    return f"{days}/{target}거래일 ({days / target:.0%})"


def build_daily_report_extras(
    *,
    eval_result: dict[str, Any] | None = None,
    deployment: dict[str, Any] | None = None,
    nav_return_pct: float | None = None,
) -> dict[str, str]:
    """일일 리포트 v2의 부가 필드(문자열)를 만든다 — 순수 함수(테스트 용이).

    한 달 운영 리뷰(docs/PAPER_MONTH1_REVIEW_AND_PLAN.md)의 결론: 기존 리포트는
    절대 수익만 있어 "시장 대비/설계 대비/일정 대비" 판단이 불가능했다. 이 함수는
    그 세 축을 한눈에 보이게 한다.

      - 시장 대비: NAV vs KS11 격차 (benchmark_gap)
      - 설계 대비: 주식 배치율, 미체결 슬롯 (deployment, slot_warning)
      - 일정 대비: 진행률·커버리지·잔여 결측 예산 (progress)
      - 실행 품질: 누적 비용 (cost)

    nav_return_pct를 명시하면 그 값으로 NAV 격차를 계산한다 — 호출부(리포트 카드)의
    '누적 수익률'과 같은 소스를 쓰게 해, 스냅샷 결측일에 카드의 '누적 수익률'(오늘 시가
    기준)과 평가의 nav(직전 스냅샷 기준)가 갈려 같은 카드에 📊 수치 두 개가 어긋나는 것을
    막는다(미지정 시 평가결과의 nav 사용).

    데이터 부재 시 해당 키를 생략한다(리포트가 조용히 축소 — 표시할 게 없으면 안 낸다).
    notifier.send_daily_report가 이 키들을 선택 필드로 렌더링한다.
    """
    extras: dict[str, str] = {}

    if eval_result:
        m = eval_result.get("metrics") or {}

        # 시장 대비 — NAV vs KS11 격차 (베타 전략이라 격차가 '판정'은 아니지만 가시화 대상)
        nav = nav_return_pct if nav_return_pct is not None else m.get("nav_return_pct")
        bench = m.get("benchmark_return_pct")
        if nav is not None:
            if bench is not None:
                extras["benchmark_gap"] = (
                    f"계좌 {nav:+.2f}%, 코스피 {bench:+.2f}% (차이 {nav - bench:+.2f}%p)"
                )
            else:
                extras["benchmark_gap"] = f"계좌 {nav:+.2f}% (코스피 조회 실패)"

        # 일정 대비 — 진행률·커버리지·잔여 결측 예산
        progress_days = int(eval_result.get("progress_days", 0) or 0)
        min_days_raw = eval_result.get("min_trading_days")
        min_days = int(min_days_raw) if min_days_raw not in (None, "") else 60
        snapshot_days = int(eval_result.get("snapshot_days", 0) or 0)
        coverage = float(eval_result.get("snapshot_coverage", 0.0) or 0.0)
        # 최종 커버리지 95%를 지키며 앞으로 더 놓쳐도 되는 영업일 수.
        # 허용 결측은 실제 게이트와 같은 기준(운영일수의 5%)이라 기간을 넘겨 운영하면
        # 분모가 늘어난다 — max(min_days, progress_days)로 게이트와 일치시킨다.
        denom_days = max(min_days, progress_days)
        max_allowed_miss = int(denom_days * 0.05)
        already_missed = max(0, progress_days - snapshot_days)
        budget = max(0, max_allowed_miss - already_missed)
        extras["progress"] = (
            f"{progress_label(progress_days, min_days)} · 기록률 {coverage:.0%}"
            + (f" · {budget}일까지 더 빠져도 통과" if budget else " · 더 빠지면 기준 미달")
        )
        # 규칙을 바꾼 트랙은 새 규칙의 날수가 검토 근거다 — 전체 운영 일수 옆에 함께 적는다
        rw = eval_result.get("rules_window")
        if rw and eval_result.get("paper_only"):
            done, need = int(rw.get("trading_days", 0) or 0), int(rw.get("min_trading_days", min_days) or 0)
            extras["progress"] += f" · 규칙을 바꾼 뒤로는 {done}" + (f"/{need}" if done < need else "") + "거래일"

        # 실행 품질 — 누적 비용 (연환산은 기간 미충족 시 과장되므로 라벨로 구분)
        cum = eval_result.get("cost_drag_cum")
        ann = eval_result.get("cost_drag_annualized")
        if cum is not None:
            cost = f"누적 {cum:.3%}"
            if ann is not None:
                period_complete = progress_days >= min_days
                cost += f" · 연환산 {ann:.2%}" + ("" if period_complete else " (참고)")
            extras["cost"] = cost

    if deployment:
        actual = float(deployment.get("deployment_ratio", 0.0) or 0.0)
        design = float(deployment.get("design_fraction", 0.0) or 0.0)
        extras["deployment"] = (
            f"{actual:.0%} (목표 {design:.0%}, 차이 {(actual - design) * 100:+.1f}%p)"
        )
        slots = deployment.get("unfilled_slots") or []
        if slots:
            # Discord 필드값 1024자 한도 — 최대 3개만 명시하고 나머지는 요약.
            shown = slots[:3]
            parts = [
                f"{s.get('name') or s.get('symbol')} (1주 {float(s.get('price', 0)):,.0f}원, 배정 금액 "
                f"{float(s.get('slot_amount', 0)):,.0f}원)"
                for s in shown
            ]
            more = f" 외 {len(slots) - len(shown)}개" if len(slots) > len(shown) else ""
            extras["slot_warning"] = (
                f"1주 가격이 배정 금액보다 비싸서 못 산 종목 {len(slots)}개: " + ", ".join(parts) + more
            )

    return extras


def time_weighted_capital(
    initial_capital: float,
    flows: list,
    operation_start: Any,
    today: Any,
) -> float:
    """기간 시간가중 평균 자본 (Modified Dietz 분모) — 비용 드래그 연환산의 공정한 분모.

    flows: [(occurred_at, amount)...]. 각 유입은 '남은 기간 비율'만큼만 자본에 기여한다 —
    말기 입금이 전 기간 분모를 부풀려 비용 게이트를 느슨하게 만드는 것을 막는다
    (예: 59일차 3M 입금이 60일치 비용의 분모가 되면 안 된다).
    """
    def _d(v):
        return v.date() if hasattr(v, "date") and callable(getattr(v, "date")) else v

    start_d, end_d = _d(operation_start), _d(today)
    period_days = max(1, (end_d - start_d).days)
    weighted = float(initial_capital)
    for occurred_at, amount in flows or []:
        remain = (end_d - _d(occurred_at)).days
        frac = min(1.0, max(0.0, remain / period_days))
        weighted += float(amount) * frac
    return max(weighted, 1.0)


def money_weighted_metrics(
    starting_capital: float,
    flows: list,
    operation_start: Any,
    end_day: Any,
    end_value: float | None,
) -> dict[str, float | None]:
    """넣은 돈 기준 수익률(Modified Dietz) — 같은 기간의 시간가중 수익률과 나란히 본다.

    (기말 평가액 − 원금 − 입금 합) ÷ (원금 + 각 입금 × 남은 기간 비율). 입금이 없으면
    단순 수익률과 같다. 연환산하지 않는다(몇 달짜리 기록을 연율로 키우면 과장된다).
    """
    try:
        start = float(starting_capital)
        end = None if end_value is None else float(end_value)
    except (TypeError, ValueError):
        return {"money_weighted_return_pct": None, "contributed_capital": None}
    deposits = sum(float(amount) for _, amount in (flows or []))
    contributed = start + deposits
    if end is None or not math.isfinite(end) or contributed <= 0:
        return {"money_weighted_return_pct": None, "contributed_capital": contributed}
    denominator = time_weighted_capital(start, flows, operation_start, end_day)
    return {
        "money_weighted_return_pct": (end - contributed) / denominator * 100,
        "contributed_capital": contributed,
    }


def decompose_return_gap(
    nav_return_pct: float | None,
    design_return_pct: float | None,
    benchmark_return_pct: float | None,
) -> dict[str, float | None]:
    """실제 NAV 수익을 설계·벤치마크 대비로 분해한다(순수 함수).

    한 달 운영 리뷰(docs/PAPER_MONTH1_REVIEW_AND_PLAN.md §2)의 핵심 분석을 자동화한다.
      execution_gap = 실제 NAV - 설계 NAV
        → 통제 가능한 몫(미체결 슬롯·진입 타이밍·비용). 0에 가까워야 정상.
      composition_gap = 설계 NAV - 벤치마크
        → 설계가 수용한 변동(균등가중 vs 시총 편중 지수). 전략 성격이지 사고가 아님.
      total_gap = 실제 NAV - 벤치마크 (= execution + composition)
    입력 중 None이 있으면 해당 격차는 None.
    """
    def _sub(a: float | None, b: float | None) -> float | None:
        return (a - b) if (a is not None and b is not None) else None

    return {
        "execution_gap_pct": _sub(nav_return_pct, design_return_pct),
        "composition_gap_pct": _sub(design_return_pct, benchmark_return_pct),
        "total_gap_pct": _sub(nav_return_pct, benchmark_return_pct),
    }


def compute_design_portfolio_return(
    holdings: dict[str, float],
    design_stock_fraction: float,
    operation_start: Any,
    today: Any,
    *,
    fetch: Any = None,
    require_complete: bool = False,
) -> float | None:
    """설계 포트폴리오(목표비중 buy&hold, 주식 비중 design_stock_fraction)의 구간 수익%(단위: %).

    각 종목의 구간 수익률(%)을 fetch(start, end, symbol=...)로 얻어 목표비중 가중평균한 뒤
    주식 비중을 곱한다(현금 슬리브는 0% 수익). 조회 실패 종목은 제외하고 나머지 비중으로
    재정규화한다 — 실행(실제 NAV)과의 격차 분해에서 '설계 NAV' 기준선으로 쓴다.
    fetch 기본값은 DataCollector.fetch_benchmark_return(임의 종목도 조회 가능). 주입 가능(테스트).
    """
    if not holdings:
        return None
    total_w = sum(float(w) for w in holdings.values())
    if total_w <= 0:
        return None
    if fetch is None:
        from core.data_collector import DataCollector
        fetch = DataCollector.fetch_benchmark_return

    weighted_sum = 0.0
    used_weight = 0.0
    for symbol, weight in holdings.items():
        try:
            r = fetch(str(operation_start), str(today), symbol=str(symbol))
        except Exception:
            r = None
        if r is None:
            if require_complete and float(weight) > 0:
                return None
            continue
        wn = float(weight) / total_w
        weighted_sum += wn * float(r)
        used_weight += wn
    if used_weight <= 0:
        return None
    stock_leg_return = weighted_sum / used_weight  # 조회 성공 종목 재정규화 가중평균(%)
    return stock_leg_return * float(design_stock_fraction)


def collect_basket_paper_evaluation(
    config=None,
    min_days: int | None = None,
    include_benchmark: bool = True,
    basket_name: str | None = None,
    include_attribution: bool = False,
) -> tuple[dict[str, Any], str]:
    """DB·설정에서 **특정 바스켓**의 paper 운영 데이터를 수집해 (평가결과, 바스켓 이름) 반환.

    CLI(tools/basket_paper_evaluation.py)와 바스켓 live gate가 공유하는 단일 수집 경로.
    거래·스냅샷·dead-letter 모두 바스켓 전용 키(basket_rebalance:<name>)로 필터한다 —
    바스켓별 귀속 없이 합산하면 A 바스켓의 트랙레코드로 B 바스켓이 승격되는 구멍이 생긴다.
    basket_name 미지정 시 enabled 바스켓이 정확히 1개면 그것을 쓰고, 0개·복수면
    ValueError(어느 기록을 평가하는지 모호 — fail-closed).
    min_days 미지정(None) 시 바스켓 설정 promotion.min_trading_days(기본 60)를
    사용한다 — 기간 해석의 단일 소스. CLI·게이트가 같은 값으로 판정해야
    "CLI가 보여주는 판정 = 게이트 판정" 원칙이 유지된다.
    include_benchmark=False면 KS11 조회(네트워크)를 생략한다(게이트 경로용).
    """
    from datetime import date, datetime, timedelta

    from config.config_loader import Config
    from core.basket_rebalancer import BasketRebalancer, rebalance_live_strategy_id
    from core.trading_hours import TradingHours
    from database.models import get_session, PortfolioSnapshot, TradeHistory, init_database
    from database.repositories import get_pending_failed_orders

    init_database()
    config = config or Config.get()
    if not basket_name:
        enabled = BasketRebalancer.get_enabled_baskets()
        if len(enabled) != 1:
            raise ValueError(
                f"평가 대상 바스켓이 모호합니다 (enabled={enabled}) — basket_name을 명시하세요."
            )
        basket_name = enabled[0]
    basket_key = rebalance_live_strategy_id(basket_name)

    basket_cfg = BasketRebalancer._load_baskets_config().get(basket_name) or {}
    if min_days is None:
        min_days = int((basket_cfg.get("promotion") or {}).get("min_trading_days", 60))

    session = get_session()
    try:
        trades = (
            session.query(TradeHistory)
            .filter(TradeHistory.strategy == basket_key)
            .filter(TradeHistory.mode == "paper")
            .all()
        )
        snaps = (
            session.query(PortfolioSnapshot)
            .filter(
                PortfolioSnapshot.mode == "paper",
                PortfolioSnapshot.account_key == basket_key,
            )
            .order_by(PortfolioSnapshot.date.asc())
            .all()
        )
    finally:
        session.close()

    def _d(v):
        return v.date() if hasattr(v, "date") and callable(getattr(v, "date")) else v

    def _config_date(value):
        if not value:
            return None
        try:
            return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    from core.trading_hours import _now_kst
    today = _now_kst().date()
    candidates = [_d(t.executed_at) for t in trades if getattr(t, "executed_at", None)]
    candidates += [_d(s.date) for s in snaps]
    operation_start = min(candidates) if candidates else today

    th = TradingHours(config)
    snapshot_dates = {_d(s.date) for s in snaps}
    # 사후 복원(reconstructed)된 날은 따로 센다. 커버리지 95% 게이트는 '시스템이 실제로
    # 돌았는가'를 보는 장치라, 보정분이 실측인 척하면 게이트가 목적을 잃는다.
    reconstructed_dates = {
        _d(s.date) for s in snaps if bool(getattr(s, "reconstructed", False))
    }
    trading_days_total = 0
    snapshot_days = 0
    reconstructed_days = 0
    d = operation_start
    while d <= today:
        if th.is_trading_day(datetime(d.year, d.month, d.day)):
            # 오늘은 스냅샷이 이미 찍힌 경우에만 분모에 포함한다 — 장전(스냅샷 저장 전)
            # 게이트 실행에서 분모만 +1 되어 커버리지가 경계에서 오판되는 것을 방지.
            if d == today and d not in snapshot_dates:
                break
            trading_days_total += 1
            if d in snapshot_dates:
                snapshot_days += 1
                if d in reconstructed_dates:
                    reconstructed_days += 1
        d += timedelta(days=1)

    total_costs = sum(
        float(t.commission or 0) + float(t.tax or 0) + float(t.slippage or 0) for t in trades
    )
    # 자본 해석은 운영(BasketRebalancer→PortfolioManager)과 동일해야 한다 — 바스켓별
    # initial_capital(레버)이 설정됐는데 평가가 전역 자본으로 나누면 비용 드래그가
    # 수 배 과대(예: 30M 매입 비용 / 10M)되어 거짓 FAIL_REVIEW, NAV 수익률도 왜곡된다.
    # (자기검토 2라운드 HIGH — 레버와 같은 날 정합 수정)
    basket_capital = basket_cfg.get("initial_capital")
    initial_capital = float(
        basket_capital
        if basket_capital is not None
        else (
            (config.risk_params.get("position_sizing") or {}).get("initial_capital")
            or config.trading.get("initial_capital")
            or 10_000_000
        )
    )

    # 적립식 계정(외부 현금 흐름 존재): 총평가/초기자본은 입금을 수익으로 오표기하므로
    # 스냅샷의 TWR 누적수익률을 쓰고, 비용 분모는 시간가중 평균 자본(Modified Dietz)으로
    # 바꾼다 — 말기 입금이 전 기간 비용의 분모를 부풀려 게이트를 느슨하게 만들지 않게.
    # 흐름 0건이면 아래 두 값은 기존과 완전히 동일하다(하위 호환).
    from database.repositories import get_cash_flows, has_cash_flows
    account_has_flows = has_cash_flows(account_key=basket_key, mode="paper")
    starting_capital = initial_capital
    account_flows = get_cash_flows(account_key=basket_key, mode="paper") if account_has_flows else []
    if account_has_flows:
        initial_capital = time_weighted_capital(
            initial_capital,
            account_flows,
            operation_start,
            today,
        )

    nav_return_pct = None
    if snaps:
        if account_has_flows:
            nav_return_pct = float(snaps[-1].cumulative_return or 0.0)
        else:
            nav_return_pct = (float(snaps[-1].total_value) / initial_capital - 1.0) * 100

    # NAV는 마지막 스냅샷 시점의 값이다 — 벤치마크·설계 조회도 같은 종료일로 맞춰야
    # 세 값을 비교할 때 하루치 시장 변동이 실행 격차로 오귀속되지 않는다(적대적 리뷰 medium).
    # 스냅샷이 없으면 today로 폴백.
    nav_end = _d(snaps[-1].date) if snaps else today

    benchmark_return_pct = None
    from database.repositories import get_portfolio_valuations
    close_by_day = {v["date"][:10]: v for v in get_portfolio_valuations(basket_key, "paper", kind="close")}
    design_from = _config_date((basket_cfg.get("promotion") or {}).get("design_effective_from"))
    close_rows = [v for day, v in sorted(close_by_day.items()) if not design_from or date.fromisoformat(day) >= design_from]
    comparison = None
    if len(close_rows) >= 2:
        start_close, end_close = close_rows[0], close_rows[-1]
        base_index = 1 + start_close["cumulative_return"] / 100
        if base_index > 0:
            comparison = {"start": start_close["date"][:10], "end": end_close["date"][:10],
                          "nav_return_pct": ((1 + end_close["cumulative_return"] / 100) / base_index - 1) * 100,
                          "benchmark_return_pct": None}
    if include_benchmark and comparison:
        try:
            from core.data_collector import DataCollector
            comparison["benchmark_return_pct"] = DataCollector.fetch_benchmark_return(
                comparison["start"], comparison["end"], symbol="KS11", exact_boundaries=True,
            )
        except Exception:
            benchmark_return_pct = None  # 참고 지표 — 실패해도 평가는 진행

    result = evaluate_basket_paper_operation(
        operation_start=operation_start,
        today=today,
        trading_days_total=trading_days_total,
        snapshot_days=snapshot_days,
        reconstructed_days=reconstructed_days,
        # dead-letter도 이 바스켓 계정 것만 집계 — 다른 전략의 잔여 실패 주문이
        # 바스켓 승격을 막는 오판 방지(바스켓 자신의 실패는 여전히 fail-closed).
        pending_failed_orders=len(get_pending_failed_orders(account_key=basket_key) or []),
        total_costs=total_costs,
        initial_capital=initial_capital,
        nav_return_pct=nav_return_pct,
        benchmark_return_pct=benchmark_return_pct,
        min_trading_days=min_days,
    )

    promotion = basket_cfg.get("promotion") or {}
    result.setdefault("metrics", {})["close_comparison"] = comparison
    # 시간가중(TWR)은 운용 규칙의 성과, 금액가중은 '넣은 돈 기준' 성과다. 적립 계좌는 돈이
    # 들어온 시점에 따라 둘이 갈린다(자본시장연구원 26-04: 개인 계좌는 금액가중 기준 수익 계좌
    # 비율이 시간가중보다 낮았다). 둘을 함께 보여 주되 판정에는 쓰지 않는다.
    result["metrics"].update(money_weighted_metrics(
        starting_capital, account_flows, operation_start, nav_end,
        float(snaps[-1].total_value) if snaps else None,
    ))
    result["metrics"]["comparison_basis_note"] = (
        "별도 종가 평가 기준" if comparison else "동일 시점 종가 평가 기록 부족 — 벤치마크·귀속 비교 보류"
    )

    # A2(미해결 실패 주문 0건)는 paper에서는 애초에 걸릴 수가 없다 — dead-letter는 증권사
    # 주문 경로에서만 쌓인다. 그래서 paper 트랙의 주문·사이클 오류 이벤트를 따로 세어
    # 보여 준다. 해결 표시가 없는 기록이라 판정에는 넣지 않는다(한 번의 일시 오류가 끝난
    # 트랙을 영영 떨어뜨리지 않게) — 운영자가 보고 판단할 참고 지표다.
    paper_order_errors = None
    try:
        from database.models import OperationEvent

        session = get_session()
        try:
            paper_order_errors = (
                session.query(OperationEvent)
                .filter(
                    OperationEvent.strategy == basket_key,
                    OperationEvent.mode == "paper",
                    OperationEvent.event_type.in_(("ORDER_ERROR", "CYCLE_ERROR")),
                    OperationEvent.created_at >= datetime.combine(operation_start, datetime.min.time()),
                )
                .count()
            )
        finally:
            session.close()
    except Exception as exc:
        logger.warning("paper 주문 오류 집계 실패: {}", exc)
    # 평가 결과에 metrics가 없을 수도 있다(판정 함수를 바꿔 끼운 경우 등) — 집계 실패가
    # 평가 전체를 깨뜨리지 않게 setdefault로 넣는다.
    result.setdefault("metrics", {})["paper_order_errors"] = paper_order_errors
    from core.basket_observability import snapshot_entry_status
    latest = snaps[-1] if snaps else None
    result["entry_status"] = snapshot_entry_status(
        {k: getattr(latest, k, None) for k in ("date", "created_at", "mdd", "daily_return")} if latest else None,
        basket_cfg, config.risk_params,
    )
    session = get_session()
    try:
        rejected = session.query(OperationEvent).filter(
            OperationEvent.strategy == basket_key, OperationEvent.mode == "paper",
            OperationEvent.event_type == "ORDER_REJECTED",
            OperationEvent.created_at >= datetime.combine(today - timedelta(days=6), datetime.min.time()),
        ).order_by(OperationEvent.created_at.desc()).all()
        result["metrics"]["recent_order_rejections"] = len(rejected)
        result["entry_status"]["last_rejection"] = (
            {"at": str(rejected[0].created_at), "reason": rejected[0].message} if rejected else None
        )
    except Exception as exc:
        result["metrics"]["recent_order_rejections"] = None
        logger.warning("paper 주문 거부 집계 실패: {}", exc)
    finally:
        session.close()

    # 성과 귀속(실행 격차/구성 격차) — 종목별 조회(네트워크)라 기본 off.
    # 일일 사이클(리포트 부가필드)은 호출하지 않고, CLI 평가 도구에서만 켠다.
    #
    # promotion.design_effective_from이 있으면 그날부터만 격차를 잰다. 지금 설계
    # (비중·종목)를 운영 시작일부터 소급 적용하면, 설계를 바꾼 사실 자체가 '실행 격차
    # ≈ 0'으로 보이거나 엉뚱한 격차로 섞인다(kr_diversified_hold는 2026-08-07에 80% →
    # 60%, 10 → 9종목으로 바뀌었다). NAV·설계·벤치마크를 같은 창으로 다시 잰다.
    from core.risk_overlays import parse_overlay_config
    overlays_on = parse_overlay_config(basket_cfg).any_enabled
    if include_attribution and comparison:
        from core.basket_deploy import effective_stock_fraction
        # 위험 관리 규칙(오버레이)을 켠 바스켓은 규칙 없이 정해 둔 비중 그대로 들고 있었을
        # 때를 '설계'로 본다. 그래야 실행 효과에 규칙이 더하거나 뺀 몫이 드러난다(기관이
        # 전술 조정의 성과를 따로 재는 방식). 예전에는 이런 바스켓의 분해를 아예 건너뛰었다.
        design_fraction = effective_stock_fraction(basket_cfg, config.risk_params)
        holdings = basket_cfg.get("holdings") or {}
        window_start = date.fromisoformat(comparison["start"])
        nav_end = date.fromisoformat(comparison["end"])
        window_nav = comparison["nav_return_pct"]
        window_bench = comparison["benchmark_return_pct"]
        design_return_pct = None
        if snaps and holdings:
            try:
                from core.data_collector import DataCollector
                # 벤치마크·NAV와 같은 창(window_start ~ nav_end)으로 조회 — 창 불일치 방지.
                design_return_pct = compute_design_portfolio_return(
                    holdings, design_fraction, window_start, nav_end,
                    fetch=lambda start, end, symbol: DataCollector.fetch_benchmark_return(start, end, symbol=symbol, exact_boundaries=True),
                    require_complete=True,
                )
            except Exception as exc:
                logger.warning("설계 포트폴리오 수익률 계산 실패: {}", exc)
                design_return_pct = None  # 참고 지표 — 실패해도 평가는 진행
        gaps = decompose_return_gap(window_nav, design_return_pct, window_bench)
        # 정책 기준(같은 주식 비중의 지수 포트폴리오)과 시장(주식 100%)을 같은 창으로 잰다.
        try:
            from core.data_collector import DataCollector
            from core.policy_benchmark import attribution, policy_return_pct, policy_weights

            weights = policy_weights(basket_cfg, design_fraction)
            from core.policy_benchmark import DEFAULT_EQUITY_BENCHMARK
            equity_symbol = str((basket_cfg.get("benchmark") or {}).get("equity_symbol") or DEFAULT_EQUITY_BENCHMARK)
            needed = set(weights) | ({equity_symbol} if equity_symbol else set())
            symbol_returns = {}
            for symbol in needed:
                try:
                    symbol_returns[symbol] = DataCollector.fetch_benchmark_return(
                        str(window_start), str(nav_end), symbol=symbol, exact_boundaries=True,
                    )
                except Exception:
                    symbol_returns[symbol] = None
            policy_pct = policy_return_pct(weights, symbol_returns)
            market_pct = symbol_returns.get(equity_symbol) if equity_symbol else None
            effects = attribution(window_nav, design_return_pct, policy_pct, market_pct)
            result["metrics"].update({
                "policy_weights": weights,
                "policy_return_pct": policy_pct,
                "market_return_pct": market_pct,
                "market_symbol": equity_symbol,
                "attribution_includes_overlay": bool(overlays_on),
                **effects,
            })
        except Exception as exc:
            logger.warning("정책 기준 계산 실패: {}", exc)
        result["metrics"]["design_return_pct"] = design_return_pct
        result["metrics"]["execution_gap_pct"] = gaps["execution_gap_pct"]
        result["metrics"]["composition_gap_pct"] = gaps["composition_gap_pct"]
        result["metrics"]["total_gap_pct"] = gaps["total_gap_pct"]
        if window_start > operation_start:
            # 설계 적용일로 창을 줄였을 때만 기간을 따로 적는다(전체 기간이면 운영 기간과 같다)
            result["metrics"]["attribution_window"] = [str(window_start), str(nav_end)]
            result["metrics"]["attribution_nav_pct"] = window_nav
            result["metrics"]["attribution_benchmark_pct"] = window_bench

    # promotion.rules_effective_from이 있으면 그날 이후만 따로 센 창을 더한다. 운용 규칙을
    # 바꾼 트랙(kr_pocket, 9/17 위험 관리 규칙)은 전체 운영 일수가 60일을 넘어도 새 규칙의
    # 기록은 그보다 훨씬 짧다 — 예전 규칙의 날수로 '100%'가 되면 검토 근거가 없다.
    # 상위 판정·진행률 키는 그대로 두고(화면·게이트가 읽는다) 같은 정의로 추가만 한다.
    rules_from = _config_date(promotion.get("rules_effective_from"))
    if rules_from:
        rw_start = max(rules_from, operation_start)
        rw_total = rw_snap = rw_recon = 0
        d = rw_start
        while d <= today:
            if th.is_trading_day(datetime(d.year, d.month, d.day)):
                if d == today and d not in snapshot_dates:
                    break
                rw_total += 1
                if d in snapshot_dates:
                    rw_snap += 1
                    if d in reconstructed_dates:
                        rw_recon += 1
            d += timedelta(days=1)
        rw_costs = sum(
            float(t.commission or 0) + float(t.tax or 0) + float(t.slippage or 0)
            for t in trades
            if getattr(t, "executed_at", None) and _d(t.executed_at) >= rw_start
        )
        result["rules_window"] = {
            "since": str(rw_start),
            "trading_days": rw_total,
            "min_trading_days": min_days,
            "measured_days": rw_snap - rw_recon,
            "reconstructed_days": rw_recon,
            "measured_coverage": round((rw_snap - rw_recon) / rw_total, 4) if rw_total else 0.0,
            "total_costs": round(rw_costs, 2),
        }
    if promotion.get("paper_only", False):
        # 운영 일수는 남겨 두되, 이전 규칙의 기록으로 새 정책이 통과하지 않게 한다.
        result["operation_verdict"] = result["verdict"]
        result["paper_only"] = True
        if result["verdict"] == "PASS_CANDIDATE":
            result["verdict"] = "WAIT"
        note = str(promotion.get("review_note") or
                   "변경한 운용 규칙을 모의투자로 검증하고 있습니다. 실전 전환은 제한됩니다.")
        result["issues"].append(note)
        # 화면이 이 상시 안내를 '확인할 항목'과 구분할 수 있게 따로도 둔다 — 섞여 있으면
        # 적립금 미기록 같은 실제 할 일을 가린다(2026-09 적립 알림이 이 문구에 가려졌다).
        result["review_note"] = note

    if result["entry_status"]["status"] == "BLOCKED":
        result.setdefault("operation_verdict", result["verdict"])
        if result["verdict"] == "PASS_CANDIDATE":
            result["verdict"] = "WAIT"
        result["issues"].extend(result["entry_status"]["reasons"])
    return result, basket_name
