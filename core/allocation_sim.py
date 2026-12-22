"""자산배분 모의 계산 — 추세 점수와, 목표 비중대로 굴렸을 때의 순자산 흐름.

과거 검증(tools/trend_allocation_backtest.py)과 화면의 투자 방식 비교(core/market_board.py)가
같이 쓴다. 비용과 국내 상장 해외·채권·금 ETF의 매매차익 과세를 뺀 값이다. 1주 단위 제약과
분배금 과세는 반영하지 않으므로 소액 계좌의 실제 결과와는 차이가 난다.

주문이나 실제 계좌의 비중에는 쓰지 않는다.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

COST = 0.0010                 # 편도 비용(수수료 0.015% + 호가 차이·미끄러짐 여유)
INCOME_TAX = 0.154            # 국내주식형이 아닌 ETF의 매매차익 과세(손실 상계 없음)
BAND = 0.05                   # 목표에서 5%p 벗어나면 조정
IDLE_CASH = 0.02              # 주문 여유로 남기는 현금(이자 0)
TREND_LOOKBACKS = (63, 126, 252)      # 추세를 보는 기간(거래일) — 약 3·6·12개월


@dataclass
class Result:
    name: str
    nav: np.ndarray                                    # 날짜별 순자산(시작 1)
    weights: np.ndarray                                # 날짜별 장 마감 뒤 비중(자산 + CD)
    turnover: float                                    # 연간 편도 회전율
    tax: float                                         # 낸 세금 합(시작 자산 1 대비, 그날 순자산으로 나눈 값의 합)
    trades: int
    extra: dict = field(default_factory=dict)


def simulate(name, prices, start, target_of, *, taxable, band=BAND, cost=COST, idle=IDLE_CASH):
    """목표 비중 함수대로 굴린다. target_of(t, nav_path)는 t-1일까지의 정보로 t일 목표를 준다.

    prices: (날짜, 자산 + CD). 목표는 투자분 안의 비중이며 투자분은 순자산의 (1 - idle)이다.
    어느 자산이든 목표에서 band 이상 벗어난 날에만 전체를 목표로 맞춘다.
    """
    days, count = prices.shape
    units = [0.0] * count
    basis = [0.0] * count                              # 보유분의 평균 매입가
    cash = 1.0
    nav_path = np.empty(days - start)
    weight_path = np.empty((days - start, count))
    turnover = tax_paid = 0.0
    trades = 0
    rows = prices.tolist()
    for t in range(start, days):
        price = rows[t]
        value = [units[i] * price[i] for i in range(count)]
        nav = cash + sum(value)
        target = target_of(t, nav_path[: t - start])
        goal = [w * (1.0 - idle) for w in target]
        if max(abs(value[i] / nav - goal[i]) for i in range(count)) >= band or t == start:
            traded = 0.0
            for i in range(count):                     # 매도 먼저
                excess = value[i] - goal[i] * nav
                if excess > 1e-12:
                    share = excess / price[i]
                    gain = max(0.0, (price[i] - basis[i]) * share) if taxable[i] else 0.0
                    levy = gain * INCOME_TAX
                    cash += excess * (1.0 - cost) - levy
                    tax_paid += levy / nav
                    units[i] -= share
                    traded += excess
            need = [max(0.0, goal[i] * nav - value[i]) for i in range(count)]
            wanted = sum(need) * (1.0 + cost)
            room = max(0.0, cash - idle * nav * 0.5)   # 비용·세금은 현금 여유에서 낸다
            scale = min(1.0, room / wanted) if wanted > 0 else 0.0
            for i in range(count):
                spend = need[i] * scale
                if spend > 1e-12:
                    bought = spend / price[i]
                    basis[i] = (basis[i] * units[i] + spend * (1.0 + cost)) / (units[i] + bought)
                    units[i] += bought
                    cash -= spend * (1.0 + cost)
                    traded += spend
            turnover += traded / nav
            trades += 1
            value = [units[i] * price[i] for i in range(count)]
            nav = cash + sum(value)
        nav_path[t - start] = nav
        weight_path[t - start] = [v / nav for v in value]
    years = (days - start) / 252
    return Result(name, nav_path, weight_path, turnover / 2 / years, tax_paid, trades)


def trend_scores(
    closes: np.ndarray, cash_closes: np.ndarray, lookbacks: Sequence[int],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """마지막 행까지의 종가로 자산별 추세 점수(0~1)를 매긴다.

    closes: (날짜, 위험자산) 오래된 순. cash_closes: (날짜,) CD 금리 ETF.
    반환: (점수, 기간별 수익률 (기간, 자산), 기간별 CD 수익률 (기간,)).
    """
    need = max(lookbacks) + 1
    closes = np.asarray(closes, dtype=float)
    cash_closes = np.asarray(cash_closes, dtype=float)
    if closes.ndim != 2 or cash_closes.shape != (closes.shape[0],):
        raise ValueError("종가 배열의 모양이 맞지 않습니다")
    if closes.shape[0] < need:
        raise ValueError(f"종가가 {closes.shape[0]}개뿐입니다(필요 {need}개)")
    window, cash = closes[-need:], cash_closes[-need:]
    if not (np.isfinite(window).all() and np.isfinite(cash).all() and (window > 0).all() and (cash > 0).all()):
        raise ValueError("종가에 빈 값이나 0 이하 값이 있습니다")
    look = np.asarray(lookbacks)
    returns = window[-1] / window[-1 - look] - 1.0
    cash_returns = cash[-1] / cash[-1 - look] - 1.0
    return (returns > cash_returns[:, None]).mean(axis=0), returns, cash_returns
