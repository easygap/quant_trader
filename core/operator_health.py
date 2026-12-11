"""운영자 아침 점검용 통합 헬스 요약.

기존에는 운영자가 시스템 상태를 파악하려면 여러 도구를 따로 돌려야 했다:
  - paper_runtime_status.py --all       (전략별 runtime state)
  - evaluate_and_promote.py --check-only (artifact 동기화/freshness)
  - current_blockers.json 직접 확인       (go_live, hard_blockers)

이 모듈은 그 신호들을 하나로 모아 단일 verdict(OK / ATTENTION / BLOCKED)와
사람이 읽는 요약을 만든다. 순수 함수라 외부 상태를 직접 읽지 않고 주입받은
데이터로만 판정하므로 단위 테스트가 쉽다.

verdict 규칙(보수적 — 의심스러우면 주의 이상). '운영 건강(장애)'과 'live 승격
게이트(진행 단계)'를 구분한다 — 승격 NO-GO(live 후보 없음)는 장애가 아니라 상태이고,
알파 없음이 정착 결론인 체제에서는 상시 NO-GO가 정상이므로 전체 verdict에 합산하지
않는다(헤드라인의 게이트 라벨로 보고; 매일 빨강이면 진짜 장애를 못 알아본다):
  - BLOCKED  : frozen 전략 존재, 또는 바스켓 운영 차단 수준 이상.
  - ATTENTION: degraded 전략, manual freeze, 최근 anomaly,
               바스켓 스냅샷 끊김, 또는 게이트 artifact의 '장애성' 신호(부재/stale/표기 불일치).
  - OK       : 위 어느 것에도 안 걸림. (게이트 NO-GO 여부와 무관.
               blocked_insufficient_evidence도 같은 이유로 라벨만 남기고 합산하지 않는다)
"""

from __future__ import annotations

import math
from typing import Any, Iterable

# verdict 우선순위 (높을수록 심각)
_VERDICT_RANK = {"OK": 0, "ATTENTION": 1, "BLOCKED": 2}

# runtime state별 분류
_BLOCKING_STATES = {"frozen"}
_ATTENTION_STATES = {"degraded"}
# 승격 파이프라인 대기 상태 — 장애가 아니라 '증거 축적 전'이라는 단계 표시다.
# 알파 부재가 정착 결론인 현 체제에서 연구 전략들은 이 상태가 상시 정상이므로,
# verdict를 올리면 헬스가 영원히 ATTENTION이 되어 진짜 장애를 못 알아보게 된다
# (게이트 NO-GO를 라벨로 강등한 것과 같은 원칙). 노트로는 계속 표시한다.
_EXPECTED_IDLE_STATES = {"blocked_insufficient_evidence"}


def _worst(*verdicts: str) -> str:
    """주어진 verdict 중 가장 심각한 것을 반환."""
    worst = "OK"
    for v in verdicts:
        if _VERDICT_RANK.get(v, 0) > _VERDICT_RANK[worst]:
            worst = v
    return worst


def summarize_runtime_state(state: Any) -> dict[str, Any]:
    """단일 RuntimeState(또는 동등 객체)를 verdict + 요약으로 환원한다.

    state는 .state / .strategy / .manual_freeze / .last_anomalies 속성을 가진 객체.
    """
    name = getattr(state, "strategy", "?")
    s = getattr(state, "state", "unknown")
    manual_freeze = bool(getattr(state, "manual_freeze", False))
    anomalies = list(getattr(state, "last_anomalies", []) or [])

    if s in _BLOCKING_STATES:
        verdict = "BLOCKED"
    elif s in _ATTENTION_STATES or manual_freeze or anomalies:
        verdict = "ATTENTION"
    else:
        verdict = "OK"

    notes = []
    if s in _BLOCKING_STATES:
        notes.append(f"state={s}")
    elif s in _ATTENTION_STATES:
        notes.append(f"state={s}")
    elif s in _EXPECTED_IDLE_STATES:
        notes.append(f"state={s} (승격 대기 — 정상)")
    if manual_freeze:
        notes.append("manual_freeze")
    if anomalies:
        notes.append(f"anomalies={len(anomalies)}")

    return {
        "strategy": name,
        "state": s,
        "verdict": verdict,
        "manual_freeze": manual_freeze,
        "anomaly_count": len(anomalies),
        "notes": notes,
    }


