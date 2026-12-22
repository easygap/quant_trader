"""정책 기준(같은 주식 비중의 지수 포트폴리오) 대비 성과와 성과 요인 분해.

연기금·운용사는 성과를 '주식 100% 지수'와 비교하지 않는다. 정해 둔 자산 비중을 지수로
그대로 들고 있었다면 얼마였을지(정책 기준, policy benchmark)를 먼저 만들고, 실제 성과와의
차이를 비중 결정·종목 선택·실행으로 나눈다(Brinson 방식). 국민연금의 기준포트폴리오,
CPP의 참조 포트폴리오, CalPERS의 참조 포트폴리오가 같은 생각이다.

이 프로젝트의 대형주 계좌는 주식 60%·현금 40%다. KS11과 바로 비교하면 하락장에서는
현금 덕분에 이기고 상승장에서는 현금 때문에 지는데, 그게 종목을 잘 골라서인지 비중
때문인지 구분되지 않았다. 여기서는 네 숫자를 같은 기간으로 맞춰 나눈다.

    시장(주식 100%)   R_m   : 비교 지수 ETF(기본 KODEX 200)
    정책 기준         R_p   : 정해 둔 주식 비중 × R_m + 방어 자산 비중 × R_d (+ 현금 0%)
    설계 포트폴리오   R_d'  : 정해 둔 종목·비중을 그대로 들고 있었을 때
    실제 계좌         R_a

    비중 효과 = R_p - R_m    현금·방어 자산을 정해 둔 만큼 들고 있어서 생긴 차이
    종목 효과 = R_d' - R_p   같은 주식 비중에서 지수 대신 고른 종목을 들고 있어서 생긴 차이
    실행 효과 = R_a - R_d'   주문 지연·1주 단위·비용·거부·위험 관리 규칙으로 생긴 차이
    (세 효과의 합 = R_a - R_m)

모두 단순 구간 수익률(%)의 차이다. 일별로 쪼갠 Brinson 합산과는 조금 다를 수 있다.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

DEFAULT_EQUITY_BENCHMARK = "069500"


def policy_weights(basket_cfg: dict[str, Any], stock_fraction: float) -> dict[str, float]:
    """정책 기준의 종목별 비중. 나머지(1 - 합계)는 이자 없는 현금이다.

    basket.benchmark.equity_symbol(기본 069500)이 주식 몫을 대표한다. 오버레이의
    defensive_symbol(CD금리 ETF 등)이 보유 목록에 있으면 그 몫은 방어 자산 그대로 둔다.
    """
    holdings = {str(s): float(w) for s, w in ((basket_cfg or {}).get("holdings") or {}).items() if float(w) > 0}
    total = sum(holdings.values())
    if total <= 0 or stock_fraction <= 0:
        return {}
    equity_symbol = str(((basket_cfg or {}).get("benchmark") or {}).get("equity_symbol") or DEFAULT_EQUITY_BENCHMARK)
    defensive = str(((basket_cfg or {}).get("overlays") or {}).get("defensive_symbol") or "")
    weights: dict[str, float] = {}
    defensive_weight = stock_fraction * holdings.get(defensive, 0.0) / total if defensive else 0.0
    equity_weight = stock_fraction - defensive_weight
    if equity_weight > 0:
        weights[equity_symbol] = equity_weight
    if defensive_weight > 0:
        weights[defensive] = weights.get(defensive, 0.0) + defensive_weight
    return weights


def policy_return_pct(weights: dict[str, float], symbol_returns_pct: dict[str, float | None]) -> float | None:
    """구간 수익률(%)로 정책 기준 수익률(%)을 만든다. 필요한 종목이 하나라도 없으면 None."""
    if not weights:
        return None
    value = 0.0
    for symbol, weight in weights.items():
        r = symbol_returns_pct.get(symbol)
        if r is None or not math.isfinite(float(r)):
            return None
        value += weight * float(r)
    return value


def attribution(
    actual_pct: float | None,
    design_pct: float | None,
    policy_pct: float | None,
    market_pct: float | None,
) -> dict[str, float | None]:
    """실제·설계·정책 기준·시장 구간 수익률(%)을 세 효과(%p)로 나눈다."""
    def sub(a, b):
        return None if a is None or b is None else float(a) - float(b)

    return {
        "allocation_effect_pct": sub(policy_pct, market_pct),
        "selection_effect_pct": sub(design_pct, policy_pct),
        "execution_effect_pct": sub(actual_pct, design_pct),
        "active_return_pct": sub(actual_pct, policy_pct),
        "total_vs_market_pct": sub(actual_pct, market_pct),
    }


def policy_daily_returns(
    dates: Sequence[Any],
    weights: dict[str, float],
    closes: dict[str, dict[Any, float]],
) -> list[tuple[Any, float]]:
    """dates(계좌 종가 평가일) 구간마다 정책 기준 수익률(%)을 계산한다.

    매 구간 시작에 정해 둔 비중으로 맞춘다고 본다(정책 기준의 일반적인 정의). 어느 종목이든
    구간 양 끝 종가가 없으면 그 구간은 건너뛴다. 결측을 0%로 채우지 않는다.
    """
    out: list[tuple[Any, float]] = []
    for prev, cur in zip(dates, dates[1:]):
        total = 0.0
        ok = True
        for symbol, weight in weights.items():
            series = closes.get(symbol) or {}
            a, b = series.get(prev), series.get(cur)
            if not a or not b or a <= 0 or b <= 0:
                ok = False
                break
            total += weight * (b / a - 1.0) * 100.0
        if ok:
            out.append((cur, total))
    return out


def active_risk(pairs: Iterable[tuple[float, float]], periods_per_year: int = 252) -> dict[str, Any]:
    """(계좌 %, 정책 기준 %) 일간 쌍으로 초과 수익·추적오차·정보비율을 계산한다.

    정보비율(IR)이 0.5여도 t값 2에 닿으려면 약 16년이 걸린다(Grinold·Kahn). 몇 달 기록의
    초과 수익은 실력과 운을 가를 수 없다는 점을 숫자로 같이 보여 준다(years_for_t2).
    """
    diffs = [float(a) - float(b) for a, b in pairs
             if a is not None and b is not None and math.isfinite(float(a)) and math.isfinite(float(b))]
    n = len(diffs)
    result: dict[str, Any] = {"observations": n, "active_return_annual_pct": None, "tracking_error_pct": None,
                              "information_ratio": None, "t_stat": None, "years_for_t2": None}
    if n < 20:
        return result
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    te = math.sqrt(var) * math.sqrt(periods_per_year)
    ann = mean * periods_per_year
    result["active_return_annual_pct"] = round(ann, 2)
    result["tracking_error_pct"] = round(te, 2)
    if te > 0:
        ir = ann / te
        years = n / periods_per_year
        result["information_ratio"] = round(ir, 2)
        result["t_stat"] = round(ir * math.sqrt(years), 2)
        result["years_for_t2"] = round(4 / (ir * ir), 1) if ir > 0 else None
    return result


def _signed(value: float, digits: int) -> str:
    """부호 붙은 숫자. 반올림하면 0인 값은 '+0.00'으로 — '-0.00'은 손실처럼 읽힌다."""
    rounded = round(float(value), digits)
    if rounded == 0:
        rounded = 0.0
    return f"{rounded:+.{digits}f}"


def _weight_text(fraction: float) -> str:
    """비중을 소수 첫째 자리까지, 끝의 0은 지운다(0.475 → '47.5%', 0.6 → '60%')."""
    text = f"{round(float(fraction) * 100, 1):.1f}".rstrip("0").rstrip(".")
    return f"{text}%"


_ETF_NAMES = {"069500": "KODEX 200", "357870": "TIGER CD금리"}


def policy_label(weights: dict[str, float]) -> str:
    """벤치마크 구성. 예: 'KODEX 200 47.5% + TIGER CD금리 47.5% + 현금 5%'.

    정수 퍼센트로 반올림하면 47.5%가 48%로 보여 합이 101%가 됐다. 현금은 1에서 뺀 값이라
    부동소수 오차로 -0.0이 나오지 않게 0에서 자른다.
    """
    parts = [f"{_ETF_NAMES.get(sym, sym)} {_weight_text(w)}" for sym, w in (weights or {}).items()]
    cash = max(0.0, 1 - sum((weights or {}).values()))
    parts.append(f"현금 {_weight_text(cash)}")
    return " + ".join(parts)


def format_attribution(
    metrics: dict[str, Any],
    *,
    policy_label: str,
    market_label: str = "KODEX 200",
) -> list[str]:
    """평가와 주간 보고에 넣을 벤치마크 비교 문장."""
    lines: list[str] = []
    policy = metrics.get("policy_return_pct")
    market = metrics.get("market_return_pct")
    actual = metrics.get("attribution_nav_pct", metrics.get("nav_return_pct"))
    if policy is None or actual is None:
        return lines
    head = f"계좌 {_signed(actual, 2)}% · 벤치마크({policy_label}) {_signed(policy, 2)}%"
    if market is not None:
        head += f" · {_ETF_NAMES.get(market_label, market_label)} {_signed(market, 2)}%"
    lines.append(head)
    parts = []
    for key, label in (("allocation_effect_pct", "비중"), ("selection_effect_pct", "종목"),
                       ("execution_effect_pct", "체결")):
        value = metrics.get(key)
        if value is not None:
            parts.append(f"{label} {_signed(value, 2)}%p")
    if parts:
        lines.append("차이가 난 곳: " + " · ".join(parts))
    risk = metrics.get("active_risk") or {}
    if risk.get("tracking_error_pct") is not None:
        text = (f"벤치마크 대비 연환산 {_signed(risk['active_return_annual_pct'], 1)}%p, 추적오차 {risk['tracking_error_pct']:.1f}%, "
                f"정보비율 {_signed(risk['information_ratio'], 2)} ({risk['observations']}일 기준)")
        if risk.get("years_for_t2"):
            text += f". 운이 아니라고 보려면 이런 성적이 {risk['years_for_t2']:.0f}년쯤 이어져야 합니다"
        lines.append(text)
    return lines
