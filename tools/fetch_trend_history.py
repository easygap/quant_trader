#!/usr/bin/env python3
"""추세 배분 검증에 쓰는 장기 자료를 내려받아 만든다(tools/trend_allocation_backtest.py의 입력).

국내 상장 해외·금 ETF는 2020년 이후에야 나왔다. 그 전은 같은 자산을 원화로 바꾼 값으로 잇는다.

  KR    KOSPI 200 지수 + 연 1.5% 배당 → 2014-10-02부터 KODEX 200(분배금 반영)
  US    SPY × 원/달러 → 2020-08-07부터 TIGER 미국S&P500
  GOLD  금 선물 × 원/달러 → 2021-12-15부터 ACE KRX금현물
  KTB   국고채 10년 금리로 계산한 값 → 2011-10-20부터 KIWOOM 국고채10년
  CASH  3개월 금리로 쌓은 이자(CD 금리 ETF 대신)
  DEV·UST·USTH  비교용: 미국 밖 선진국 주식, 미국채 7~10년(환노출·환헤지)

해외 자산은 한국 장 마감 때 알 수 있던 값만 쓴다(전날 미국 종가 × 전날 환율).
2011년 10월 전 국고채는 월평균 금리로 만들어 실제보다 매끄럽다. 그 구간의 국고채 추세는
실제보다 잘 맞는 것처럼 보일 수 있다.

실행: python tools/fetch_trend_history.py --out data/research_prices/trend_20261222
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

BEGIN = "2003-12-01"
OECD = ("https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_FINMARK,4.0/{area}.M.{measure}.PA....."
        "?startPeriod=2003-01&dimensionAtObservation=AllDimensions&format=csvfile")
YAHOO = {"SPY": "Adj Close", "EFA": "Adj Close", "IEF": "Adj Close", "GC=F": "Close", "KRW=X": "Close",
         "148070.KS": "Adj Close"}
NAVER = ("069500", "360750", "411060", "148070", "305080")
RATES = {"KR10Y": ("KOR", "IRLT"), "KR3M": ("KOR", "IR3TIB"), "US3M": ("USA", "IR3TIB")}
KR_DIVIDEND = 0.015
KTB_DURATION = 8.0


def _yahoo(symbol: str, column: str, end: str) -> pd.Series:
    from core.tls_paths import ensure_curl_ca_bundle
    ensure_curl_ca_bundle()
    import yfinance as yf

    frame = yf.Ticker(symbol).history(start=BEGIN, end=end, auto_adjust=False)
    series = frame[column].astype(float)
    series.index = series.index.tz_localize(None).normalize()
    return series


def _naver(symbol: str, end: str) -> pd.Series:
    """네이버 일봉. 분배금을 반영해 과거 가격을 고친 값이다."""
    from core.http_session import reuse_fdr_connections
    reuse_fdr_connections()
    import FinanceDataReader as fdr

    return fdr.DataReader(symbol, "2003-01-01", end)["Close"].astype(float)


def _index(end: str) -> pd.Series:
    import FinanceDataReader as fdr

    return fdr.DataReader("KS200", "2003-01-01", end)["Close"].astype(float)


def _rate(area: str, measure: str) -> pd.Series:
    """OECD 월별 금리(%). 월평균이라 그달 말일의 값으로 둔다."""
    from core.http_session import session

    response = session().get(OECD.format(area=area, measure=measure), timeout=60,
                             headers={"Accept": "application/vnd.sdmx.data+csv"})
    response.raise_for_status()
    frame = pd.read_csv(io.StringIO(response.text))
    index = pd.to_datetime(frame["TIME_PERIOD"].astype(str)) + pd.offsets.MonthEnd(0)
    return pd.Series(frame["OBS_VALUE"].astype(float).to_numpy(), index=index).sort_index()


def _clean(series: pd.Series) -> pd.Series:
    series = series[series > 0].dropna().sort_index()
    return series[~series.index.duplicated(keep="last")]


def clean_fx(fx: pd.Series) -> pd.Series:
    """하루만 튄 오류값을 뺀다. 앞뒤 값과는 6% 넘게 다른데 앞뒤 값끼리는 3% 안에 있는 날이다."""
    fx = _clean(fx)
    before, after = fx.shift(1), fx.shift(-1)
    spike = ((fx / before - 1).abs() > 0.06) & ((fx / after - 1).abs() > 0.06) & ((after / before - 1).abs() < 0.03)
    return fx[~spike]


def build(parts: dict[str, pd.Series]) -> pd.DataFrame:
    """받은 자료를 한국 거래일로 맞춘 원화 총수익 지수로 만든다. 네트워크를 쓰지 않는다."""
    index = _clean(parts["KS200"])
    calendar = index.index[index.index >= BEGIN]
    fx = clean_fx(parts["KRW=X"])
    days = pd.Series(calendar, index=calendar).diff().dt.days.fillna(0)

    def on_calendar(series):
        return series.reindex(series.index.union(calendar)).ffill().reindex(calendar)

    def in_won(dollars):
        """전날까지 알려진 달러 가격 × 전날까지 알려진 환율."""
        joined = pd.concat([_clean(dollars).rename("price"), fx.rename("fx")], axis=1, sort=True).ffill().dropna()
        value = joined["price"] * joined["fx"]
        value.index = value.index + pd.Timedelta(days=1)
        return on_calendar(value)

    def accrue(rate):
        """전날 금리로 하루치 이자를 쌓는다."""
        daily = on_calendar(rate).bfill() / 100
        return (1 + daily.shift(1).fillna(daily.iloc[0]) * days / 365).cumprod()

    def splice(proxy, real):
        """실제 ETF가 상장된 날부터는 ETF 값을 쓴다."""
        real = on_calendar(_clean(real))
        first = real.first_valid_index()
        return pd.concat([proxy[proxy.index < first] / proxy.loc[first] * real.loc[first], real[real.index >= first]])

    ten_year = _clean(parts["KR10Y"])
    yields = ten_year.reindex(ten_year.index.union(calendar)).interpolate("time").reindex(calendar) / 100
    move = yields.diff().fillna(0)
    bond = (1 + yields.shift(1) * days / 365 - KTB_DURATION * move + 0.5 * 75 * move**2).fillna(1).cumprod()
    years = (calendar - calendar[0]).days / 365.25

    treasury = _clean(parts["IEF"])
    treasury.index = treasury.index + pd.Timedelta(days=1)
    hedge = accrue(parts["KR3M"]) / accrue(parts["US3M"])      # 환헤지는 두 나라 금리 차이만큼 더하거나 뺀다
    frame = pd.DataFrame({
        "KR": splice(on_calendar(index) * (1 + KR_DIVIDEND) ** years, parts["069500"]),
        "US": splice(in_won(parts["SPY"]), parts["360750"]),
        "GOLD": splice(in_won(parts["GC=F"]), parts["411060"]),
        "KTB": splice(splice(bond, parts["148070.KS"]), parts["148070"]),
        "CASH": accrue(parts["KR3M"]),
        "DEV": in_won(parts["EFA"]),
        "UST": splice(in_won(parts["IEF"]), parts["305080"]),
        "USTH": on_calendar(treasury) * hedge,
    })
    return frame[frame.notna().all(axis=1)]


def check(frame: pd.DataFrame, index: pd.Series) -> list[str]:
    """자료가 비거나 멈춘 구간을 찾는다. 2007~2009년이 통째로 빠진 야후 KODEX 200 같은 경우를 막는다."""
    problems = []
    index = _clean(index).reindex(frame.index)
    for name in frame.columns.drop("CASH"):
        still = (frame[name].pct_change().fillna(1) == 0).astype(int)
        longest = int(still.groupby((still == 0).cumsum()).sum().max())
        if longest > 10:
            problems.append(f"{name}: {longest}거래일 동안 값이 그대로다")
    for year, rows in frame["KR"].pct_change().groupby(frame.index.year):
        if len(rows) > 60 and rows.corr(index.pct_change().loc[rows.index]) < 0.9:
            problems.append(f"KR: {year}년에 KOSPI 200과 따로 움직인다")
    for name in frame.columns:
        big = frame[name].pct_change().abs().max()
        if big > 0.30:
            problems.append(f"{name}: 하루에 {big:.0%} 움직인 날이 있다")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(_ROOT / "data" / "research_prices" / "trend_20261222"))
    parser.add_argument("--end", default=datetime.now().strftime("%Y-%m-%d"), help="이 날짜 전날까지만 받는다")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    last = (pd.Timestamp(args.end) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    jobs = {s: (_yahoo, s, c, args.end) for s, c in YAHOO.items()}
    jobs |= {s: (_naver, s, last) for s in NAVER}
    jobs |= {k: (_rate, *v) for k, v in RATES.items()} | {"KS200": (_index, last)}
    with ThreadPoolExecutor(max_workers=6) as pool:
        waiting = {name: pool.submit(*job) for name, job in jobs.items()}
        parts = {name: job.result() for name, job in waiting.items()}
    frame = build(parts)
    problems = check(frame, parts["KS200"])
    for line in problems:
        print("확인 필요:", line)
    if problems:
        return 1
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    frame.to_csv(out / "krw_assets.csv")
    _clean(parts["KS200"]).rename("Close").to_csv(out / "KS200.csv")
    digest = {f: hashlib.sha256((out / f).read_bytes()).hexdigest() for f in ("krw_assets.csv", "KS200.csv")}
    (out / "SOURCES.json").write_text(json.dumps(
        {"downloaded_at": datetime.now().astimezone().isoformat(timespec="seconds"), "sha256": digest,
         "from": str(frame.index[0].date()), "to": str(frame.index[-1].date()), "rows": len(frame),
         "sources": {"yahoo": list(YAHOO), "naver": list(NAVER), "oecd": list(RATES), "fdr": ["KS200"]}},
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{frame.index[0].date()} ~ {frame.index[-1].date()} {len(frame)}일, 저장 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
