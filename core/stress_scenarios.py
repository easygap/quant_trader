"""지금 보유 구성에 충격 시나리오를 적용해 손실과 그 뒤 상태를 미리 본다.

노르웨이 국부펀드는 'AI 거품 붕괴' 같은 시나리오별 손실을 매년 공개하고, 국내외 운용사도
보유 구성이 정해 둔 위기 장면에서 얼마나 잃는지 주기적으로 계산한다. 목적은 예측이 아니라
'그 일이 생기면 계좌가 어떤 상태가 되고 규칙이 무엇을 하는가'를 미리 아는 것이다.

이 모듈은 주문을 만들지 않는다. 입력은 보유 수량·가격·현금이고, 출력은 시나리오별 손실,
충격 뒤 주식 비중, 정해 둔 비중으로 되돌리려면 살 금액과 그 현금이 있는지다.
"""
from __future__ import annotations

from typing import Any, Iterable

# 2007-10-31 KOSPI 2,064.85 → 2008-10-24 938.75 (종가 기준 -54.5%).
GFC_DRAWDOWN = -0.545
SEMICONDUCTOR_SYMBOLS = frozenset({"005930", "000660", "091160", "091230", "396500", "139260"})
# KOSPI 200에서 삼성전자·SK하이닉스 비중(2026년 하반기 50~60%). 보수적으로 절반으로 둔다.
DEFAULT_SEMIS_SHARE_OF_INDEX = 0.5

DEFAULT_SCENARIOS: tuple[dict[str, Any], ...] = (
    {"key": "day_minus_10", "name": "하루 -10% (2026년 6월 23일 -9.99%)", "kind": "uniform", "equity": -0.10},
    {"key": "crash_2026", "name": "2026년 급락 재현 (6월 22일 고점 → 11월 25일 저점)", "kind": "replay",
     "start": "2026-06-22", "end": "2026-11-25"},
    {"key": "gfc", "name": "2008년 금융위기급 (지수 -54.5%)", "kind": "uniform", "equity": GFC_DRAWDOWN},
    {"key": "semis", "name": "반도체 -50%, 나머지 주식 -20%", "kind": "semis", "semis": -0.50, "other": -0.20},
    {"key": "one_name", "name": "비중 1위 종목 하나만 -30%", "kind": "single", "shock": -0.30},
)


def _shock(symbol: str, scenario: dict[str, Any], *, defensive: set[str], index_etfs: set[str],
           replay: dict[str, float] | None, largest: str | None, semis_share: float) -> float | None:
    if symbol in defensive:
        return 0.0
    kind = scenario["kind"]
    if kind == "uniform":
        return float(scenario["equity"])
    if kind == "semis":
        if symbol in index_etfs:
            return semis_share * scenario["semis"] + (1 - semis_share) * scenario["other"]
        return float(scenario["semis"] if symbol in SEMICONDUCTOR_SYMBOLS else scenario["other"])
    if kind == "single":
        return float(scenario["shock"]) if symbol == largest else 0.0
    if kind == "replay":
        if not replay:
            return None
        value = replay.get(symbol)
        return None if value is None else float(value)
    return None


def run_stress(
    positions: Iterable[dict[str, Any]],
    cash: float,
    *,
    target_stock_fraction: float | None = None,
    scenarios: Iterable[dict[str, Any]] = DEFAULT_SCENARIOS,
    defensive: Iterable[str] = (),
    index_etfs: Iterable[str] = (),
    replay_returns: dict[str, dict[str, float]] | None = None,
    semis_share: float = DEFAULT_SEMIS_SHARE_OF_INDEX,
) -> dict[str, Any]:
    """positions: [{symbol, quantity, price}]. replay_returns: {시나리오 key: {종목: 구간 수익률(소수)}}."""
    rows = [
        {"symbol": str(p["symbol"]), "quantity": float(p["quantity"]), "price": float(p["price"])}
        for p in positions
        if p.get("price") and float(p.get("quantity") or 0) > 0
    ]
    defensive_set = {str(s) for s in defensive}
    index_set = {str(s) for s in index_etfs}
    cash = float(cash or 0.0)
    values = {r["symbol"]: r["quantity"] * r["price"] for r in rows}
    nav = cash + sum(values.values())
    risky = {s: v for s, v in values.items() if s not in defensive_set}
    largest = max(risky, key=risky.get) if risky else None
    cheapest_share = min((r["price"] for r in rows if r["symbol"] not in defensive_set), default=None)
    results = []
    for scenario in scenarios:
        replay = (replay_returns or {}).get(scenario["key"])
        missing = []
        after = {}
        for symbol, value in values.items():
            shock = _shock(symbol, scenario, defensive=defensive_set, index_etfs=index_set,
                           replay=replay, largest=largest, semis_share=semis_share)
            if shock is None:
                missing.append(symbol)
                continue
            after[symbol] = value * (1 + shock)
        if missing:
            results.append({"key": scenario["key"], "name": scenario["name"], "available": False,
                            "missing": sorted(missing)})
            continue
        nav_after = cash + sum(after.values())
        stock_after = sum(v for s, v in after.items() if s not in defensive_set)
        loss = nav_after - nav
        row = {
            "key": scenario["key"], "name": scenario["name"], "available": True,
            "loss": round(loss), "loss_pct": round(loss / nav * 100, 2) if nav > 0 else None,
            "nav_after": round(nav_after),
            "stock_weight_after_pct": round(stock_after / nav_after * 100, 1) if nav_after > 0 else None,
        }
        if target_stock_fraction is not None and nav_after > 0:
            need = target_stock_fraction * nav_after - stock_after
            row["rebuy_to_target"] = round(max(0.0, need))
            # 방어 자산(CD ETF 등)은 팔아서 주식을 살 수 있는 돈으로 본다.
            spendable = cash + sum(v for s, v in after.items() if s in defensive_set)
            row["rebuy_funded"] = bool(need <= 0 or spendable >= need)
            row["whole_share_possible"] = bool(cheapest_share is None or spendable >= cheapest_share)
        results.append(row)
    return {"nav": round(nav), "cash": round(cash), "largest_position": largest, "scenarios": results}


def replay_window_returns(closes: dict[str, dict[Any, float]], start: Any, end: Any) -> dict[str, float]:
    """{종목: {날짜: 종가}}에서 start 이후 첫 종가 → end 이전 마지막 종가 수익률(소수)."""
    out: dict[str, float] = {}
    for symbol, series in closes.items():
        days = sorted(d for d in series if start <= d <= end)
        if len(days) < 2:
            continue
        a, b = series[days[0]], series[days[-1]]
        if a and b and a > 0:
            out[symbol] = b / a - 1
    return out


def format_stress(report: dict[str, Any], *, limit: int = 5) -> list[str]:
    lines = []
    for row in report.get("scenarios", [])[:limit]:
        if not row.get("available"):
            lines.append(f"{row['name']}: 시세가 부족해 계산 못 함({', '.join(row.get('missing') or [])})")
            continue
        text = f"{row['name']}: {row['loss']:+,}원 ({row['loss_pct']:+.1f}%), 주식 비중 {row['stock_weight_after_pct']:.0f}%"
        if "rebuy_to_target" in row:
            if row["rebuy_to_target"] > 0:
                text += f", 목표 비중까지 {row['rebuy_to_target']:,}원 더 사야 함"
                text += "(현금 충분)" if row["rebuy_funded"] else "(현금 부족)"
        lines.append(text)
    return lines
