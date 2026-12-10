#!/usr/bin/env python3
"""시장 국면판과 바스켓별 충격 시나리오를 지금 바로 본다. 주문을 만들지 않는다.

주간 보고(금요일)에 같은 내용이 들어가지만, 급락한 날처럼 주중에 확인하고 싶을 때 쓴다.

    python tools/market_regime.py               # 국면판 + 켜진 바스켓 전체
    python tools/market_regime.py --basket kr_pocket
    python tools/market_regime.py --no-stress   # 국면판만
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--basket", help="이 바스켓만 충격 시나리오를 계산")
    parser.add_argument("--no-stress", action="store_true", help="충격 시나리오 생략")
    args = parser.parse_args(argv)

    import main as app
    from core.basket_rebalancer import BasketRebalancer, rebalance_live_strategy_id
    from database.models import PortfolioSnapshot, get_session, init_database

    now = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)
    print("[시장 국면]")
    for line in app._build_market_board_lines(now) or ["KODEX 200 종가를 가져오지 못했습니다"]:
        print("  " + line)
    if args.no_stress:
        return 0

    init_database()
    names = [args.basket] if args.basket else BasketRebalancer.get_enabled_baskets()
    for name in names:
        key = rebalance_live_strategy_id(name)
        session = get_session()
        try:
            snap = (
                session.query(PortfolioSnapshot)
                .filter(PortfolioSnapshot.mode == "paper", PortfolioSnapshot.account_key == key)
                .order_by(PortfolioSnapshot.date.desc())
                .first()
            )
        finally:
            session.close()
        print(f"\n[충격 시나리오 — {name}]")
        if snap is None:
            print("  스냅샷이 없어 계산하지 않았습니다")
            continue
        print(f"  기준: {snap.date:%Y-%m-%d} 평가액 {snap.total_value:,.0f}원 · 현금 {snap.cash:,.0f}원")
        for line in app._build_stress_lines(name, key, float(snap.cash or 0.0), now) or ["보유 종목 시세를 가져오지 못했습니다"]:
            print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
