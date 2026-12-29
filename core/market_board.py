"""오늘의 시장 — 자산별 흐름, 테마, 돈의 움직임, 투자 방식 비교, 매매 복기를 하루 두 번 모은다.

운용사가 아침마다 보는 자료와 같은 구성이다. 무엇이 오르고 내리는지, 돈이 어디로 가는지,
어떤 투자 방식이 지금 통하는지, 우리가 한 매매가 결과적으로 어땠는지를 한곳에 둔다.

여기서 나온 숫자는 주문이나 목표 비중을 바꾸지 않는다. 테마 ETF는 관심이 가장 뜨거울 때
상장되고 그 뒤 성과가 시장보다 낮았다는 연구가 있어, 따라 사는 방식이 실제로 통하는지는
'투자 방식 비교'에서 규칙을 고정해 두고 지켜본다.

가격은 끝난 거래일의 종가만 쓴다(오늘 종가는 16시부터). 자료가 없으면 비워 두고 그 사실을 남긴다.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from core.allocation_sim import TREND_LOOKBACKS, simulate, trend_scores
from core.holding_watch import still_held, watch_account
from core.http_session import session
from core.krx_session import krx_session_hours, previous_krx_session
from core.market_regime_board import stress_level, trend_votes
from core.market_research import _calendar, _sessions, expected_session
from core.trade_review import review_trades

ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
SCHEMA_VERSION = 1
PERIODS = {"week": 5, "month": 21, "quarter": 63, "half": 126, "year": 252}
TREND_PERIODS = ("quarter", "half", "year")           # 추세추종 규칙이 보는 기간과 같다
LINES = (20, 60, 120, 200)
FLOW_SESSIONS = 20
FLOW_URL = "https://finance.daum.net/api/market_index/days"           # 한 번에 30일치
FLOW_PAGE = "https://finance.daum.net/domestic/kospi"
FUNDS_URL = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
FUNDS = {"deposit": "STATSCU0100000060BO", "credit": "STATSCU0100000070BO"}      # 투자자예탁금, 신용융자
ETF_LIST_URL = "https://finance.naver.com/api/sise/etfItemList.nhn"
MONEY_SESSIONS = {"week": 5, "month": 20}
BACKGROUND_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"      # 미국 연준 통계. 키가 필요 없다
HEADERS = {"User-Agent": "market-data-reader/1.0", "Accept": "application/json, text/csv"}
STALE_LIMIT = 3                                     # 이보다 오래 멈춘 종목은 비교에서 뺀다(거래일)


def board_directory() -> Path:
    return Path(os.environ.get("QUANT_MARKET_BOARD_DIR") or ROOT / "output" / "market_board")


def finished_session(now: datetime, holidays: set[str]) -> str:
    """종가를 쓸 수 있는 마지막 거래일. 거래일 16시가 지나면 그날도 들어간다."""
    today = now.astimezone(KST).replace(tzinfo=None)
    if today.weekday() < 5 and today.date().isoformat() not in holidays and today >= krx_session_hours(today).confirmed_at:
        return today.date().isoformat()
    return previous_krx_session(today.date(), holidays).isoformat()


# ------------------------------------------------------------------
# 설정
# ------------------------------------------------------------------

def load_board_config(path: str | Path | None = None) -> dict:
    from config.config_loader import load_yaml

    config = load_yaml(str(path or ROOT / "config" / "market_board.yaml"))
    validate_config(config)
    return config


def validate_config(config: Any) -> None:
    if not isinstance(config, dict) or config.get("version") != 1:
        raise ValueError("config/market_board.yaml의 version은 1이어야 합니다")
    assets, themes, styles = (config.get(k) for k in ("assets", "themes", "styles"))
    if not all(isinstance(v, list) and v for v in (assets, themes, styles)):
        raise ValueError("config/market_board.yaml에는 assets, themes, styles 목록이 있어야 합니다")
    rows = [*assets, *themes]
    symbols = [str(r.get("symbol") or "") for r in rows]
    if any(not s.isalnum() or not r.get("name") or not r.get("etf") for s, r in zip(symbols, rows)):
        raise ValueError("자산과 테마에는 symbol, name, etf가 필요합니다")
    if len(set(symbols)) != len(symbols):
        raise ValueError("자산과 테마의 종목이 겹칩니다")
    for role in ("index", "cash"):
        if sum(r.get("role") == role for r in assets) != 1:
            raise ValueError(f"assets에는 role: {role}이 하나 있어야 합니다")
    date.fromisoformat(str(config.get("styles_since")))
    if any(not r.get("series") or not r.get("name") for r in config.get("background") or [{}]):
        raise ValueError("background에는 series와 name이 필요합니다")
    bets = config.get("speculation") or {}
    if not all(isinstance(bets.get(side), list) and bets[side] for side in ("up", "down")) or set(bets["up"]) & set(bets["down"]):
        raise ValueError("speculation에는 겹치지 않는 up, down 목록이 필요합니다")
    days = config.get("history_calendar_days")
    if type(days) is not int or not 500 <= days <= 4000:
        raise ValueError("history_calendar_days는 500~4000이어야 합니다")
    known = set(symbols)
    keys = set()
    for style in styles:
        key, kind = style.get("key"), style.get("kind")
        if not key or key in keys or not style.get("name") or not style.get("about"):
            raise ValueError("투자 방식에는 겹치지 않는 key와 name, about이 필요합니다")
        keys.add(key)
        if kind == "hold":
            weights = style.get("weights") or {}
            if not weights or set(map(str, weights)) - known or abs(sum(map(float, weights.values())) - 1) > 1e-6:
                raise ValueError(f"{key}: 비중은 등록한 종목으로 합이 1이어야 합니다")
        elif kind == "trend":
            if len(style.get("risk") or []) < 2 or set(style["risk"]) - known or style.get("cash") not in known:
                raise ValueError(f"{key}: risk와 cash 종목을 확인하세요")
        elif kind == "momentum":
            if (style.get("pool") != "themes" or style.get("pick") not in {"top", "bottom"}
                    or type(style.get("count")) is not int or not 1 <= style["count"] <= 10
                    or type(style.get("lookback_days")) is not int or not 5 <= style["lookback_days"] <= 252
                    or style.get("cash") not in known):
                raise ValueError(f"{key}: 모멘텀 규칙의 값을 확인하세요")
        else:
            raise ValueError(f"{key}: 알 수 없는 방식 {kind}")


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def rules_hash(config: Mapping[str, Any]) -> str:
    """투자 방식 비교의 결과를 바꾸는 설정만 모은 지문. 이 값이 바뀌면 기록을 새로 시작해야 한다."""
    pool = [str(t["symbol"]) for t in config["themes"]]
    rules = [{k: v for k, v in style.items() if k not in {"name", "about"}} for style in config["styles"]]
    return _hash([pool, rules])


# ------------------------------------------------------------------
# 계산(순수 함수)
# ------------------------------------------------------------------

def _pct(value: float | None, digits: int = 1) -> float | None:
    return None if value is None or not math.isfinite(value) else round(value * 100, digits)


def _changes(close: pd.Series) -> dict[str, float | None]:
    """기간별 수익률. 그 기간만큼 거래된 적이 없으면 비워 둔다."""
    values = close.to_numpy()
    return {name: (values[-1] / values[-1 - n] - 1.0 if len(values) > n else None) for name, n in PERIODS.items()}


def describe_series(spec: Mapping[str, Any], frame: pd.DataFrame, expected: str, cash: Mapping[str, float | None]) -> dict:
    """종목 하나의 흐름. cash는 같은 기간 CD 금리 수익률이다."""
    row = {"symbol": str(spec["symbol"]), "name": spec["name"], "etf": spec["etf"], "status": "unavailable",
           "as_of": None, "returns": {k: None for k in PERIODS}, "trend": [], "trend_score": None}
    if spec.get("role"):
        row["role"] = spec["role"]
    if frame is None or frame.empty:
        return row
    close = frame["close"]
    as_of = close.index[-1].date().isoformat()
    row.update(as_of=as_of, close=float(close.iloc[-1]))
    changes = _changes(close)
    votes = [None if changes[p] is None or cash.get(p) is None else bool(changes[p] > cash[p]) for p in TREND_PERIODS]
    known = [v for v in votes if v is not None]
    peak = float(close.iloc[-252:].max())
    daily = close.pct_change().dropna().iloc[-20:]
    row.update(
        returns={k: _pct(v) for k, v in changes.items()},
        trend=votes,
        trend_score=(sum(known) / len(known)) if known else None,
        from_high_pct=_pct(float(close.iloc[-1]) / peak - 1.0),
        volatility_pct=_pct(float(daily.std(ddof=1)) * math.sqrt(252)) if len(daily) == 20 else None,
        above_200d=bool(close.iloc[-1] > close.iloc[-200:].mean()) if len(close) >= 200 else None,
        status="ready" if as_of == expected else "stale",
    )
    if "volume" in frame:
        value = (close * frame["volume"]).to_numpy()
        if len(value) >= 60 and value[-60:].mean() > 0:
            row["activity"] = round(float(value[-5:].mean() / value[-60:].mean()), 2)
            row["traded_eok"] = round(float(value[-5:].mean()) / 1e8, 1)
    return row


def average_lines(close: pd.Series) -> list[dict]:
    """이동평균선의 높이와 지금 가격과의 거리."""
    last = float(close.iloc[-1])
    return [{"days": n, "level": round(float(close.iloc[-n:].mean()), 1),
             "distance_pct": _pct(last / float(close.iloc[-n:].mean()) - 1.0)} for n in LINES if len(close) >= n]


def year_range(close: pd.Series) -> dict:
    """최근 1년의 최저·최고 종가와 날짜."""
    year = close.iloc[-PERIODS["year"] - 1:]
    return {name: {"date": day.date().isoformat(), "level": round(float(year[day]), 1)}
            for name, day in (("low", year.idxmin()), ("high", year.idxmax()))}


def theme_state(row: Mapping[str, Any]) -> str | None:
    """한 달과 석 달의 방향으로 나눈 네 가지 상태."""
    month, quarter = row["returns"]["month"], row["returns"]["quarter"]
    if month is None or quarter is None:
        return None
    if month > 0:
        return "상승" if quarter > 0 else "반등"
    return "조정" if quarter > 0 else "하락"


def is_hot(row: Mapping[str, Any]) -> bool:
    """짧은 기간에 크게 오른 테마. 따라 사면 급락에 걸리기 쉬운 구간이다."""
    month, quarter = row["returns"]["month"], row["returns"]["quarter"]
    busy = (row.get("activity") or 0) >= 2.0
    return bool((quarter is not None and quarter >= 40) or (month is not None and (month >= 25 or (month >= 15 and busy))))


def _matrix(frames: Mapping[str, pd.DataFrame], symbols: list[str], index: pd.DatetimeIndex) -> tuple[np.ndarray, np.ndarray]:
    """같은 거래일로 맞춘 종가와 '그날 살 수 있었는지' 표. 빈칸은 직전 값으로만 채운다."""
    prices = np.empty((len(index), len(symbols)))
    listed = np.zeros((len(index), len(symbols)), dtype=bool)
    for j, symbol in enumerate(symbols):
        frame = frames.get(symbol)
        series = (frame["close"].reindex(index).ffill() if frame is not None and not frame.empty
                  else pd.Series(np.nan, index=index))
        listed[:, j] = series.notna().to_numpy()
        prices[:, j] = series.bfill().fillna(1.0).to_numpy()      # 상장 전 값은 비중 0으로만 쓰인다
    return prices, listed


def _month_starts(index: pd.DatetimeIndex, start: int) -> list[int]:
    return sorted({start, *(i for i in range(start, len(index)) if index[i].month != index[i - 1].month)})


def style_targets(style: Mapping[str, Any], prices: np.ndarray, listed: np.ndarray, symbols: list[str],
                  index: pd.DatetimeIndex, start: int, pool: list[str]) -> np.ndarray:
    """날짜별 목표 비중. 매달 첫 거래일에 전날까지의 종가로 정한다."""
    where = {s: i for i, s in enumerate(symbols)}
    table = np.zeros((len(index), len(symbols)))
    if style["kind"] == "hold":
        for symbol, weight in style["weights"].items():
            table[:, where[str(symbol)]] = float(weight)
        return table
    cash = where[style["cash"]]
    days = _month_starts(index, start)
    for k, t in enumerate(days):
        end = days[k + 1] if k + 1 < len(days) else len(index)
        weight = np.zeros(len(symbols))
        if style["kind"] == "trend":
            risk = [where[s] for s in style["risk"]]
            first = t - max(TREND_LOOKBACKS) - 1
            if first >= 0 and listed[first, [*risk, cash]].all():
                weight[risk] = trend_scores(prices[:t, risk], prices[:t, cash], TREND_LOOKBACKS)[0] / len(risk)
        else:
            look = style["lookback_days"]
            ranked = [(prices[t - 1, where[s]] / prices[t - 1 - look, where[s]] - 1.0, s)
                      for s in pool if t - 1 - look >= 0 and listed[t - 1 - look, where[s]]]
            ranked.sort(reverse=style["pick"] == "top")
            for _change, symbol in ranked[: style["count"]]:
                weight[where[symbol]] = 1.0 / style["count"]
        weight[cash] += max(0.0, 1.0 - weight.sum())
        table[t:end] = weight
    return table


def compare_styles(config: Mapping[str, Any], frames: Mapping[str, pd.DataFrame], index: pd.DatetimeIndex,
                   domestic: set[str]) -> list[dict]:
    """투자 방식별 성과. 비용·세금을 뺀 값이고, 1년 치를 거꾸로 계산해 최근 흐름을 같이 본다."""
    pool = [str(r["symbol"]) for r in config["themes"]]
    symbols = [str(r["symbol"]) for r in [*config["assets"], *config["themes"]]]
    prices, listed = _matrix(frames, symbols, index)
    taxable = [s not in domestic for s in symbols]
    since = pd.Timestamp(str(config["styles_since"]))
    start = max(1, min(len(index) - PERIODS["year"] - 1, int(index.searchsorted(since))))
    rows = []
    for style in config["styles"]:
        used = ([str(s) for s in style["weights"]] if style["kind"] == "hold" else [style["cash"], *style.get("risk", [])])
        row = {k: style[k] for k in ("key", "name", "about")}
        if not all(listed[start, symbols.index(s)] for s in used):
            rows.append({**row, "status": "unavailable"})
            continue
        table = style_targets(style, prices, listed, symbols, index, start, pool)
        nav = simulate(style["name"], prices, start, lambda t, _nav: table[t], taxable=taxable, idle=0.0).nav
        days = index[start:]
        returns = {name: _pct(nav[-1] / nav[-1 - n] - 1.0) if len(nav) > n else None for name, n in PERIODS.items()}
        recent = nav[-PERIODS["year"] - 1:]
        after = np.flatnonzero(days >= since)
        # 등록한 날의 종가를 출발점으로 삼는다. 아직 하루도 안 지났거나 그날 가격을 받아 오지 않았으면 비워 둔다.
        forward = _pct(nav[-1] / nav[after[0]] - 1.0, 2) if len(after) > 1 and index[0] <= since else None
        rows.append({**row, "status": "ready", "returns": returns, "since": forward,
                     "since_sessions": max(0, len(after) - 1),
                     "worst_drop_pct": _pct(float((recent / np.maximum.accumulate(recent) - 1.0).min())),
                     "now": [{"symbol": s, "weight_pct": _pct(float(w))} for s, w in zip(symbols, table[-1]) if w > 0.001]})
    return rows


def summarize_flows(days: list[dict]) -> dict:
    """KOSPI 투자자별 순매수(억 원). days는 최근 날짜가 먼저다."""
    if not days:
        return {"status": "unavailable", "days": []}
    # 셋을 더해 0이 안 되는 만큼은 기업(자사주 매입 등)과 기타가 산 몫이다.
    days = [{**d, "corporate": -(d["foreign"] + d["institution"] + d["individual"])} for d in days]
    total = {f"sum_{n}d": {who: sum(d[who] for d in days[:n]) for who in ("foreign", "institution", "individual", "corporate")}
             for n in (5, 20) if len(days) >= n}
    streak = next((i for i, d in enumerate(days) if (d["foreign"] > 0) != (days[0]["foreign"] > 0)), len(days))
    return {"status": "ready", "unit": "억 원", "as_of": days[0]["date"], "days": days,
            "foreign_streak": streak if days[0]["foreign"] > 0 else -streak, **total}


def summarize_funds(rows: Mapping[str, list[tuple[str, float]]] | None) -> dict:
    """주식을 사려고 맡겨 둔 돈(예탁금)과 빌려서 산 돈(신용융자). 단위는 조 원, 최근 날짜가 먼저다."""
    if not rows or not all(rows.get(k) for k in FUNDS):
        return {"status": "unavailable"}
    out: dict[str, Any] = {"status": "ready", "unit": "조 원", "as_of": min(rows[k][0][0] for k in FUNDS)}
    for key in FUNDS:
        series = rows[key]
        out[key] = {"value": round(series[0][1], 1), "high": round(max(v for _, v in series), 1),
                    "change_20d": round(series[0][1] - series[20][1], 1) if len(series) > 20 else None}
    return out


def summarize_background(specs: list[Mapping[str, Any]], series: Mapping[str, list[tuple[str, float]]]) -> list[dict]:
    """환율·금리처럼 국내 시장의 배경이 되는 해외 지표. 최근 날짜가 먼저다."""
    rows = []
    for spec in specs:
        values = series.get(spec["series"]) or []
        rows.append({"key": spec["series"], "name": spec["name"], "unit": spec.get("unit", ""), "digits": spec.get("digits", 2),
                     "about": spec.get("about", ""), "as_of": values[0][0] if values else None,
                     "value": values[0][1] if values else None,
                     "change_month": round(values[0][1] - values[20][1], 2) if len(values) > 20 else None})
    return rows


def etf_money(sizes: Mapping[str, Mapping[str, float]], past: Mapping[str, Mapping[str, Mapping[str, float]]]) -> dict[str, dict]:
    """ETF에 새로 들어온 돈(억 원). 값이 오른 몫은 빼고, 늘어난 주식 수에 지금 값을 곱한다."""
    out = {}
    for symbol, now in sizes.items():
        row = {}
        for name, before in past.items():
            old = before.get(symbol)
            if old:
                row[name] = round((now["shares"] - old["shares"]) * now["price"] / 1e8, 1)
        out[symbol] = row
    return out


def speculation(bets: Mapping[str, list], sizes: Mapping[str, Mapping[str, float]],
                past: Mapping[str, Mapping[str, float]] | None) -> dict:
    """2배 상승 ETF와 2배 하락 ETF의 주식 수가 한 달 새 얼마나 늘었는지(%)와 그 차이."""
    out: dict[str, Any] = {"status": "collecting" if sizes else "unavailable"}
    for side in ("up", "down"):
        growth = [sizes[s]["shares"] / past[s]["shares"] - 1.0 for s in map(str, bets[side])
                  if past and s in sizes and past.get(s, {}).get("shares")]
        out[side] = _pct(sum(growth)) if len(growth) == len(bets[side]) else None
    if out["up"] is not None and out["down"] is not None:
        out.update(status="ready", score=round(out["up"] - out["down"], 1))
    return out


def _won(eok: float) -> str:
    """억 원 단위 금액을 읽기 쉽게."""
    size = abs(eok)
    return f"{size / 10000:.1f}조 원" if size >= 10000 else f"{size:,.0f}억 원"


def summary_lines(board: Mapping[str, Any]) -> list[str]:
    """알림에 넣을 요약. 시장 문장에 최근 한 달 가장 좋았던 투자 방식과 가장 나빴던 방식을 붙인다."""
    lines = list(board.get("headline") or [])
    # 가격이 빠진 ETF를 쓰는 방식은 수익률 없이 들어온다.
    styles = sorted((s for s in board.get("styles") or [] if (s.get("returns") or {}).get("month") is not None),
                    key=lambda s: s["returns"]["month"])
    if len(styles) > 1:
        lines.append(f"투자 방식 {len(styles)}가지 중 최근 한 달 1등은 '{styles[-1]['name']}'({styles[-1]['returns']['month']:+.1f}%), "
                     f"꼴찌는 '{styles[0]['name']}'({styles[0]['returns']['month']:+.1f}%)입니다. "
                     "한 달 성적만 보고 갈아타지는 않습니다.")
    return lines


def headline(board: Mapping[str, Any]) -> list[str]:
    """화면 맨 위에 보여 줄 시장 요약."""
    lines = []
    index = next((a for a in board["assets"] if a["symbol"] == board["index_symbol"]), None)
    trend, stress = board["market"].get("trend") or {}, board["market"].get("stress") or {}
    if index and index["returns"]["month"] is not None and index["returns"]["quarter"] is not None:
        month, quarter = index["returns"]["month"], index["returns"]["quarter"]
        mood = {"상승 추세": "상승 추세입니다", "하락 추세": "하락 추세입니다"}.get(trend.get("label"), "뚜렷한 추세가 없습니다")
        if month > 0 > quarter:
            moved = f"최근 한 달은 {month:.1f}% 올랐지만 석 달 전과 비교하면 아직 {-quarter:.1f}% 빠져 있습니다"
        elif month < 0 < quarter:
            moved = f"최근 한 달은 {-month:.1f}% 빠졌지만 석 달 전보다는 {quarter:.1f}% 올라 있습니다"
        else:
            moved = f"최근 한 달 동안 {abs(month):.1f}%, 석 달 동안 {abs(quarter):.1f}% {'올랐습니다' if quarter > 0 else '빠졌습니다'}"
        lines.append(f"코스피200은 {mood}. {moved}.")
    if stress.get("level") is not None:
        fall = abs(stress["drawdown_pct"])
        lines.append((f"1년 고점 대비 {fall:.0f}% 빠졌고" if fall >= 1 else "1년 고점 부근이고")
                     + f", 위기 단계는 {stress['level']}단계({stress['name']})입니다.")
    flows = board["flows"].get("sum_5d")
    if flows:
        streak = board["flows"].get("foreign_streak") or 0
        lead = f"외국인이 {abs(streak)}거래일 연속 {'순매수' if streak > 0 else '순매도'} 중입니다. " if abs(streak) >= 5 else ""
        foreign, institution = flows["foreign"], flows["institution"]
        if (foreign >= 0) == (institution >= 0):
            pair = f"외국인이 {_won(foreign)}, 기관이 {_won(institution)}을 {'샀' if foreign >= 0 else '팔았'}습니다"
        else:
            pair = (f"외국인이 {_won(foreign)}을 {'사고' if foreign >= 0 else '팔고'} "
                    f"기관이 {_won(institution)}을 {'샀' if institution >= 0 else '팔았'}습니다")
        lines.append(f"{lead}최근 5거래일 동안 {pair}.")
    funds = board.get("funds") or {}
    if funds.get("status") == "ready" and funds["deposit"]["change_20d"] is not None and funds["credit"]["change_20d"] is not None:
        def drift(item, up, down):
            change = item["change_20d"]
            return f"{item['value']:.1f}조 원으로 한 달 새 {abs(change):.1f}조 원 {up if change >= 0 else down}"
        lines.append(f"투자자 예탁금은 {drift(funds['deposit'], '늘었고', '줄었고')}, "
                     f"신용융자 잔고는 {drift(funds['credit'], '늘었습니다', '줄었습니다')}.")
    ready = [t for t in board["themes"] if t["returns"]["quarter"] is not None and t["status"] == "ready"]
    if ready:
        up = [t for t in ready if t["returns"]["quarter"] > 0]
        best = max(ready, key=lambda t: t["returns"]["month"])
        month = best["returns"]["month"]
        count = (f"석 달 전보다 오른 테마는 {len(ready)}개 중 {len(up)}개{'뿐' if len(up) * 3 <= len(ready) else ''}입니다." if up
                 else f"테마 {len(ready)}개가 모두 석 달 전보다 빠졌습니다.")
        lines.append(f"{count} " + (f"한 달 동안은 {best['name']}({month:+.1f}%) 테마가 가장 많이 올랐습니다." if month > 0
                                    else "한 달 동안 오른 테마는 하나도 없습니다."))
    return lines


def build_market_board(
    config: Mapping[str, Any], prices: Mapping[str, pd.DataFrame], *, now: datetime, holidays: set[str],
    flows: list[dict] | None = None, trades: list[dict] | None = None, trade_names: Mapping[str, str] | None = None,
    domestic: set[str] = frozenset({"069500"}), issues: list[str] | None = None,
    funds: Mapping[str, list[tuple[str, float]]] | None = None, sizes: Mapping[str, Mapping[str, float]] | None = None,
    past_sizes: Mapping[str, Mapping[str, Mapping[str, float]]] | None = None,
    background: Mapping[str, list[tuple[str, float]]] | None = None, baskets: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict:
    """'오늘의 시장'에 저장할 내용. 입력만으로 계산하고 파일이나 네트워크를 쓰지 않는다.

    baskets는 계좌 키 → 설정이다. 넘기면 보유 종목마다 손절선까지 남은 거리를 함께 잰다.
    """
    validate_config(config)
    expected = finished_session(now, holidays)
    limit = pd.Timestamp(expected)
    frames = {s: f.loc[f.index <= limit] for s, f in prices.items() if f is not None and not f.empty}
    assets, themes = config["assets"], config["themes"]
    index_symbol = next(str(a["symbol"]) for a in assets if a.get("role") == "index")
    cash_symbol = next(str(a["symbol"]) for a in assets if a.get("role") == "cash")
    problems = list(issues or [])
    base = frames.get(index_symbol)
    if base is None or base.index[-1] != limit or cash_symbol not in frames:
        return {"schema_version": SCHEMA_VERSION, "research_only": True, "status": "unavailable", "as_of": None,
                "expected_session": expected, "generated_at": now.isoformat(), "config_hash": _hash(config),
                "issues": sorted({*problems, "KODEX 200이나 CD금리 ETF의 최근 종가가 없습니다"})}
    cash_change = _changes(frames[cash_symbol]["close"])
    asset_rows = [describe_series(a, frames.get(str(a["symbol"])), expected, cash_change) for a in assets]
    theme_rows = []
    for theme in themes:
        row = describe_series(theme, frames.get(str(theme["symbol"])), expected, cash_change)
        row.update(state=theme_state(row), hot=is_hot(row))
        theme_rows.append(row)
    money = etf_money(sizes or {}, past_sizes or {})
    for row in [*asset_rows, *theme_rows]:
        row["money"] = money.get(row["symbol"], {})
    known = [r["above_200d"] for r in theme_rows if r.get("above_200d") is not None]
    for row in [*asset_rows, *theme_rows]:
        if row["status"] != "ready":
            problems.append(f"{row['etf']}: 최근 종가 {row['as_of'] or '없음'}")
    fresh = {}
    for symbol, frame in frames.items():
        if len(_sessions(str(frame.index[-1].date()), expected, holidays)) - 1 <= STALE_LIMIT:
            fresh[symbol] = frame
    closes = base["close"].tolist()
    by_day = {s: {d.date().isoformat(): float(v) for d, v in f["close"].items()} for s, f in frames.items()}
    board = {
        "schema_version": SCHEMA_VERSION, "research_only": True, "generated_at": now.isoformat(),
        "as_of": expected, "expected_session": expected, "config_hash": _hash(config),
        "index_symbol": index_symbol,
        "market": {"trend": trend_votes(closes), "stress": stress_level(closes), "lines": average_lines(base["close"]),
                   "price": closes[-1], "range": year_range(base["close"]),
                   "breadth": {"total": len(known), "above_200d": sum(known)}},
        "flows": summarize_flows(flows or []), "funds": summarize_funds(funds),
        "background": summarize_background(config["background"], background or {}),
        "speculation": speculation(config["speculation"], sizes or {}, (past_sizes or {}).get("month")),
        "etf_sizes": {s: dict(v) for s, v in (sizes or {}).items()},
        "assets": asset_rows, "themes": theme_rows,
        "styles": compare_styles(config, fresh, base.index, domestic),
        "styles_since": str(config["styles_since"]), "rules_hash": rules_hash(config),
        "trade_review": review_trades(trades or [], by_day, benchmark=index_symbol, names=trade_names or {}, ignore={cash_symbol}),
        "holdings": {key: watch_account(basket, [t for t in trades or [] if t["account_key"] == key], by_day,
                                        as_of=expected, today=now.date(), names=trade_names or {})
                     for key, basket in (baskets or {}).items()},
    }
    if board["flows"]["status"] != "ready":
        problems.append("투자자별 매매동향을 받지 못했습니다")
    if board["funds"]["status"] != "ready":
        problems.append("예탁금과 신용융자 잔고를 받지 못했습니다")
    if not sizes:
        problems.append("ETF 순자산을 받지 못했습니다")
    problems += [f"{r['name']}: 값을 받지 못했습니다" for r in board["background"] if r["value"] is None]
    problems += [issue for account in board["holdings"].values() for issue in account["issues"]]
    board["headline"] = headline(board)
    board["issues"] = sorted(set(problems))
    board["status"] = "ready" if not board["issues"] else "partial"
    return board


# ------------------------------------------------------------------
# 수집·저장·읽기
# ------------------------------------------------------------------

def _clean_frame(raw: pd.DataFrame, holidays: set[str]) -> pd.DataFrame:
    frame = raw.copy()
    frame.columns = [str(c).lower() for c in frame.columns]
    days = pd.to_datetime(frame["date"] if "date" in frame else frame.index)
    frame.index = pd.DatetimeIndex(days).tz_localize(None).normalize()
    frame = frame[[c for c in ("close", "volume") if c in frame]].apply(pd.to_numeric, errors="coerce")
    frame = frame[(frame["close"] > 0) & (frame.index.dayofweek < 5)].sort_index()
    frame = frame[~frame.index.strftime("%Y-%m-%d").isin(holidays)]
    if frame.index.has_duplicates:
        raise ValueError("같은 날짜의 종가가 둘 이상")
    return frame


def _fetch_prices(symbols: list[str], start: str, end: str, holidays: set[str], collector=None, workers: int = 4,
                  etfs: set[str] = frozenset()):
    """종목별 일봉. 실패한 종목은 빼고 사유(예외 이름)만 남긴다. etfs는 저녁 거래가 없어 확인하지 않는다."""
    if collector is None:
        from types import SimpleNamespace

        from core.data_collector import DataCollector

        def fetch(symbol):
            # DataCollector는 마지막 요청 정보를 들고 있어 동시에 쓰지 않고 종목마다 만든다.
            return DataCollector(SimpleNamespace(
                settings={"data_source": {"allow_kis_fallback": False, "regular_session": symbol not in etfs}},
            )).fetch_korean_stock(symbol, start, end)
    else:
        def fetch(symbol):
            return collector.fetch_korean_stock(symbol, start, end)

    def one(symbol):
        try:
            raw = fetch(symbol)
            if raw is None or raw.empty:
                return symbol, None, "가격 없음"
            return symbol, _clean_frame(raw, holidays), None
        except Exception as exc:                        # 공급자 오류 문구에는 주소가 섞일 수 있다
            return symbol, None, type(exc).__name__

    frames, failures = {}, []
    with ThreadPoolExecutor(max_workers=workers if collector is None else 1) as pool:
        for symbol, frame, error in pool.map(one, symbols):
            if error:
                failures.append(f"{symbol} 가격 조회 실패({error})")
            else:
                frames[symbol] = frame
    return frames, failures


def fetch_flows(sessions: list[str], *, get=None) -> list[dict]:
    """KOSPI 투자자별 순매수(억 원). 다음 금융의 공개 자료이며 거래소 계약 자료가 아니다."""
    try:
        if get is None:
            response = session().get(
                FLOW_URL, params={"market": "KOSPI", "page": 1, "perPage": 30, "pagination": "true"}, timeout=15,
                allow_redirects=False, headers={**HEADERS, "Referer": FLOW_PAGE})
            response.raise_for_status()
            data = response.json()
        else:
            data = get(FLOW_URL)
        rows = {}
        for row in data["data"]:
            number = {who: float(row[f"{key}StraightPurchasePrice"]) / 1e8
                      for who, key in (("foreign", "foreign"), ("institution", "institution"), ("individual", "individual"))}
            if all(math.isfinite(v) for v in number.values()):
                rows[str(row["date"])[:10]] = {"date": str(row["date"])[:10], **{k: round(v) for k, v in number.items()}}
    except Exception:
        return []
    # 중간이 빈 합계는 뜻이 달라지므로, 최근 날짜부터 끊기지 않은 구간만 쓴다.
    kept = []
    for day in sorted(sessions, reverse=True):
        if day not in rows:
            break
        kept.append(rows[day])
    return kept


def fetch_funds(end: str, *, post=None, days: int = 400) -> dict[str, list[tuple[str, float]]] | None:
    """투자자예탁금과 신용융자(조 원). 금융투자협회 통계이며 하루 이틀 늦게 올라온다."""
    if post is None:
        def post(url, body):
            response = session().post(url, json=body, timeout=15, headers=HEADERS)
            response.raise_for_status()
            return response.json()

    last = date.fromisoformat(end)
    out = {}
    for key, name in FUNDS.items():
        try:
            data = post(FUNDS_URL, {"dmSearch": {
                "tmpV40": "1000000", "tmpV41": "1", "tmpV1": "D", "OBJ_NM": name,
                "tmpV45": f"{last - timedelta(days=days):%Y%m%d}", "tmpV46": f"{last:%Y%m%d}"}})
            rows = [(f"{r['TMPV1'][:4]}-{r['TMPV1'][4:6]}-{r['TMPV1'][6:8]}", float(r["TMPV2"]) / 1e6) for r in data["ds1"]]
        except Exception:
            return None
        rows = sorted((r for r in rows if math.isfinite(r[1]) and r[1] > 0), reverse=True)
        if not rows:
            return None
        out[key] = rows
    return out


def fetch_background(names: list[str], end: str, *, get=None, days: int = 60) -> dict[str, list[tuple[str, float]]]:
    """해외 지표. 휴일은 빈칸으로 오므로 뺀다. 못 받은 항목은 넣지 않는다."""
    begin = (date.fromisoformat(end) - timedelta(days=days)).isoformat()

    def one(name):
        try:
            if get is None:
                response = session().get(BACKGROUND_URL, params={"id": name, "cosd": begin}, timeout=15,
                                         allow_redirects=False, headers=HEADERS)
                response.raise_for_status()
                text = response.text
            else:
                text = get(name)
            rows = []
            for line in text.splitlines()[1:]:
                day, _, value = line.partition(",")
                if value.strip() not in {"", "."} and math.isfinite(float(value)):
                    rows.append((date.fromisoformat(day).isoformat(), float(value)))
            return name, sorted(rows, reverse=True)
        except Exception:
            return name, []

    with ThreadPoolExecutor(max_workers=4) as pool:
        return {name: rows for name, rows in pool.map(one, names) if rows}


def fetch_etf_sizes(symbols: set[str], *, get=None) -> dict[str, dict[str, float]]:
    """ETF 순자산(억 원)과 주식 수. 주식 수가 늘면 그만큼 새 돈이 들어온 것이다."""
    try:
        if get is None:
            response = session().get(ETF_LIST_URL, timeout=15, allow_redirects=False, headers=HEADERS)
            response.raise_for_status()
            response.encoding = "cp949"
            data = response.json()
        else:
            data = get(ETF_LIST_URL)
        out = {}
        for row in data["result"]["etfItemList"]:
            price, size = float(row["nowVal"]), float(row["marketSum"])
            if row["itemcode"] in symbols and price > 0 and size > 0:
                out[row["itemcode"]] = {"size_eok": size, "price": price, "shares": round(size * 1e8 / price)}
        return out
    except Exception:
        return {}


def read_sizes(directory: str | Path, day: str) -> dict[str, dict]:
    """그날 저장해 둔 ETF 주식 수. 파일이 없으면 비어 있다."""
    try:
        return json.loads((Path(directory) / "history" / f"{day}.json").read_text(encoding="utf-8")).get("etf_sizes") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def read_past_sizes(directory: str | Path, sessions: list[str]) -> dict[str, dict]:
    """1주와 1달 전에 저장해 둔 ETF 주식 수. 그날 기록이 없으면 넣지 않는다."""
    past = {name: read_sizes(directory, sessions[-1 - count]) for name, count in MONEY_SESSIONS.items() if len(sessions) > count}
    return {name: sizes for name, sizes in past.items() if sizes}


def _rules_changed(config: Mapping[str, Any], directory: str | Path) -> bool:
    """규칙은 바꾸고 시작일은 그대로 두면, 고친 뒤에 거꾸로 계산한 성과가 실적처럼 보인다."""
    try:
        saved = json.loads((Path(directory) / "latest.json").read_text(encoding="utf-8"))
        return bool(saved["styles_since"] == str(config["styles_since"]) and saved["rules_hash"] != rules_hash(config))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def read_trades(db_path: str | Path) -> list[dict]:
    """모의투자 매매 기록. 읽기 전용으로 열고, 파일이 없으면 만들지 않는다."""
    path = Path(db_path).resolve()
    if not path.is_file():
        raise FileNotFoundError("매매 기록 DB가 없습니다")
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT id, executed_at, symbol, action, quantity, price, reason, account_key FROM trade_history "
            "WHERE mode='paper' AND account_key LIKE 'basket_rebalance:%' AND account_key NOT LIKE '%@archived%' ORDER BY id"
        ).fetchall()
    return [dict(row) for row in rows]


def _database_path() -> Path:
    from config.config_loader import load_settings

    raw = Path(os.environ.get("QUANT_DB_PATH") or (load_settings().get("database") or {}).get("sqlite_path", "data/quant_trader.db"))
    return raw if raw.is_absolute() else ROOT / raw


def _keep_checks(board: dict, before: Mapping[str, Any], trades: list[dict] | None) -> dict:
    """이번에 계산하지 못한 보유 종목은 앞서 저장한 점검 결과를 그 날짜와 함께 남긴다. 빼면 손절 경고가 사라진다."""
    for key, account in (board.get("holdings") or {}).items():
        old = (before.get("holdings") or {}).get(key) or {}
        if not old or any(old.get(k) != account[k] for k in ("stop_pct", "basis", "benchmark")):
            continue                                    # 손절 규칙이 바뀌었으면 예전 계산은 쓸 수 없다
        done = {row["symbol"] for row in account["holdings"]}
        rows = [{"as_of": old["as_of"], **row} for row in old["holdings"] if row["symbol"] not in done]
        if trades is not None:
            rows = still_held(rows, [t for t in trades if t["account_key"] == key])
        account["holdings"] = sorted([*account["holdings"], *rows], key=lambda r: r["relative_pct"])
    return board


def collect_market_board(config: dict | None = None, *, now: datetime | None = None, collector=None, flow_get=None,
                         funds_post=None, size_get=None, background_get=None, db_path: str | Path | None = None,
                         directory: str | Path | None = None) -> dict:
    """공개 시세와 매매 기록(읽기 전용)을 모아 '오늘의 시장'을 만든다."""
    from config.config_loader import load_yaml

    config = config or load_board_config()
    now = (now or datetime.now(KST)).astimezone(KST)
    holidays = _calendar()
    expected_session(now)                               # 올해 휴장일이 없으면 여기서 멈춘다
    expected = finished_session(now, holidays)
    begin = (date.fromisoformat(expected) - timedelta(days=config["history_calendar_days"])).isoformat()
    issues = []
    try:
        trades = read_trades(db_path or _database_path())
    except (OSError, sqlite3.Error, ValueError) as exc:
        trades = None
        issues.append(f"매매 기록을 읽지 못했습니다({type(exc).__name__})")
    etfs = [str(r["symbol"]) for r in [*config["assets"], *config["themes"]]]
    symbols = etfs + sorted({str(t["symbol"]) for t in trades or []} - set(etfs))
    frames, failures = _fetch_prices(symbols, begin, expected, holidays, collector, etfs=set(etfs))
    baskets = (load_yaml(str(ROOT / "config" / "baskets.yaml")) or {}).get("baskets") or {}
    names = {str(s): n for b in baskets.values() for s, n in (b.get("holding_names") or {}).items()}
    names |= {str(r["symbol"]): r["etf"] for r in [*config["assets"], *config["themes"]]}
    taxed = set(map(str, (((load_yaml(str(ROOT / "config" / "risk_params.yaml")) or {}).get("transaction_costs") or {})
                          .get("holding_period_income_tax") or {}).get("symbols") or []))
    foreign = {str(r["symbol"]) for r in [*config["assets"], *config["themes"]] if r.get("taxable")}
    sessions = [d.date().isoformat() for d in _sessions(
        (date.fromisoformat(expected) - timedelta(days=45)).isoformat(), expected, holidays)]
    flows = fetch_flows(sessions[-FLOW_SESSIONS:], get=flow_get)
    watched = set(etfs) | {str(s) for side in ("up", "down") for s in config["speculation"][side]}
    folder = directory or board_directory()
    # ETF 주식 수는 지난 날짜 것을 다시 받을 수 없다. 이번에 못 받은 종목은 같은 날 먼저 저장해 둔 값을 쓴다.
    sizes = {**read_sizes(folder, expected), **fetch_etf_sizes(watched, get=size_get)}
    if _rules_changed(config, folder):
        issues.append("투자 방식 규칙이 바뀌었는데 비교 시작일(styles_since)이 예전 날짜입니다")
    board = build_market_board(
        config, frames, now=now, holidays=holidays, flows=flows, trades=trades, trade_names=names,
        domestic=set(symbols) - taxed - foreign, issues=[*issues, *failures],
        funds=fetch_funds(expected, post=funds_post), sizes=sizes, past_sizes=read_past_sizes(folder, sessions),
        background=fetch_background([r["series"] for r in config["background"]], expected, get=background_get),
        baskets={f"basket_rebalance:{name}": b for name, b in baskets.items() if b.get("enabled")},
    )
    return _keep_checks(board, read_market_board(Path(folder) / "latest.json", now=now), trades)


def save_market_board(board: dict, directory: str | Path | None = None) -> Path:
    """그날 자료를 날짜별로 남기고 latest.json을 바꾼다."""
    folder = Path(directory) if directory else board_directory()
    history = folder / "history"
    history.mkdir(parents=True, exist_ok=True)
    content = json.dumps(board, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    targets = [folder / "latest.json"]
    if board.get("as_of"):
        targets.insert(0, history / f"{board['as_of']}.json")
    for target in targets:
        temporary = target.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return targets[-1]


def read_market_board(path: str | Path | None = None, *, now: datetime | None = None) -> dict:
    """화면용. 저장된 자료만 읽고, 직전 거래일 자료도 없으면 status를 stale로 알린다."""
    target = Path(path) if path else board_directory() / "latest.json"
    try:
        board = json.loads(target.read_text(encoding="utf-8"))
        if board.get("schema_version") != SCHEMA_VERSION or board.get("research_only") is not True:
            raise ValueError("저장된 파일 형식이 다릅니다")
        if board.get("status") not in {"ready", "partial", "unavailable"}:
            raise ValueError("저장된 파일의 상태 값이 다릅니다")
        if board["status"] != "unavailable" and str(board.get("as_of")) < expected_session(now):
            board["status"] = "stale"
        return board
    except FileNotFoundError:
        return {"schema_version": SCHEMA_VERSION, "research_only": True, "status": "not_started", "issues": []}
    except (OSError, ValueError, TypeError, KeyError):
        return {"schema_version": SCHEMA_VERSION, "research_only": True, "status": "unavailable",
                "issues": ["저장해 둔 시장 데이터를 읽지 못했습니다"]}
