"""오늘의 시장 자료를 모아 저장한다. 주문이나 목표 비중에는 쓰지 않는다.

    python tools/market_board.py              # 수집하고 저장
    python tools/market_board.py --show       # 저장된 자료를 글로 보기
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--show", action="store_true", help="새로 받지 않고 저장해 둔 데이터만 보여 준다")
    args = parser.parse_args()
    from core.market_board import collect_market_board, read_market_board, save_market_board

    if not args.show:
        fresh = collect_market_board()
        if fresh["status"] == "unavailable" and read_market_board()["status"] in {"ready", "partial", "stale"}:
            # 빈 자료로 덮으면 화면의 시세와 함께 손절 경고도 사라진다.
            print("시세를 받지 못해 앞서 저장한 자료를 그대로 둡니다.")
            for issue in fresh["issues"]:
                print(f"! {issue}")
            return 1
        save_market_board(fresh)
    board = read_market_board()
    print(f"오늘의 시장 | {board.get('as_of') or '데이터 없음'} 종가 기준 | {board['status']}")
    for line in board.get("headline") or []:
        print(f"- {line}")
    for issue in board.get("issues") or []:
        print(f"! {issue}")
    return 0 if board["status"] in {"ready", "partial"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