def summarize_blockers(blockers: dict[str, Any] | None) -> dict[str, Any]:
    """current_blockers.json 페이로드를 verdict + 요약으로 환원한다."""
    if not blockers:
        return {
            "verdict": "ATTENTION",
            "go_live": False,
            "hard_blocker_count": 0,
            "notes": ["current_blockers 없음/로드 실패"],
            "freshness_stale": True,
            "gate_health_issue": True,
        }

    hard = list(blockers.get("hard_blockers") or [])
    go_live = bool(blockers.get("go_live", False))
    live_candidates = list(blockers.get("live_candidates") or [])
    freshness = blockers.get("promotion_artifact_freshness") or {}
    # freshness가 dict면 stale 여부를 본다(없으면 보수적으로 미상=stale 취급하지 않음).
    stale = False
    if isinstance(freshness, dict):
        stale = bool(freshness.get("stale", False)) or freshness.get("status") in ("stale", "expired")

    notes = []
    verdict = "OK"
    gate_health_issue = False  # '장애성' 신호(artifact 부재/stale/표기 불일치) — NO-GO 자체와 구분
    if hard:
        verdict = "BLOCKED"
        notes.append(f"hard_blockers={len(hard)}")
    if stale:
        verdict = _worst(verdict, "BLOCKED")
        notes.append("artifact_stale")
        gate_health_issue = True
    # go_live=false인데 live_candidates가 비어있지 않으면 표기 불일치(주의).
    if not go_live and live_candidates:
        verdict = _worst(verdict, "ATTENTION")
        notes.append("go_live=false_but_live_candidates_present")
        gate_health_issue = True

    return {
        "verdict": verdict,
        "go_live": go_live,
        "live_candidates": live_candidates,
        "hard_blocker_count": len(hard),
        "hard_blockers": hard,
        "freshness_stale": stale,
        "gate_health_issue": gate_health_issue,
        "notes": notes,
    }


def structural_deployment_tolerance(
    truncation_unit_value: float | None,
    total_value: float | None,
    floor_tolerance: float = 0.05,
) -> float:
    """배치율 허용 오차의 구조 하한 — 정수 주식 절사가 만드는 불가피한 미달을 반영(순수).

    truncation_unit_value는 '자동으로 메울 수 없는 미달 금액'이다. 헬스는
    unfixable_deployment_gap(max(band, 가장 싼 집행 가능 묶음의 절반))을 넘긴다 —
    보충 매수가 생긴 뒤로는 그 이상 남는 미달은 절사가 아니라 누수다(2026-09-23 수정:
    예전 호출부는 보유 슬롯별 1주 가격의 합을 넘겨 9종목 바스켓의 허용이 20%p까지
    벌어졌다).
    잔고가 커지면 구조 하한이 저절로 조여져 floor가 다시 지배한다.

    반환: max(floor_tolerance, truncation_unit_value/total_value). 입력 불충분 시 floor.
    """
    try:
        unit = float(truncation_unit_value or 0)
        total = float(total_value or 0)
    except (TypeError, ValueError):
        return float(floor_tolerance)
    if unit <= 0 or total <= 0:
        return float(floor_tolerance)
    return max(float(floor_tolerance), unit / total)


