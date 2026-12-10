"""시장 국면판 — 추세·위기 단계·주도 업종을 한 장에 모은다. 주문을 만들지 않는다.

전문 운용자는 매매 규칙과 별도로 '지금 시장이 어떤 상태인가'를 매일 본다. 다만 이 판의
숫자로 바로 사고팔지는 않는다. 이 프로젝트의 검증 결과와 조사 결론도 같다.

- 추세: 한 가지 이동평균에만 기대면 계산 시점의 운에 크게 흔들린다(Goulding·Harvey·
  Mazzoleni 2023, Newfound). 기간이 다른 신호 6개(50·100·200일 평균, 3·6·12개월 수익률)를
  함께 보고 몇 개가 위를 가리키는지로 강도를 적는다. 적립 계좌가 실제로 쓰는 200일 규칙도
  나란히 적는다.
- 위기 단계: 국민연금이 2026년 4월 도입한 위기인식지수처럼 단계가 오르면 '검토'를 시작할
  뿐 자동 매도하지 않는다. 고점 대비 낙폭과 최근 변동성(1년 중앙값 대비 배수)으로 0~3단계.
- 주도 업종: 시장 관찰 레이더(core.market_research)의 업종 ETF 순위. 한국에서는 업종
  모멘텀이 통계적으로 유의하지 않았고(Kang·Ryu·Webb 2025, 1983~2023), 급등 업종은 붕괴
  확률이 높아진다(Greenwood·Shleifer·You 2019). 그래서 '따라 사라'가 아니라 과열 경고를 같이 붙인다.
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Sequence

TREND_WINDOWS = ((50, "50일 평균"), (100, "100일 평균"), (200, "200일 평균"))
MOMENTUM_WINDOWS = ((63, "3개월"), (126, "6개월"), (252, "12개월"))

LEVEL_GUIDE = {
    0: ("평상", "정해 둔 규칙대로 운용"),
    1: ("주의", "규칙·비중 변경을 미룬다. 적립과 리밸런싱은 그대로"),
    2: ("경계", "충격 시나리오와 현금 여력을 확인한다. 규칙 변경 금지"),
    3: ("위기", "투자 원칙 문서의 위기 대응 목록을 검토한다. 자동 매도는 없다"),
}


def trend_votes(closes: Sequence[float]) -> dict[str, Any]:
    """기간이 다른 6개 추세 신호. 자료가 모자란 신호는 판단에서 뺀다(0으로 치지 않는다)."""
    votes = []
    last = float(closes[-1]) if closes else None
    for n, label in TREND_WINDOWS:
        if len(closes) >= n:
            avg = sum(closes[-n:]) / n
            votes.append({"signal": label, "up": bool(last > avg), "value_pct": round((last / avg - 1) * 100, 1)})
    for n, label in MOMENTUM_WINDOWS:
        if len(closes) > n:
            ret = last / float(closes[-n - 1]) - 1
            votes.append({"signal": f"{label} 수익률", "up": bool(ret > 0), "value_pct": round(ret * 100, 1)})
    up = sum(v["up"] for v in votes)
    total = len(votes)
    if total < 4:
        label = "판단 보류(자료 부족)"
    elif up / total >= 5 / 6:
        label = "상승 추세"
    elif up / total <= 1 / 6:
        label = "하락 추세"
    else:
        label = "혼조"
    return {"label": label, "up": up, "total": total, "votes": votes}


def stress_level(closes: Sequence[float]) -> dict[str, Any]:
    """고점 대비 낙폭(1년)과 20일 변동성의 1년 중앙값 대비 배수로 0~3단계."""
    if len(closes) < 60:
        return {"level": None, "reason": "자료 부족"}
    window = closes[-252:]
    peak = max(window)
    drawdown = closes[-1] / peak - 1
    rets = [math.log(b / a) for a, b in zip(closes[:-1], closes[1:]) if a > 0 and b > 0]
    vols = []
    for i in range(20, len(rets) + 1):
        chunk = rets[i - 20:i]
        vols.append(statistics.stdev(chunk) * math.sqrt(252))
    current_vol = vols[-1] if vols else None
    base_vol = statistics.median(vols[-252:]) if vols else None
    ratio = current_vol / base_vol if current_vol and base_vol else None
    level = 0
    if drawdown <= -0.10 or (ratio and ratio >= 1.5):
        level = 1
    if drawdown <= -0.20 or (ratio and ratio >= 2.0):
        level = 2
    if drawdown <= -0.40 or (drawdown <= -0.30 and ratio and ratio >= 2.0):
        level = 3
    return {
        "level": level, "name": LEVEL_GUIDE[level][0], "guide": LEVEL_GUIDE[level][1],
        "drawdown_pct": round(drawdown * 100, 1),
        "volatility_20d_pct": round(current_vol * 100, 1) if current_vol else None,
        "volatility_ratio": round(ratio, 2) if ratio else None,
    }


def leadership(market_research: dict[str, Any] | None, *, hot_120d_pct: float = 60.0,
               hot_volatility_pct: float = 50.0) -> dict[str, Any]:
    """시장 관찰 레이더의 업종 ETF 순위에서 주도 업종·부진 업종·과열 경고를 뽑는다."""
    if not market_research:
        return {"available": False, "reason": "시장 관찰 자료 없음"}
    rows = [r for r in market_research.get("observations", []) if r.get("cohort") == "sector_etfs"]
    ranked = sorted((r for r in rows if r.get("rank") is not None), key=lambda r: r["rank"])
    horizon = str(market_research.get("ranking_horizon", 60))

    def brief(r):
        h = (r.get("horizons") or {}).get(horizon) or {}
        return {"symbol": r["symbol"], "name": r.get("name"), "excess_pct": h.get("excess_pct"),
                "return_pct": h.get("return_pct")}

    # 급등(크게 오른 업종)과 변동성 급등(오르든 내리든 크게 흔들리는 업종)을 나눈다.
    # 2026-12 폭락 중 반도체 ETF는 변동성 82%였지만 떨어지는 중이었다 — 그걸 '과열'로
    # 부르면 거꾸로 읽힌다.
    hot, volatile = [], []
    for r in rows:
        h120 = (r.get("horizons") or {}).get("120") or {}
        if h120.get("return_pct") is not None and h120["return_pct"] >= hot_120d_pct:
            hot.append({"symbol": r["symbol"], "name": r.get("name"), "return_120d_pct": round(h120["return_pct"], 1)})
        if r.get("volatility_20d_pct") is not None and r["volatility_20d_pct"] >= hot_volatility_pct:
            volatile.append({"symbol": r["symbol"], "name": r.get("name"), "volatility_20d_pct": round(r["volatility_20d_pct"], 1)})
    breadth = next((b for b in market_research.get("breadth", []) if b.get("cohort") == "sector_etfs"), {})
    return {
        "available": bool(ranked), "as_of": market_research.get("as_of"), "status": market_research.get("status"),
        "horizon_days": int(horizon),
        "leaders": [brief(r) for r in ranked[:3]], "laggards": [brief(r) for r in ranked[-3:][::-1]],
        "above_sma60_pct": breadth.get("above_sma60_pct"), "overheated": hot, "volatile": volatile,
    }


def build_regime_board(closes: Sequence[float], *, as_of: str | None = None,
                       market_research: dict[str, Any] | None = None,
                       index_name: str = "KODEX 200") -> dict[str, Any]:
    closes = [float(c) for c in closes if c and c > 0]
    trend = trend_votes(closes)
    single = next((v for v in trend["votes"] if v["signal"] == "200일 평균"), None)
    return {
        "as_of": as_of, "index": index_name, "research_only": True,
        "trend": trend,
        "single_200d_rule": None if single is None else {"above": single["up"], "gap_pct": single["value_pct"]},
        "stress": stress_level(closes),
        "leadership": leadership(market_research),
    }


def format_regime_board(board: dict[str, Any]) -> list[str]:
    lines = []
    trend = board.get("trend") or {}
    head = f"{board.get('index')} {board.get('as_of') or ''}: {trend.get('label')} (신호 {trend.get('up')}/{trend.get('total')} 상승)"
    single = board.get("single_200d_rule")
    if single:
        head += f" · 200일 평균 {'위' if single['above'] else '아래'} {single['gap_pct']:+.1f}%"
    lines.append(head)
    stress = board.get("stress") or {}
    if stress.get("level") is not None:
        text = f"위기 단계 {stress['level']}({stress['name']}): {stress['guide']} (1년 고점 대비 {stress['drawdown_pct']:+.1f}%"
        if stress.get("volatility_ratio"):
            text += f", 변동성 {stress['volatility_20d_pct']:.0f}% = 평소의 {stress['volatility_ratio']:.1f}배"
        lines.append(text + ")")
    lead = board.get("leadership") or {}
    if lead.get("available"):
        names = ", ".join(f"{r['name']} {r['excess_pct']:+.1f}%p" for r in lead["leaders"] if r.get("excess_pct") is not None)
        text = f"주도 업종({lead['as_of']} 기준 {lead['horizon_days']}일, 지수 대비): {names}"
        if lead.get("above_sma60_pct") is not None:
            text += f" · 60일 평균 위 업종 {lead['above_sma60_pct']:.0f}%"
        if lead.get("status") not in (None, "ready"):
            text += f" (자료 상태 {lead['status']})"
        lines.append(text)
        if lead.get("overheated"):
            lines.append("급등 업종: " + ", ".join(f"{r['name']} 120일 {r['return_120d_pct']:+.0f}%" for r in lead["overheated"])
                         + " — 급등 뒤 붕괴 위험이 커지는 구간. 따라 사지 않는다")
        volatile = sorted(lead.get("volatile") or [], key=lambda r: -r["volatility_20d_pct"])
        if volatile:
            text = "변동성 큰 업종: " + ", ".join(f"{r['name']} {r['volatility_20d_pct']:.0f}%" for r in volatile[:3])
            if len(volatile) > 3:
                text += f" 외 {len(volatile) - 3}개"
            lines.append(text)
    lines.append("※ 참고용 — 이 판의 숫자로 주문을 내지 않는다")
    return lines
