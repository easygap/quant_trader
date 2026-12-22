"""적립 입금 기록 CLI — 계정 현금에 외부 입금을 반영한다 (docs/POCKET_TRACK_PLAN.md §4).

입금은 수익이 아니다: 이 기록이 있어야 TWR 수익률이 입금 구간을 분리해 계산한다.
paper는 이 도구가 곧 입금이고, live는 증권사 실입금 후 같은 금액을 여기 기록해야
수익률이 맞는다. 다음 리밸런싱 사이클이 새 현금을 목표 비중대로 흡수한다.

사용:
    .venv\\Scripts\\python.exe tools/record_deposit.py --basket kr_pocket --amount 100000
    .venv\\Scripts\\python.exe tools/record_deposit.py --basket kr_pocket --amount 100000 --note "7월 적립"
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from loguru import logger  # noqa: E402


def record_basket_deposit(
    basket_name: str,
    amount: float,
    note: str = "",
    *,
    request_id: str | None = None,
) -> dict:
    """바스켓 적립 입금 기록 — CLI와 웹 대시보드가 공유하는 단일 검증·기록 경로.

    검증: 금액 양수, 바스켓 존재, 과거 소급 금지(마지막 스냅샷 이후만 — TWR 체인 보호).
    occurred_at은 항상 now(서버 시각) — 웹에서 소급 조작 불가.
    반환: {ok, error?, account_key, flow_id?, deposits_total?, principal?}
    """
    from config.config_loader import Config
    from core.basket_rebalancer import BasketRebalancer, rebalance_live_strategy_id
    from database.models import init_database
    from database.repositories import (
        get_cash_flow_total,
        get_latest_snapshot_summary,
        record_cash_flow,
    )

    import math

    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "금액은 숫자로 입력하세요"}
    # isfinite 필수: json.loads는 Infinity/NaN 리터럴을 기본 허용하고, NaN은
    # `<= 0` 비교가 False라 양수 검사를 그대로 통과한다 — 기록되면 현금·원금·TWR
    # 합산이 전부 오염된다(웹 POST·CLI --amount inf 둘 다 실제로 뚫리던 구멍).
    if not math.isfinite(amount):
        return {"ok": False, "error": "금액을 다시 확인하세요"}
    if amount <= 0:
        return {"ok": False, "error": "금액은 0원보다 커야 합니다"}
    # note는 컬럼 정의가 200자지만 SQLite는 길이를 강제하지 않는다 — 서버측 절단.
    note = str(note or "")[:200]

    init_database()
    config = Config.get()
    baskets = BasketRebalancer._load_baskets_config()
    if basket_name not in baskets:
        return {"ok": False, "error": f"'{basket_name}' 계좌가 설정에 없습니다"}
    account_key = rebalance_live_strategy_id(basket_name)
    basket_capital = (baskets.get(basket_name) or {}).get("initial_capital")
    mode = (
        "live"
        if str(config.trading.get("mode", "paper")).lower() == "live"
        else "paper"
    )

    now = datetime.now()
    prev = get_latest_snapshot_summary(account_key=account_key, mode=mode)
    if prev is not None:
        boundary = prev.get("created_at") or prev.get("date")
        if boundary is not None and now <= boundary:
            return {"ok": False, "error": "마지막 자산 기록보다 앞선 시각으로는 기록할 수 없습니다"}

    flow_id = record_cash_flow(
        amount=amount, account_key=account_key, occurred_at=now,
        note=note or "", mode=mode, request_id=request_id,
    )
    deposits = get_cash_flow_total(account_key=account_key, mode=mode)
    out = {
        "ok": True, "account_key": account_key, "flow_id": int(flow_id),
        "amount": amount, "deposits_total": float(deposits),
    }
    if basket_capital is not None:
        out["principal"] = float(basket_capital) + float(deposits)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="적립금을 기록합니다. 모의투자는 기록하면 바로 입금되고, 실계좌는 실제로 입금한 뒤에 기록합니다.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--basket", type=str, help="계좌 이름 (예: kr_pocket)")
    group.add_argument("--account-key", type=str, help="계좌 키를 직접 적을 때")
    parser.add_argument("--amount", type=float, required=True, help="입금액(원)")
    parser.add_argument("--note", type=str, default="", help="메모 (예: 7월 적립)")
    args = parser.parse_args()

    if args.basket:
        # 웹 대시보드와 동일한 단일 검증·기록 경로.
        result = record_basket_deposit(args.basket, args.amount, note=args.note)
        if not result.get("ok"):
            logger.error("입금 기록 실패: {}", result.get("error"))
            return 1
        if result.get("principal") is not None:
            logger.info(
                "입금 기록 완료 (id={}): {} +{:,.0f}원 — 누적 입금 {:,.0f}원, 누적 원금 {:,.0f}원",
                result["flow_id"], result["account_key"], args.amount,
                result["deposits_total"], result["principal"],
            )
        else:
            logger.info(
                "입금 기록 완료 (id={}): {} +{:,.0f}원 — 누적 입금 {:,.0f}원",
                result["flow_id"], result["account_key"], args.amount, result["deposits_total"],
            )
        logger.info("다음 자동매매 때 목표 비중에 맞춰 삽니다. 하루 매매 한도가 있어 며칠에 나눠 살 수도 있습니다.")
        return 0

    # --account-key 직접 지정 경로 (바스켓 문맥 없음 — 원금 표기 생략)
    import math

    if not math.isfinite(args.amount) or args.amount <= 0:
        logger.error("금액을 다시 확인하세요: {}", args.amount)
        return 1

    from database.models import init_database
    from database.repositories import (
        get_cash_flow_total,
        get_latest_snapshot_summary,
        record_cash_flow,
    )
    from config.config_loader import Config

    init_database()
    config = Config.get()
    account_key = args.account_key
    mode = (
        "live"
        if str(config.trading.get("mode", "paper")).lower() == "live"
        else "paper"
    )

    now = datetime.now()
    # 과거 소급 금지: 마지막 스냅샷 이전 시각의 입금은 TWR 체인이 중화하지 못해
    # (그 구간 수익률이 이미 확정됨) 수익률이 왜곡된다 — fail-closed.
    prev = get_latest_snapshot_summary(account_key=account_key, mode=mode)
    if prev is not None:
        boundary = prev.get("created_at") or prev.get("date")
        if boundary is not None and now <= boundary:
            logger.error(
                "입금 시각({})이 마지막 스냅샷({}) 이전입니다 — 과거 소급 기록은 지원하지 않습니다.",
                now, boundary,
            )
            return 1

    flow_id = record_cash_flow(
        amount=float(args.amount), account_key=account_key,
        occurred_at=now, note=args.note, mode=mode,
    )
    deposits = get_cash_flow_total(account_key=account_key, mode=mode)
    logger.info(
        "입금 기록 완료 (id={}): {} +{:,.0f}원 — 누적 입금 {:,.0f}원",
        flow_id, account_key, args.amount, deposits,
    )
    logger.info("다음 자동매매 때 목표 비중에 맞춰 삽니다. 하루 매매 한도가 있어 며칠에 나눠 살 수도 있습니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