def unfixable_deployment_gap(
    lot_prices: Iterable[Any],
    total_value: Any,
    *,
    min_trade: float = 0.0,
    band: float = 0.0,
) -> float:
    """배치율 보충 매수가 메우지 못하고 남길 수 있는 최대 미달 금액(원). 순수 함수.

    2026-08-26부터 리밸런서는 집계 미달이 band를 넘으면 min_trade를 넘기는 최소
    정수주 묶음을 산다. 한 묶음은 '사면 격차가 줄어들 때'(묶음 < 남은 격차 × 2)만 사고,
    남은 격차가 band 이하가 되면 멈춘다. 그래서 막힌 슬롯이 없는 정상 상태의 미달은
    max(band, 가장 싼 묶음의 절반)을 넘지 않는다 — 그 이상 남아 있으면 절사가 아니라
    누수(또는 종목 상한에 막힌 상태)다.

    예전 허용 하한은 보유 슬롯별 1주 가격을 전부 더했다(보충 매수가 없던 시절의 근거).
    9종목 바스켓에서 그 합은 총자산의 20%에 달해 5%p 감시가 사실상 꺼져 있었다 —
    8/07~8/26 현금 래칫(61% → 54.9%)이 그 상태로도 OK였다.

    반환: max(band × total, 가장 싼 묶음 / 2). 가격이나 총액이 없으면 0(설정 허용값만 적용).
    """
    try:
        total = float(total_value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(total) or total <= 0:
        return 0.0
    lots = []
    for raw in lot_prices or []:
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        qty = max(1, math.ceil(float(min_trade or 0) / price))
        lots.append(qty * price)
    if not lots:
        return 0.0
    return max(max(0.0, float(band or 0)) * total, min(lots) / 2)


def summarize_deployment(
    deployment_ratio: float | None,
    design_fraction: float | None,
    *,
    tolerance: float = 0.05,
) -> dict[str, Any]:
    """집계 배치율(총자산 중 실제 주식비중)이 설계에서 크게 벗어났는지 판정(순수 함수).

    한 달 운영 리뷰(docs/PAPER_MONTH1_REVIEW_AND_PLAN.md P1-5)의 배경: 종목별 드리프트
    트리거는 '집계 배치율' 이탈(예: 실효 61% vs 설계 80%)을 영영 못 본다. 여기서 그 이탈을
    운영자 헬스에 보여 준다. 실제가 설계에서 tolerance(기본 5%p)를 넘게 벗어나면 ATTENTION.

    초과 배치도 본다. 전 종목이 같이 오르면 종목별 비중은 그대로라 리밸런서가 줄이지
    않는다 — 60/40 설계가 조용히 70/30이 된다(현금 래칫의 반대 방향, 운영 원칙 4).

    반환: {verdict(OK|ATTENTION), note(str|None), deployment_ratio, design_fraction, shortfall}
    shortfall = 설계 - 실제 (음수면 초과 배치)
    """
    if deployment_ratio is None or design_fraction is None:
        return {
            "verdict": "OK", "note": None,
            "deployment_ratio": deployment_ratio, "design_fraction": design_fraction,
            "shortfall": None,
        }
    shortfall = float(design_fraction) - float(deployment_ratio)
    verdict, note = "OK", None
    if shortfall > tolerance:
        verdict = "ATTENTION"
        note = (
            f"주식 배치율 {deployment_ratio:.0%} < 설계 {design_fraction:.0%} "
            f"({-shortfall * 100:.1f}%p) — 미체결 슬롯/자본 점검"
            " (1주 단위라 못 사는 경우면 다음 적립 뒤에 채워진다)"
        )
    elif -shortfall > tolerance:
        verdict = "ATTENTION"
        note = (
            f"주식 배치율 {deployment_ratio:.0%} > 설계 {design_fraction:.0%} "
            f"(+{-shortfall * 100:.1f}%p) — 주가가 올라 주식 비중이 설계보다 높다. 종목마다 "
            "조금씩이라 리밸런서가 줄이지 않으니 비중을 조정할지 판단할 것"
        )
    return {
        "verdict": verdict, "note": note,
        "deployment_ratio": float(deployment_ratio), "design_fraction": float(design_fraction),
        "shortfall": shortfall,
    }


def summarize_contribution_plan(
    basket_name: str,
    plan_cfg: dict[str, Any] | None,
    last_flow_date: Any,
    track_start_date: Any,
    today: Any,
    grace_days: int = 7,
) -> dict[str, Any]:
    """적립 계획(contribution_plan)이 실제로 이행되고 있는지 판정한다. 순수 함수.

    적립식 트랙의 수익 엔진은 '매월 넣는 돈' 그 자체다 — 적립이 멈추면 잔고가 1주
    단위를 못 넘겨 배치율이 영영 수렴하지 않고, 트랙은 표면상 정상(스냅샷 저장됨,
    주문 실패 0건)으로 보이면서 설계대로 굴러가지 않는다. 실측(2026-08-26 점검):
    kr_pocket의 cash_flows가 8월 내내 비어 있었는데 헬스는 26일간 ✅ OK만 반환했다.

    반환: {"verdict": "OK"|"ATTENTION", "note": str, "days_since": int|None}
    """
    def _d(v: Any):
        return v.date() if hasattr(v, "date") and callable(getattr(v, "date")) else v

    cfg = plan_cfg or {}
    if cfg.get("enabled") is not True:
        return {"verdict": "OK", "note": "", "days_since": None}

    today_d = _d(today)
    cadence = str(cfg.get("cadence", "monthly")).lower()
    period_days = {"weekly": 7, "monthly": 31, "quarterly": 92}.get(cadence, 31)
    amount = cfg.get("amount")
    amount_txt = f"{float(amount):,.0f}원 " if amount is not None else ""

    if last_flow_date is None:
        start = _d(track_start_date) if track_start_date is not None else None
        if start is None:
            return {"verdict": "OK", "note": "", "days_since": None}
        elapsed = (today_d - start).days
        if elapsed <= period_days + grace_days:
            return {"verdict": "OK", "note": "", "days_since": elapsed}
        return {
            "verdict": "ATTENTION",
            "note": (
                f"'{basket_name}' {cadence} 적립 {amount_txt}미실행 — 트랙 개시 {elapsed}일 "
                f"동안 입금 기록 0건. 적립이 이 트랙의 수익 엔진이므로 배치율이 수렴하지 않는다"
            ),
            "days_since": elapsed,
        }

    days_since = (today_d - _d(last_flow_date)).days
    if days_since <= period_days + grace_days:
        return {"verdict": "OK", "note": "", "days_since": days_since}
    return {
        "verdict": "ATTENTION",
        "note": (
            f"'{basket_name}' {cadence} 적립 {amount_txt}지연 {days_since}일 "
            f"(마지막 입금 {_d(last_flow_date)})"
        ),
        "days_since": days_since,
    }


def repeated_rejection_notes(
    events: list[tuple[Any, Any, Any, Any]],
    today: Any,
    *,
    fills: list[tuple[Any, Any, Any]] | None = None,
    cycles: list[tuple[Any, Any, Any, Any]] | None = None,
    min_days: int = 3,
    window_days: int = 14,
    stale_days: int = 4,
    limit: int = 5,
) -> list[str]:
    """같은 종목의 매수가 같은 이유로 며칠째 거부되는지 찾는다.

    events: (created_at, strategy, symbol, message) 목록. message는 '매수 거부 {종목}: {사유}' 형식.
    fills: (executed_at, account_key, symbol) 목록 — 실제로 체결된 매수.
    cycles: (created_at, event_type, strategy, message) 목록 — CYCLE_START·CYCLE_ERROR·CYCLE_END.
    배치율 미달 경보는 '주식이 모자라다'만 알려 주고 왜 못 사는지는 보여 주지 않았다.
    2026-10-29부터 6주 동안 대형주 계좌 매수 41건이 '실적일 조회 불가'로 거부됐는데 아침
    점검에는 배치율 미달만 보였다. 사유를 묶어 '며칠째 같은 이유'로 보여 준다.

    지금도 막혀 있는 것만 보여 준다. 다음 중 하나면 뺀다.
    - 마지막 거부 뒤에 그 종목이 체결됐다.
    - 마지막 거부 뒤에 시작한 사이클이 그 계좌에서 오류 없이 끝났는데 다시 거부되지 않았다.
      12/11 카카오는 거부 원인이 풀렸지만 이미 목표 비중이라 사지 않았다. 체결이 없다고
      경보를 남기면 원인이 풀렸는데도 '3일째 거부됨'이 며칠 더 뜬다.
    - 거부가 stale_days(달력일) 넘게 끊겼다. 사이클 기록이 없을 때를 대비한 마지막 장치다.
      주말과 하루짜리 휴일은 넘기도록 기본값을 4일로 둔다.
    """
    def _day(value: Any):
        if hasattr(value, "date") and callable(getattr(value, "date")):
            return value.date()
        return value

    today_d = _day(today)
    groups: dict[tuple[str, str, str], list] = {}
    for created_at, strategy, symbol, message in events or []:
        day = _day(created_at)
        if day is None or today_d is None or (today_d - day).days > window_days:
            continue
        text = str(message or "")
        cause = text.split(": ", 1)[1] if ": " in text else text
        cause = cause.split(":", 1)[0].strip() or "사유 미상"
        key = (str(strategy or "-"), str(symbol or "-"), cause[:60])
        groups.setdefault(key, []).append(created_at)

    last_fill: dict[tuple[str, str], Any] = {}
    for executed_at, account_key, symbol in fills or []:
        if executed_at is None:
            continue
        fk = (str(account_key or "-"), str(symbol or "-"))
        if fk not in last_fill or executed_at > last_fill[fk]:
            last_fill[fk] = executed_at

    # 끝까지 돈 사이클: (시작 시각, 시작 메시지, 그 사이클에서 오류가 난 strategy 모음).
    # CYCLE_END는 바스켓 하나가 실패해도 남으므로 그 바스켓의 CYCLE_ERROR를 같이 본다.
    finished: list[tuple[Any, str, set]] = []
    current: list | None = None
    timed = [c for c in (cycles or []) if c and c[0] is not None]
    try:
        timed.sort(key=lambda c: c[0])
    except TypeError:
        timed = []
    for created_at, event_type, strategy, message in timed:
        if event_type == "CYCLE_START":
            current = [created_at, str(message or ""), set()]
        elif current is None:
            continue
        elif event_type == "CYCLE_ERROR":
            current[2].add(str(strategy or "*"))
        elif event_type == "CYCLE_END":
            finished.append((current[0], current[1], current[2]))
            current = None

    def _clean_cycle_after(strategy: str, last: Any) -> bool:
        account = strategy.split(":", 1)[-1]
        for started, message, errors in finished:
            try:
                if not started > last:
                    continue
            except TypeError:
                continue
            if "[" in message and account not in message:
                continue  # 이 바스켓을 돌리지 않은 사이클
            if strategy in errors or "*" in errors:
                continue
            return True
        return False

    def _still_blocked(key: tuple[str, str, str], stamps: list) -> bool:
        last = max(stamps)
        if today_d is not None and (today_d - _day(last)).days > stale_days:
            return False
        if _clean_cycle_after(key[0], last):
            return False
        filled = last_fill.get((key[0], key[1]))
        if filled is None:
            return True
        try:
            return not filled > last
        except TypeError:  # 날짜와 시각이 섞여 들어온 경우는 날짜로 비교한다.
            return not _day(filled) >= _day(last)

    repeated = []
    for key, stamps in groups.items():
        days = {_day(s) for s in stamps}
        if len(days) >= min_days and _still_blocked(key, stamps):
            repeated.append((len(days), min(days), max(days), key))
    repeated.sort(reverse=True)
    notes = []
    for count, first, last, (strategy, symbol, cause) in repeated[:limit]:
        account = strategy.split(":", 1)[-1]
        notes.append(
            f"'{account}' {symbol} 매수가 {count}일째 같은 이유로 거부됨({first}~{last}): {cause}"
        )
    if len(repeated) > limit:
        notes.append(f"같은 이유로 반복 거부된 종목 {len(repeated) - limit}건 더 있음")
    return notes


def summarize_basket_operation(
    enabled_baskets: list[str],
    last_snapshot_date: Any,
    position_count: int,
    today: Any,
    max_stale_calendar_days: int = 4,
    deployment_ratio: float | None = None,
    design_fraction: float | None = None,
    deployment_tolerance: float = 0.05,
    contribution_notes: list[str] | None = None,
    data_notes: list[str] | None = None,
) -> dict[str, Any]:
    """바스켓 paper 운영(트랙레코드 축적) 상태를 verdict + 요약으로 환원한다.

    배포 수익경로(바스켓 buy&hold)는 일일 NAV 스냅샷 시계열이 생명이다 — 일일
    사이클(스케줄 작업 또는 --mode rebalance)이 조용히 멈추면 60영업일 평가에
    구멍이 난다. 여기서 그 끊김을 운영자 아침 점검에 노출한다.

    규칙(보수적):
      - enabled 바스켓 없음 → OK (운영 안 함은 문제 아님), note만 남김.
      - enabled 있는데 스냅샷이 전혀 없음 → ATTENTION (운영 시작 직후이거나 사이클 미실행).
      - 마지막 스냅샷이 max_stale_calendar_days(기본 4 — 주말+월 휴장 커버) 초과
        경과 → ATTENTION (일일 사이클 중단 의심). 긴 연휴엔 오탐 가능 — 주의 수준이므로 수용.

    last_snapshot_date / today 는 date 또는 datetime(섞여도 됨) — 날짜로 정규화해 비교.
    """
    def _as_date(v: Any):
        return v.date() if hasattr(v, "date") and callable(getattr(v, "date")) else v

    notes: list[str] = []
    if not enabled_baskets:
        return {
            "verdict": "OK",
            "enabled_baskets": [],
            "last_snapshot_date": None,
            "position_count": int(position_count or 0),
            "stale_days": None,
            "deployment_ratio": None,
            "design_fraction": None,
            "notes": ["enabled 바스켓 없음(운영 안 함)"],
        }

    verdict = "OK"
    stale_days = None
    if last_snapshot_date is None:
        verdict = "ATTENTION"
        notes.append("트랙레코드 스냅샷 없음 — 일일 리밸런싱 사이클 미실행 의심")
    else:
        delta = _as_date(today) - _as_date(last_snapshot_date)
        stale_days = int(delta.days)
        if stale_days > max_stale_calendar_days:
            verdict = "ATTENTION"
            notes.append(
                f"스냅샷 끊김 {stale_days}일(마지막 {_as_date(last_snapshot_date)}) — "
                "일일 사이클 중단 의심"
            )

    # 집계 배치율 미달 감시 — 종목별 드리프트가 못 보는 설계 대비 이탈을 표면화.
    dep = summarize_deployment(
        deployment_ratio, design_fraction, tolerance=deployment_tolerance,
    )
    if dep["verdict"] == "ATTENTION":
        verdict = "ATTENTION"
        if dep["note"]:
            notes.append(dep["note"])

    # 적립 미실행 — 적립식 트랙에서는 '주문 실패 0건'과 무관하게 설계가 안 돌아가는 상태다.
    for note in contribution_notes or []:
        verdict = "ATTENTION"
        notes.append(note)

    # 위험 관리(오버레이) 입력 문제 — 켜 둔 추세 필터가 오래된 자료로 동결되면 설정상
    # 켜져 있어도 실제로는 꺼진 것과 같다. 로그에만 있으면 아무도 못 본다.
    for note in data_notes or []:
        verdict = "ATTENTION"
        notes.append(note)

    return {
        "verdict": verdict,
        "enabled_baskets": list(enabled_baskets),
        "last_snapshot_date": _as_date(last_snapshot_date) if last_snapshot_date is not None else None,
        "position_count": int(position_count or 0),
        "stale_days": stale_days,
        "deployment_ratio": dep["deployment_ratio"],
        "design_fraction": dep["design_fraction"],
        "notes": notes,
    }


def build_operator_health(
    runtime_states: list[Any],
    blockers: dict[str, Any] | None,
    basket_operation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """전략별 runtime state + current_blockers (+ 바스켓 운영)를 하나의 헬스 요약으로 합친다.

    basket_operation: summarize_basket_operation에 넘길 raw 입력 dict
      {"enabled_baskets": [...], "last_snapshot_date": date|None,
       "position_count": int, "today": date}. None이면 섹션 생략(하위 호환).

    반환:
      {
        "verdict": "OK" | "ATTENTION" | "BLOCKED",
        "strategy_count": N,
        "strategies": [summarize_runtime_state(...), ...],
        "blockers": summarize_blockers(...),
        "basket": summarize_basket_operation(...) | None,
        "headline": 사람이 읽는 한 줄 요약,
        "attention_items": [...],  # 운영자가 봐야 할 항목들
      }
    """
    strat_summaries = [summarize_runtime_state(s) for s in runtime_states]
    blocker_summary = summarize_blockers(blockers)
    basket_summary = (
        summarize_basket_operation(**basket_operation) if basket_operation is not None else None
    )

    # verdict 합산 원칙: '운영 건강(장애)'과 'live 승격 게이트(진행 단계)'를 구분한다.
    # hard_blocker("live 후보 없음" 등)는 장애가 아니라 승격 파이프라인의 상태이며,
    # 알파 없음이 정착 결론인 현 체제에서는 상시 NO-GO가 정상이다 — 이것을 전체
    # BLOCKED로 합산하면 운영자가 매일 빨강을 보다가 진짜 장애를 못 알아본다(알람
    # 피로). 게이트 차원에서는 '장애성' 신호(artifact 부재/stale/표기 불일치)만
    # ATTENTION으로 합산하고, NO-GO 자체는 헤드라인의 게이트 라벨로 보고한다.
    verdict = "OK"
    for s in strat_summaries:
        verdict = _worst(verdict, s["verdict"])
    # 문자열 매칭 대신 구조 플래그 — 노트 문구가 바뀌어도 강등 로직이 깨지지 않는다.
    gate_health_notes = (
        list(blocker_summary["notes"]) if blocker_summary.get("gate_health_issue") else []
    )
    if gate_health_notes:
        verdict = _worst(verdict, "ATTENTION")
    if basket_summary is not None:
        verdict = _worst(verdict, basket_summary["verdict"])

    attention_items: list[str] = []
    for s in strat_summaries:
        if s["verdict"] != "OK":
            attention_items.append(f"{s['strategy']}: {', '.join(s['notes']) or s['state']}")
    if gate_health_notes:
        attention_items.append("blockers: " + ", ".join(gate_health_notes))
    if basket_summary is not None and basket_summary["verdict"] != "OK":
        attention_items.append("basket: " + ", ".join(basket_summary["notes"]))

    if blocker_summary["go_live"]:
        gate_label = "GO"
    elif blocker_summary["hard_blocker_count"]:
        gate_label = (
            f"NO-GO (hard_blockers={blocker_summary['hard_blocker_count']} — "
            "live 후보 없음은 연구 결론상 정상)"
        )
    else:
        gate_label = "NO-GO"

    n = len(strat_summaries)
    n_ok = sum(1 for s in strat_summaries if s["verdict"] == "OK")
    if verdict == "OK":
        headline = f"운영 정상 — 전략 {n}개 OK | live 승격 게이트: {gate_label}"
    elif verdict == "ATTENTION":
        headline = (
            f"주의 필요 — 전략 {n}개 중 {n_ok}개 OK, 확인 항목 {len(attention_items)}건 "
            f"| live 승격 게이트: {gate_label}"
        )
    else:
        headline = f"차단 상태 — 운영 개입 필요, 확인 항목 {len(attention_items)}건"

    return {
        "verdict": verdict,
        "strategy_count": n,
        "strategies": strat_summaries,
        "blockers": blocker_summary,
        "basket": basket_summary,
        "headline": headline,
        "attention_items": attention_items,
    }
