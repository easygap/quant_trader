#!/usr/bin/env python3
"""Durable, prospective paper validation; no orders or operational DB writes."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.paper_validation import collect_paper_validation, read_paper_validation


# 화면(monitoring/static/operations.js)의 issueLabel과 같은 말을 쓴다.
ISSUE_LABELS = {
    "close_sessions_missing": "종가 기록이 빠진 거래일이 있습니다.",
    "benchmark_missing": "같은 날짜의 지수 종가가 없습니다.",
    "benchmark_source_changed": "지수 데이터 출처가 바뀌어 비교하지 않습니다.",
    "assessment_stale": "마지막 거래일까지 계산이 안 됐습니다.",
    "nonadjacent_close_sessions": "중간에 종가 기록이 빠져 앞뒤 수익률을 이어서 계산하지 않습니다.",
    "close_baseline_link_unverified": "앞뒤 종가 기록이 같은 매매 기록에서 나온 것인지 알 수 없어 이어서 계산하지 않습니다.",
    "close_link_unverified": "앞뒤 종가 기록이 이어지는지 확인하지 못했습니다.",
    "close_twr_link_mismatch": "저장된 누적 수익률이 앞뒤 종가와 맞지 않습니다.",
    "comparison_basis_unverified": "바꾸기 전과 후를 같은 기준으로 잰 기록이 부족합니다.",
    "current_policy_unavailable": "현재 계좌 설정을 읽지 못했습니다.",
    "observed_ledger_revised_or_missing": "종가를 기록한 뒤에 매매 기록이 바뀌었거나 없어졌습니다.",
    "cutoff_ledger_revised_or_missing": "종가를 기록할 때의 매매 기록을 찾지 못했습니다.",
    "close_ledger_quantity_mismatch": "종가 기록의 보유 수량이 매매 기록과 다릅니다.",
    "close_ledger_cash_mismatch": "종가 기록의 현금이 매매 기록과 다릅니다.",
    "close_cash_flow_mismatch": "종가 기록의 입출금이 실제 입출금 기록과 다릅니다.",
    "non_session_close": "휴장일에 남은 종가 기록이 있습니다.",
    "late_close_not_appended": "늦게 들어온 종가 기록은 검증에 넣지 않았습니다.",
    "return_method_changed": "수익률 계산 방식이 바뀐 구간입니다.",
    "initial_capital_changed": "시작 금액이 바뀐 구간입니다.",
    "trading_calendar_unavailable": "거래일 달력을 읽지 못했습니다.",
}


def _issue(value):
    return ISSUE_LABELS.get(value, value)


def _status_label(value):
    return {
        "observed": "계산함", "insufficient_sample": "기록 부족",
        "continuity_unverified": "기록이 중간에 끊김", "linked": "이어서 계산함",
        "unlinked": "이어서 계산할 수 없음", "awaiting_observations": "종가 기다리는 중",
        "unavailable": "자료 없음", "corrupt": "기록 확인 필요", "observing": "기록 쌓는 중",
        "awaiting_forward": "새 종가 기다리는 중", "data_gaps": "빠진 기록 있음",
        "ready_for_review": "기간을 채움, 성적 검토 필요", "inactive": "진행 중인 검증 없음",
    }.get(value, value or "모름")


def _percent(value, unit="%"):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return f"{value:,.2f}{unit}"
    return "—"


def _period(performance):
    performance = performance or {}
    return f"{performance.get('start_date') or '—'} ~ {performance.get('end_date') or '—'}"


def _performance_text(performance):
    performance = performance or {}
    return (f"수익률 {_percent(performance.get('twr_pct'))} · "
            f"지수 {_percent(performance.get('benchmark_return_pct'))} · "
            f"차이 {_percent(performance.get('excess_return_pct'), '%p')} · "
            f"최대 낙폭 {_percent(performance.get('drawdown_pct'))}")


def _change_reasons(values):
    labels = {"first_registration": "처음 등록", "config_changed": "계좌 설정 변경",
              "code_changed": "매매 코드 변경", "protocol_changed": "검증 기준 변경",
              "source_database_changed": "매매 기록 파일 변경"}
    return " · ".join(labels.get(value, value) for value in values or []) or "이유 없음"


def _print_performance_history(histories):
    for history in histories:
        print(f"\n{history.get('basket') or history.get('account_key')} · 전체 성적 "
              f"[{_status_label(history.get('status'))}]")
        print(f"  {_period(history.get('performance'))} · 종가 {history.get('observations', 0)}일 · "
              f"수익률 {history.get('return_observations', 0)}일 · 버전 {history.get('version_count', 0)}개")
        disconnected = history.get("status") == "continuity_unverified"
        print("  " + _performance_text(None if disconnected else history.get("performance")))
        coverage = history.get("coverage") or {}
        print(f"  빠진 종가 {len(coverage.get('missing_sessions') or [])}일 · "
              f"빠진 지수 {len(coverage.get('benchmark_missing_sessions') or [])}일")
        if disconnected:
            print("  기록이 중간에 끊겨 전체 수익률은 계산하지 않았습니다. 이어진 기간끼리는 아래와 같습니다.")
            for index, segment in enumerate(history.get("segments") or [], 1):
                print(f"  이어진 기간 {index} · {_period(segment.get('performance'))} · "
                      f"수익률 {segment.get('return_observations', 0)}일 · "
                      + _performance_text(segment.get("performance")))
        for issue in history.get("issues") or []:
            print(f"  확인할 점: {_issue(issue)}")
        versions = history.get("versions") or []
        labels = {version["cohort_id"]: f"버전 {index}" for index, version in enumerate(versions, 1)}
        print("  규칙 버전별 성적 (끝난 버전 포함):")
        for version in versions:
            label = labels[version["cohort_id"]]
            fingerprint = version.get("fingerprint") or {}
            print(f"    {label} · {'현재' if version.get('active') else '종료'} · "
                  f"코드 {str(fingerprint.get('code') or '—')[:10]} · "
                  f"{_period(version.get('performance'))} · 종가 {version.get('observations', 0)}일 · "
                  f"수익률 {version.get('return_observations', 0)}일")
            print(f"      {_change_reasons(version.get('registration_reason'))} · "
                  + _performance_text(version.get("performance")))
            for issue in version.get("issues") or []:
                print(f"      확인할 점: {_issue(issue)}")
        comparisons = history.get("comparisons") or []
        print(f"  규칙을 바꾸기 전과 후: {len(comparisons)}건")
        for comparison in comparisons:
            print(f"    {labels.get(comparison.get('before_cohort_id'), '이전 버전')} → "
                  f"{labels.get(comparison.get('after_cohort_id'), '다음 버전')} · "
                  f"{comparison.get('changed_at') or '—'} · "
                  f"{_change_reasons(comparison.get('change_reasons'))}")
            transition = comparison.get("transition") or {}
            print(f"      바꾼 날: {_status_label(transition.get('status'))} · {_period(transition)}")
            if transition.get("status") == "linked":
                print("      " + _performance_text(transition))
            window = comparison.get("matched_window") or {}
            print(f"      같은 일수로 비교: {_status_label(window.get('status'))} · "
                  f"앞뒤 {window.get('intervals', 0)}일씩 (바꾼 날 제외)")
            if window.get("status") == "observed":
                for key, label in (("before", "바꾸기 전"), ("after", "바꾼 뒤")):
                    print(f"        {label} {_period(window.get(key))} · " + _performance_text(window.get(key)))
                print(f"        달라진 폭: 수익률 {_percent(window.get('twr_change_pp'), '%p')} · "
                      f"지수와의 차이 {_percent(window.get('excess_change_pp'), '%p')}")
            for issue in (transition.get("issues") or []) + (window.get("issues") or []):
                print(f"      확인할 점: {_issue(issue)}")
    if histories:
        print("\n전체 성적은 규칙을 바꿔도 이어서 계산하고, 검증 일수는 바꾼 날부터 다시 셉니다.\n"
              "바꾸기 전과 후는 시장 상황도 달라서, 수익률 차이만 보고 규칙이 좋아졌다고 할 수는 없습니다.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="모의투자를 종가로 매일 기록하며 검증합니다. 주문하지 않고 매매 기록도 바꾸지 않습니다.")
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="지금 기준으로 종가, 입출금, 지수를 기록")
    collect.add_argument("--db-path", type=Path, help="읽어 올 매매 기록 파일 (읽기만 합니다)")
    collect.add_argument("--config-path", type=Path)
    show = commands.add_parser("status", help="저장된 결과만 보기")
    for subcommand in (collect, show):
        subcommand.add_argument("--output-dir", type=Path)
        subcommand.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = (collect_paper_validation(args.db_path, config_path=args.config_path, output_dir=args.output_dir)
                  if args.command == "collect" else read_paper_validation(args.output_dir))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            print(f"모의투자 검증: {_status_label(result['status'])}. 기간을 채워도 실전으로 자동 전환되지 않습니다.")
            _print_performance_history(result.get("performance_history") or [])
            print("\n규칙 버전별 검증 일수:")
            for row in result["cohorts"]:
                print(f"{row['basket']} [{_status_label(row['status'])}] "
                      f"{row['return_observations']}/{row['minimum_observations']}일 · {row['started_at']} 시작")
                if row["issues"]:
                    print("  " + " ".join(map(_issue, row["issues"])))
            for issue in result["issues"]:
                print(_issue(issue))
        return 2 if result["status"] in {"unavailable", "corrupt"} else 0
    except (ValueError, OSError) as exc:
        print(f"paper validation failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
