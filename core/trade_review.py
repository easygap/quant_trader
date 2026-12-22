"""매매 복기 — 지금까지 사고판 것이 그 뒤에 어떻게 됐는지 이유별로 모아 본다.

운용사는 매매마다 이유를 적어 두고, 시간이 지난 뒤 그 이유로 한 매매가 도움이 됐는지 본다.
산 종목은 시장보다 더 올랐으면 잘한 것이고, 판 종목은 시장보다 덜 올랐으면 잘한 것이다.
판 종목은 '그날 팔지 않고 남긴 종목들'과도 비교한다. 기관 포트폴리오 783개의 매매 440만 건을
본 연구(Akepanidtaworn 외, Journal of Finance 2023)에서 매수는 잘했지만 매도는 아무거나 판
것보다 1년 뒤 0.7%p 나빴다(2019년 초고의 숫자). 이 차이는 석 달까지는 거의 보이지 않았다.

읽을 때 주의할 점:
- 체결가가 아니라 그날 종가에서 잰다. 하루 안의 움직임은 체결비용 기록에서 따로 본다.
- 석 달 결과가 이유별로 MIN_SAMPLE건 쌓이기 전에는 판단하지 않는다. 종목별 수익률이 석 달에
  16% 안팎으로 흔들려서, 평균 5%p 차이를 우연과 가리는 데만 40건쯤 필요하다.
- 결과는 규칙을 바꾸는 근거가 아니라 다음 검증에서 확인할 질문이다. 매매 규칙은
  docs/INVESTMENT_POLICY.md의 절차로만 바꾼다.

DB·네트워크를 쓰지 않는 순수 함수다. 자료는 호출부(core.market_board)가 읽어 넘긴다.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Any, Iterable, Mapping

HORIZONS = {"month": 20, "quarter": 60, "year": 250}         # 거래일
JUDGE_AT = "quarter"
MIN_SAMPLE = 40

# (표시 이름, 이유 문구에 들어 있는 말). 위에서부터 먼저 맞는 것을 쓴다.
_REASONS = (
    ("손절", ("STOP_LOSS", "손절")),
    ("트레일링 스탑", ("TRAILING_STOP", "트레일링")),
    ("익절", ("TAKE_PROFIT", "익절")),
    ("주식 비중 확대", ("배치율 보충",)),
    ("주식 비중 축소", ("배치율 초과",)),
    ("리밸런싱 매수", ("비중 부족", "1주 단위")),
    ("리밸런싱 매도", ("비중 초과",)),
)


def reason_group(reason: str | None, action: str) -> str:
    text = str(reason or "")
    head = text.split("| PnL")[0]                 # 손익 문구의 말이 이유로 잡히지 않게
    for name, words in _REASONS:
        if any(word in head for word in words):
            return name
    return "기타 매수" if str(action).upper() == "BUY" else "기타 매도"


def _day(value: Any) -> str:
    return date.fromisoformat(str(value)[:10]).isoformat()


def _held_after(trades: list[dict]) -> dict[tuple[Any, str], set[str]]:
    """(계좌, 날짜) → 그날 매매가 끝난 뒤 들고 있던 종목."""
    held: dict[Any, dict[str, int]] = defaultdict(dict)
    result = {}
    for t in trades:
        book = held[t["account"]]
        book[t["symbol"]] = book.get(t["symbol"], 0) + (t["quantity"] if t["action"] == "BUY" else -t["quantity"])
        result[(t["account"], t["day"])] = {s for s, q in book.items() if q > 0}
    return result


def review_trades(
    trades: Iterable[Mapping[str, Any]], closes: Mapping[str, Mapping[str, float]], *,
    benchmark: str = "069500", names: Mapping[str, str] | None = None, ignore: Iterable[str] = (),
) -> dict[str, Any]:
    """매매별 사후 성과와 이유별 요약.

    trades: {id, executed_at, symbol, action, quantity, price, reason, account_key}. 계좌의 첫 매매부터 모두.
    closes: 종목 → {YYYY-MM-DD: 종가}. benchmark의 종가가 있는 날만 거래일로 센다.
    ignore: 복기에서 뺄 종목(CD 금리 ETF처럼 시장과 비교할 뜻이 없는 것).
    """
    base = {d: float(v) for d, v in (closes.get(benchmark) or {}).items() if v and math.isfinite(float(v))}
    days = sorted(base)
    if not days:
        return {"status": "unavailable", "reason": "비교할 KODEX 200 시세가 없습니다", "trades": [], "groups": [], "summary": []}
    where = {d: i for i, d in enumerate(days)}
    price = {s: {d: float(v) for d, v in table.items() if d in base and v} for s, table in closes.items()}
    skip = {str(s) for s in ignore}

    book = []
    for t in trades:
        action = str(t["action"]).upper()
        if action in {"BUY", "SELL"} and float(t["price"]) > 0 and int(t["quantity"]) > 0:
            book.append({"id": t.get("id"), "day": _day(t["executed_at"]), "when": str(t["executed_at"]),
                         "symbol": str(t["symbol"]), "action": action, "quantity": int(t["quantity"]),
                         "price": float(t["price"]), "reason": t.get("reason"), "account": t.get("account_key")})
    book.sort(key=lambda t: (t["when"], t["id"] or 0))
    held = _held_after(book)

    def moved(symbol: str, start: str, end: str) -> float | None:
        table = price.get(symbol) or {}
        return table[end] / table[start] - 1.0 if start in table and end in table else None

    def outcome(t: dict, end: str) -> dict | None:
        own, market = moved(t["symbol"], t["day"], end), moved(benchmark, t["day"], end)
        if own is None or market is None:
            return None
        # 판 종목은 '덜 오른 만큼'이 잘한 몫이라 부호를 뒤집는다.
        result = {"date": end, "return_pct": round(own * 100, 2), "market_pct": round(market * 100, 2),
                  "edge_pct": round((own - market if t["action"] == "BUY" else market - own) * 100, 2)}
        if t["action"] == "SELL":
            kept = [moved(s, t["day"], end) for s in held[(t["account"], t["day"])] - skip - {t["symbol"]}]
            kept = [r for r in kept if r is not None]
            if kept:
                average = sum(kept) / len(kept)
                result.update(kept_pct=round(average * 100, 2), kept_edge_pct=round((average - own) * 100, 2))
        return result

    rows = []
    for t in book:
        if t["symbol"] in skip:
            continue
        at = where.get(t["day"])
        after = {}
        for label, count in HORIZONS.items():
            after[label] = outcome(t, days[at + count]) if at is not None and at + count < len(days) else None
        latest = outcome(t, days[-1]) if at is not None and at < len(days) - 1 else None
        rows.append({"id": t["id"], "date": t["day"], "symbol": t["symbol"], "name": (names or {}).get(t["symbol"], t["symbol"]),
                     "account_key": t["account"], "action": t["action"], "group": reason_group(t["reason"], t["action"]),
                     "amount": round(t["price"] * t["quantity"]), "after": after, "latest": latest})

    buckets: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        buckets[(row["action"], row["group"])].append(row)
    groups = [_summarize(action, name, members) for (action, name), members in buckets.items()]
    groups.sort(key=lambda g: (g["action"] != "SELL", -g["count"], g["group"]))
    return {"status": "ready" if rows else "empty", "benchmark": benchmark, "as_of": days[-1],
            "judge_at": JUDGE_AT, "minimum_sample": MIN_SAMPLE,
            "trades": sorted(rows, key=lambda r: (r["date"], r["id"] or 0), reverse=True),
            "groups": groups, "summary": [line for line in map(_sentence, groups) if line]}


def _summarize(action: str, name: str, members: list[dict]) -> dict:
    """이유 하나의 기간별 평균. 금액이 큰 매매가 더 크게 들어간다."""
    entry = {"action": action, "group": name, "count": len(members), "amount": sum(m["amount"] for m in members), "horizons": {}}
    for label in [*HORIZONS, "latest"]:
        done = [(m["amount"], m["latest"] if label == "latest" else m["after"][label]) for m in members]
        done = [(amount, r) for amount, r in done if r]

        def average(key):
            known = [(amount, r[key]) for amount, r in done if key in r]
            return round(sum(a * v for a, v in known) / sum(a for a, _ in known), 2) if known else None

        entry["horizons"][label] = {"count": len(done), "edge_pct": average("edge_pct"), "kept_edge_pct": average("kept_edge_pct"),
                                    "helped": sum(r["edge_pct"] > 0 for _, r in done)} if done else None
    judged = entry["horizons"][JUDGE_AT]
    entry["enough"] = bool(judged and judged["count"] >= MIN_SAMPLE)
    return entry


def _sentence(group: Mapping[str, Any]) -> str | None:
    """이유 하나를 한 문장으로. 가장 오래 지켜본 결과를 쓴다."""
    for label, words in (("quarter", "석 달 뒤"), ("month", "한 달 뒤"), ("latest", "지금까지")):
        result = group["horizons"].get(label)
        if not result:
            continue
        edge = result["edge_pct"]
        ahead = edge > 0 if group["action"] == "BUY" else edge < 0            # 종목이 시장보다 더 올랐는가
        flat = abs(edge) < 0.5
        if flat:
            text = f"{group['group']} {result['count']}건은 {words} 시장과 비슷하게 움직였습니다."
        else:
            text = f"{group['group']} {result['count']}건은 {words} 시장보다 평균 {abs(edge):.1f}%p {'더' if ahead else '덜'} 올랐습니다."
        if not group["enough"]:
            return f"{text} 건수가 적어 참고만 합니다."
        if flat:
            return f"{text} {'KODEX 200을 샀어도' if group['action'] == 'BUY' else '안 팔았어도'} 비슷했습니다."
        good = "잘한 매매였습니다" if edge > 0 else "KODEX 200을 샀다면 더 나았습니다" if group["action"] == "BUY" else "안 팔았으면 더 나았습니다"
        return f"{text} {good}."
    return None
