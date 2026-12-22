#!/usr/bin/env python3
"""지금 시장이 어떤지, 여기서 급락하면 계좌가 얼마나 잃는지 바로 봅니다. 주문은 내지 않습니다.

금요일 주간 보고에도 같은 내용이 들어갑니다. 급락한 날처럼 주중에 확인하고 싶을 때 쓰세요.

    python tools/market_regime.py               # 시장 요약과 운영 중인 계좌 전체
    python tools/market_regime.py --basket kr_pocket
    python tools/market_regime.py --no-stress   # 시장 요약만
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
    parser.add_argument("--basket", help="이 계좌만 급락 시나리오를 계산합니다")
    parser.add_argument("--no-stress", action="store_true", help="급락 시나리오는 빼고 봅니다")
    args = parser.parse_args(argv)

    import main as app
    from core.basket_rebalancer import BasketRebalancer, rebalance_live_strategy_id
    from database.models import PortfolioSnapshot, get_session, init_database

    now = datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)
    print("[시장 요약]")
    for line in app._build_market_board_lines(now) or ["KODEX 200 종가를 받지 못했습니다"]:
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
        print(f"\n[{name}: 급락하면 얼마나 잃나]")
        if snap is None:
            print("  자산 기록이 없어 계산하지 못했습니다")
            continue
        print(f"  {snap.date:%Y-%m-%d} 기준 평가액 {snap.total_value:,.0f}원, 현금 {snap.cash:,.0f}원")
        for line in app._build_stress_lines(name, key, float(snap.cash or 0.0), now) or ["보유 종목 시세를 받지 못했습니다"]:
            print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
