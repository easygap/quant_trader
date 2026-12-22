#!/usr/bin/env python3
"""추세 배분의 과거 검증.

추세 점수는 화면의 투자 방식 비교와 같은 함수(core.allocation_sim.trend_scores)로 매기고, 전날까지의 종가만
보고 다음 거래일 종가에 사고판다. 편도 비용과 국내 상장 해외·채권·금 ETF의 매매차익
과세(15.4%, 손실 상계 없음)를 뺀 뒤의 성과를 비교한다.

규칙과 합격 기준은 성과를 계산하기 전에 docs/TREND_TRACK_20261222.md에 적어 두었다. 이 도구는
그 기준을 그대로 계산할 뿐이고, 결과에 맞춰 규칙이나 기준을 고르지 않는다.

자료는 tools/fetch_trend_history.py로 만든다.
실행: python tools/trend_allocation_backtest.py [--data-dir 폴더] [--quick] [--json 결과파일]
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from pathlib import Path

import numpy as np

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

from core.allocation_sim import BAND, COST, IDLE_CASH, TREND_LOOKBACKS, simulate, trend_scores  # noqa: E402

ASSETS = ("KR", "US", "GOLD", "KTB")
EXTRA = ("DEV", "UST", "USTH")            # 비교용: 미국 밖 선진국 주식, 미국채(환노출·환헤지)
CASH = "CASH"
KR_DIVIDEND_DRAG = 0.0028                 # KODEX 200 분배금(연 1.8% 안팎)에 붙는 배당소득세
START = "2005-02-01"
BEFORE_CRASH = "2026-06-22"               # KOSPI 200의 2026년 고점
SUBPERIODS = (("2005-01-01", "2009-12-31"), ("2010-01-01", "2014-12-31"),
              ("2015-01-01", "2019-12-31"), ("2020-01-01", "2026-12-31"))
CRISES = (("2008 금융위기", "2007-10-31", "2008-10-24"), ("2011 유럽 위기", "2011-05-02", "2011-09-26"),
          ("2018 하락장", "2018-01-29", "2019-01-03"), ("2020 코로나", "2020-01-22", "2020-03-19"),
          ("2022 긴축", "2021-06-25", "2022-09-30"), ("2026 급락", "2026-06-22", "2026-11-25"))
LOOKBACK_SETS = (TREND_LOOKBACKS, (42, 105, 231), (84, 147, 273), (21, 63, 252), (21, 63, 126, 252),
                 (126, 252), (210,), (252,))
BANDS = (0.03, 0.05, 0.08)


def equal_base(_window):
    """기본 규칙: 자산마다 같은 비중."""
    return np.full(_window.shape[1], 1.0 / _window.shape[1])


def inverse_volatility_base(window, days=126, cap=0.35):
    """비교용: 최근 변동성의 역수로 나눈 비중. 한 자산이 상한을 넘으면 넘친 만큼을 나머지에 나눈다."""
    recent = window[-(days + 1):]
    raw = 1.0 / np.maximum(np.std(recent[1:] / recent[:-1] - 1.0, axis=0, ddof=1), 1e-4)
    weights, capped = raw / raw.sum(), np.zeros(raw.size, dtype=bool)
    for _ in range(raw.size):
        over = (weights > cap + 1e-12) & ~capped
        if not over.any():
            break
        capped |= over
        weights = np.where(capped, cap, 0.0)
        if (~capped).any():
            weights += np.where(~capped, raw / raw[~capped].sum() * (1.0 - weights.sum()), 0.0)
    return weights


def decision_days(dates, start, offset=0):
    """매달 (offset+1)번째 거래일. 첫 결정은 시작일에 한다."""
    months = np.array([d[:7] for d in dates])
    first = [i for i in range(1, len(dates)) if months[i] != months[i - 1]]
    chosen = []
    for k, i in enumerate(first):
        end = first[k + 1] if k + 1 < len(first) else len(dates)
        day = min(i + offset, end - 1)
        if day >= start:
            chosen.append(day)
    return sorted({start, *chosen})


def trend_targets(prices, dates, start, *, lookbacks=TREND_LOOKBACKS, base_of=equal_base, offset=0):
    """날짜별 목표 비중(자산 + CD). 결정일 t의 목표는 t-1일까지의 종가로 정한다."""
    table = np.zeros((len(dates), prices.shape[1]))
    days = decision_days(dates, start, offset)
    for k, t in enumerate(days):
        score = trend_scores(prices[:t, :-1], prices[:t, -1], lookbacks)[0]
        end = days[k + 1] if k + 1 < len(days) else len(dates)
        table[t:end, :-1] = base_of(prices[:t, :-1]) * score
        table[t:end, -1] = 1.0 - table[t, :-1].sum()
    return table


def run_trend(name, prices, dates, start, *, taxable, band=BAND, cost=COST, **rule):
    table = trend_targets(prices, dates, start, **rule).tolist()
    return simulate(name, prices, start, lambda t, _nav: table[t], taxable=taxable, band=band, cost=cost)


def run_fixed(name, prices, start, weights, *, taxable, band=BAND, cost=COST, idle=IDLE_CASH):
    return simulate(name, prices, start, lambda _t, _nav: weights, taxable=taxable, band=band, cost=cost, idle=idle)


def run_pocket(prices, index_close, start, *, taxable, cost=COST):
    """지금 운용 중인 ETF 적립 규칙(kr_pocket): 주식 47.5·CD 47.5·현금 5, 추세·낙폭 규칙.

    KOSPI 200이 200일선보다 2% 아래면, 또는 계좌가 고점에서 10% 빠지면 주식을 절반으로
    줄인다(각각 2% 위, -5% 안으로 돌아오면 복귀). 둘이 겹치면 한 번만 줄인다.
    """
    average = np.full(len(index_close), np.nan)
    total = np.cumsum(np.insert(index_close, 0, 0.0))
    average[199:] = (total[200:] - total[:-200]) / 200
    gap = index_close / average - 1.0
    state = {"below": None, "guard": False, "peak": 1.0}
    kr = 0                                             # 첫 열이 KODEX 200
    count = prices.shape[1]

    def target(t, nav):
        g = gap[t - 1]
        if not math.isnan(g):
            if state["below"] is None:
                state["below"] = g < 0
            elif state["below"] and g > 0.02:
                state["below"] = False
            elif not state["below"] and g < -0.02:
                state["below"] = True
        if len(nav):
            state["peak"] = max(state["peak"], nav[-1])
            drop = nav[-1] / state["peak"] - 1.0
            state["guard"] = drop <= -0.10 or (state["guard"] and drop < -0.05)
        stock = 0.25 if (state["below"] or state["guard"]) else 0.5
        weights = [0.0] * count
        weights[kr] = stock
        weights[-1] = 1.0 - stock
        return weights

    return simulate("적립 계좌 규칙(현재)", prices, start, target, taxable=taxable, band=0.08, cost=cost, idle=0.05)


def monthly_returns(nav, dates):
    """월말 순자산으로 만든 월 수익률. 첫 달은 시작일부터 잰다."""
    months = np.array([d[:7] for d in dates])
    last = np.append(np.flatnonzero(months[1:] != months[:-1]), len(dates) - 1)
    ends = nav[last]
    return ends / np.append(1.0, ends[:-1]) - 1.0, months[last]


def metrics(nav, cash_nav, dates):
    years = len(nav) / 252
    ret, _ = monthly_returns(nav / nav[0], dates)
    base, _ = monthly_returns(cash_nav / cash_nav[0], dates)
    excess = ret - base
    peak = np.maximum.accumulate(nav)
    drawdown = nav / peak - 1.0
    cagr = (nav[-1] / nav[0]) ** (1 / years) - 1
    year_end = {d[:4]: nav[i] for i, d in enumerate(dates)}
    levels = [nav[0], *year_end.values()]
    annual = {y: levels[k + 1] / levels[k] - 1 for k, y in enumerate(year_end)}
    worst = min(annual, key=annual.get)
    under = longest = 0
    for flag in drawdown < 0:
        under = under + 1 if flag else 0
        longest = max(longest, under)
    return {
        "cagr": cagr,
        "volatility": float(np.std(ret, ddof=1) * math.sqrt(12)),
        "sharpe": float(excess.mean() / np.std(excess, ddof=1) * math.sqrt(12)) if np.std(excess) > 1e-9 else 0.0,
        "mdd": float(drawdown.min()),
        "calmar": float(cagr / -drawdown.min()) if drawdown.min() < 0 else math.nan,
        "worst_year": [worst, annual[worst]],
        "longest_underwater_days": int(longest),
        "annual": annual,
    }


def sharpe_difference(a, b, cash_nav, dates, *, draws=2000, block=6, seed=20261222):
    """월 수익률을 평균 6개월 덩어리로 다시 뽑아(정상 부트스트랩) 샤프 차이의 90% 구간을 낸다."""
    ra, _ = monthly_returns(a / a[0], dates)
    rb, _ = monthly_returns(b / b[0], dates)
    rc, _ = monthly_returns(cash_nav / cash_nav[0], dates)
    ea, eb = ra - rc, rb - rc
    n = len(ea)
    rng = np.random.default_rng(seed)
    index = np.empty((draws, n), dtype=int)
    index[:, 0] = rng.integers(0, n, draws)
    jump = rng.random((draws, n)) < 1.0 / block
    fresh = rng.integers(0, n, (draws, n))
    for k in range(1, n):
        index[:, k] = np.where(jump[:, k], fresh[:, k], (index[:, k - 1] + 1) % n)

    def ratio(x):
        picked = x[index]
        return picked.mean(axis=1) / picked.std(axis=1, ddof=1) * math.sqrt(12)

    diff = ratio(ea) - ratio(eb)
    return {"low": float(np.quantile(diff, 0.05)), "median": float(np.median(diff)),
            "high": float(np.quantile(diff, 0.95)), "share_positive": float((diff > 0).mean())}


def load(data_dir):
    """검증 자료. 열은 ASSETS + EXTRA + CD 순서다."""
    import pandas as pd

    frame = pd.read_csv(Path(data_dir) / "krw_assets.csv", index_col=0, parse_dates=True)
    frame = frame[[*ASSETS, *EXTRA, CASH]].astype(float)
    index = pd.read_csv(Path(data_dir) / "KS200.csv", index_col=0, parse_dates=True)["Close"].astype(float)
    index = index.reindex(frame.index)
    if frame.isna().any().any() or index.isna().any() or not frame.index.is_monotonic_increasing:
        raise ValueError("검증 자료에 빈 값이 있거나 날짜가 뒤섞여 있습니다")
    frame["KR"] *= np.exp(-KR_DIVIDEND_DRAG * np.arange(len(frame)) / 252)
    return frame.to_numpy(), index.to_numpy(), [str(d.date()) for d in frame.index]


def slice_metrics(nav, cash_nav, dates, first, last):
    pick = [i for i, d in enumerate(dates) if first <= d <= last]
    if len(pick) < 60:
        return None
    lo = max(0, pick[0] - 1)
    return metrics(nav[lo: pick[-1] + 1], cash_nav[lo: pick[-1] + 1], dates[lo: pick[-1] + 1])


def _brief(run, cash_nav, dates, last=None):
    m = metrics(run.nav, cash_nav, dates) if last is None else slice_metrics(run.nav, cash_nav, dates, dates[0], last)
    return {k: m[k] for k in ("cagr", "sharpe", "mdd")}


def evaluate(everything, index_close, dates, *, quick=False):
    names = [*ASSETS, *EXTRA, CASH]
    column = {name: i for i, name in enumerate(names)}

    def pick(assets):
        """고른 자산과 CD만 담은 가격표와 과세 여부."""
        return (everything[:, [column[a] for a in (*assets, CASH)]], [a != "KR" for a in assets] + [True])

    prices, taxable = pick(ASSETS)
    start = next(i for i, d in enumerate(dates) if d >= START)
    window = dates[start:]
    cash_nav = prices[start:, -1] / prices[start, -1]
    size = len(ASSETS)
    trend = run_trend("추세 배분", prices, dates, start, taxable=taxable)
    average = trend.weights.mean(axis=0) / (1.0 - IDLE_CASH)
    average[-1] = 1.0 - average[:-1].sum()
    runs = {
        "trend": trend,
        "same_average": run_fixed("같은 평균 비중으로 계속 보유", prices, start, average.tolist(), taxable=taxable),
        "fixed": run_fixed("네 자산 같은 비중으로 계속 보유", prices, start, [1.0 / size] * size + [0.0], taxable=taxable),
        "pocket": run_pocket(prices, index_close, start, taxable=taxable),
        "kospi200": run_fixed("KODEX 200만 보유", prices, start, [1.0] + [0.0] * size, taxable=taxable, idle=0.0),
        "cash": run_fixed("CD 금리만", prices, start, [0.0] * size + [1.0], taxable=taxable, idle=0.0),
    }
    out = {"start": window[0], "end": window[-1], "strategies": {}}
    for key, run in runs.items():
        row = metrics(run.nav, cash_nav, window)
        row.update(name=run.name, turnover=run.turnover, trades=run.trades,
                   average_weights=dict(zip([*ASSETS, CASH], map(float, run.weights.mean(axis=0)))),
                   before_crash=_brief(run, cash_nav, window, BEFORE_CRASH) if window[-1] > BEFORE_CRASH else None)
        row["subperiods"] = [
            {"from": a, "to": b, **{k: v for k, v in (slice_metrics(run.nav, cash_nav, window, a, b) or {}).items()
                                     if k in {"cagr", "sharpe", "mdd"}}} for a, b in SUBPERIODS]
        row["crises"] = {}
        for label, a, b in CRISES:
            days = [i for i, d in enumerate(window) if a <= d <= b]
            row["crises"][label] = float(run.nav[days[-1]] / run.nav[days[0]] - 1) if len(days) > 1 else None
        out["strategies"][key] = row
    out["sharpe_difference"] = {k: sharpe_difference(trend.nav, runs[k].nav, cash_nav, window)
                                for k in ("kospi200", "pocket", "same_average", "fixed")}
    if not quick:
        out["settings"] = []
        for looks, band, (label, base_of) in itertools.product(
                LOOKBACK_SETS, BANDS, (("같은 비중", equal_base), ("변동성 역수", inverse_volatility_base))):
            run = run_trend("settings", prices, dates, start, taxable=taxable, band=band, lookbacks=looks, base_of=base_of)
            out["settings"].append({"lookbacks": looks, "band": band, "base": label, **_brief(run, cash_nav, window)})
        out["fixed_bands"] = [{"band": band, **_brief(run_fixed(
            "band", prices, start, [1.0 / size] * size + [0.0], taxable=taxable, band=band), cash_nav, window)} for band in BANDS]
        out["offsets"] = [{"offset": offset, **_brief(run_trend(
            "offset", prices, dates, start, taxable=taxable, offset=offset), cash_nav, window)} for offset in range(21)]
        out["swaps"], out["fixed_swaps"] = [], []
        swaps = [(f"{drop} 빼기", [a for a in ASSETS if a != drop]) for drop in ASSETS]
        swaps.append(("미국 주식 대신 미국 밖 선진국 주식", ["DEV" if a == "US" else a for a in ASSETS]))
        for label, assets in swaps:
            table, tax = pick(assets)
            count = len(assets)
            out["swaps"].append({"change": label, **_brief(
                run_trend("swap", table, dates, start, taxable=tax), cash_nav, window)})
            out["fixed_swaps"].append({"change": label, **_brief(run_fixed(
                "swap", table, start, [1.0 / count] * count + [0.0], taxable=tax), cash_nav, window)})
        out["for_reference"] = {}
        for label, extra in (("환노출 미국채를 더한 다섯 자산", "UST"), ("환헤지 미국채를 더한 다섯 자산", "USTH")):
            table, tax = pick([*ASSETS, extra])
            out["for_reference"][label] = _brief(run_trend("extra", table, dates, start, taxable=tax), cash_nav, window)
        out["for_reference"]["비용 두 배"] = _brief(
            run_trend("cost", prices, dates, start, taxable=taxable, cost=COST * 2), cash_nav, window)
    out["verdict"] = verdict(out)
    return out


def verdict(out):
    """docs/TREND_TRACK_20261222.md에 먼저 적어 둔 기준 그대로 판정한다."""
    s = out["strategies"]
    trend, fixed, average, pocket, kospi = (s[k] for k in ("trend", "fixed", "same_average", "pocket", "kospi200"))

    def common(row, varied, swapped):
        """추세 배분과 고정 비중에 똑같이 적용하는 1~6번."""
        def good(value, base, market):
            return value["mdd"] >= market["mdd"] / 2 and value["sharpe"] > max(base["sharpe"], market["sharpe"])

        wins = sum(1 for a, b in zip(row["subperiods"], pocket["subperiods"]) if "sharpe" in a and a["sharpe"] > b["sharpe"])
        checks = {
            "1. 전체 기간 최대 낙폭이 KODEX 200의 절반 이하다": row["mdd"] >= kospi["mdd"] / 2,
            "2. 전체 기간 샤프가 KODEX 200과 적립 계좌 규칙보다 높다": row["sharpe"] > max(kospi["sharpe"], pocket["sharpe"]),
            "3. 2026년 급락을 빼도 1·2번이 성립한다": bool(row["before_crash"]) and good(
                row["before_crash"], pocket["before_crash"], kospi["before_crash"]),
            "4. 네 구간 중 셋 이상에서 적립 계좌 규칙보다 샤프가 높다": wins >= 3,
        }
        if varied is not None:
            checks["5. 설정과 결정일을 바꿔도 적립 계좌 규칙보다 샤프가 높다"] = varied
            checks["6. 자산을 빼거나 바꿔도 낙폭은 KODEX 200의 절반 이하, 샤프는 적립 계좌 규칙보다 높다"] = all(
                r["mdd"] >= kospi["mdd"] / 2 and r["sharpe"] > pocket["sharpe"] for r in swapped)
        return checks

    full = "settings" in out
    varied = fixed_varied = None
    if full:
        share = sum(r["sharpe"] > pocket["sharpe"] for r in out["settings"]) / len(out["settings"])
        varied = share >= 0.90 and all(r["sharpe"] > pocket["sharpe"] for r in out["offsets"])
        fixed_varied = all(r["sharpe"] > pocket["sharpe"] for r in out["fixed_bands"])
    checks = {"trend": common(trend, varied, out.get("swaps")), "fixed": common(fixed, fixed_varied, out.get("fixed_swaps"))}
    checks["trend"]["7. 같은 평균 비중으로 계속 든 것보다 최대 낙폭이 5분의 1 이상 얕고, 샤프가 0.10 넘게 낮지 않다"] = (
        trend["mdd"] >= average["mdd"] * 0.8 and trend["sharpe"] >= average["sharpe"] - 0.10)
    return checks


def _table(out):
    rows = [f"기간 {out['start']} ~ {out['end']} (비용·세금 뺀 뒤)",
            f"{'':<20}{'연수익':>8}{'변동성':>8}{'샤프':>7}{'최대낙폭':>9}{'칼마':>7}{'최악의 해':>14}{'회전율':>8}"]
    for row in out["strategies"].values():
        year, value = row["worst_year"]
        rows.append(f"{row['name']:<20}{row['cagr']:>8.1%}{row['volatility']:>8.1%}{row['sharpe']:>7.2f}"
                    f"{row['mdd']:>9.1%}{row['calmar']:>7.2f}{value:>8.1%}({year}){row['turnover']:>7.0%}")
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", default=str(_ROOT / "data" / "research_prices" / "trend_20261222"))
    parser.add_argument("--quick", action="store_true", help="설정·결정일·자산 바꾸기 비교를 생략")
    parser.add_argument("--json", help="전체 결과를 저장할 파일")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    out = evaluate(*load(args.data_dir), quick=args.quick)
    print(_table(out))
    for key, checks in out["verdict"].items():
        print(f"\n[{out['strategies'][key]['name']}]")
        for text, passed in checks.items():
            print(f"  {'통과' if passed else '미달'}  {text}")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
