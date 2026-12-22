#!/usr/bin/env python3
"""Import or inspect curated hypotheses; no news collection or trading side effects."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from core.research_evidence import import_research_evidence, read_evidence_journal


# 화면(monitoring/static/research.js)과 같은 말을 쓴다.
STATUS = {"CURRENT": "지켜보는 중", "STALE": "다시 볼 날 지남", "UPCOMING": "발표 대기", "UNVERIFIED": "확인 부족",
          "OK": "이상 없음", "ATTENTION": "다시 볼 것 있음", "EMPTY": "적어 둔 것 없음"}
ISSUES = {"UNKNOWN_PUBLICATION": "발표 시각을 확인하지 못했습니다.", "REVIEW_DUE": "다시 보기로 한 날이 지났습니다.",
          "EXPIRED": "오래된 메모입니다. 그대로 믿지 마세요.", "FUTURE_PUBLICATION": "아직 발표되지 않은 자료입니다."}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="직접 조사한 투자 아이디어를 출처와 접을 조건까지 적어 둡니다. 주문으로 이어지지는 않습니다.")
    parser.add_argument("--journal-dir", help="기록 폴더 (기본 data/research_evidence)")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("import", help="JSON 파일의 내용을 새 버전으로 추가")
    add.add_argument("source", type=Path)
    show = commands.add_parser("list", help="적어 둔 내용 보기")
    show.add_argument("--as-of", help="이 시각까지 적은 내용만 봅니다. 예: 2026-10-13T11:00:00+09:00")
    show.add_argument("--symbol", action="append", help="이 종목과 관련된 것만 봅니다 (여러 번 쓸 수 있음)")
    show.add_argument("--limit", type=int, default=50)
    show.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "import":
            result = import_research_evidence(args.source, args.journal_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        result = read_evidence_journal(args.journal_dir, as_of=args.as_of, symbols=args.symbol, limit=args.limit)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"투자 아이디어 {result['total']}개 · {STATUS.get(result['status'], result['status'])} · {result['as_of']}")
            print("발표 시각은 직접 입력한 값입니다. 매매 신호로 쓰지 않습니다.")
            for entry in result["entries"]:
                print(f"[{STATUS.get(entry['status'], entry['status'])}] {entry['title']} (v{entry['version']}, {entry['observed_at']} 작성)")
                print(f"  생각: {entry['thesis']}")
                print(f"  접을 조건: {entry['invalidation_condition']}")
                if entry["issues"]:
                    print(f"  확인할 점: {' '.join(ISSUES.get(i, i) for i in entry['issues'])}")
            for issue in result["issues"]:
                print(f"기록 오류: {issue}")
        return 2 if result["issues"] else 0
    except (OSError, ValueError) as exc:
        print(f"research evidence: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
