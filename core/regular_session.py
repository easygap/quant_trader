"""개별 종목 일봉을 정규장(09:00~15:30) 기준으로 맞춘다.

2026-09-14부터 거래소가 저녁 거래(16~20시)를 열면서, 네이버 일봉의 종가·고가·저가·거래량에는
저녁 거래가 함께 들어온다(FinanceDataReader도 같은 자료다). 저녁에 거래되지 않는 ETF나 정규장
종가로 만드는 지수와 비교하면 그만큼 어긋난다. 2026-12-21 현대차는 정규장 종가가 314,000원인데
일봉 종가는 320,000원이었고, 대형주 계좌의 종가 평가는 46일 중 45일이 어긋나 있었다.

정규장 봉은 다음 금융 일별 시세에서 가져온다. 12월 22일 비교에서 10개 종목의 종가가 야후의
정규장 종가와 모두 같았다. 두 자료의 시가가 같은 날만 바꾼다. 액면분할이나 분배금으로 값이
조정된 날은 시가부터 달라서 그대로 남는다.

일별 시세의 오늘 줄은 저녁 거래가 끝나야 확정된다. 그래서 오늘 종가는 현재가 자료에 따로 적힌
정규장 가격으로 정하고, 그 값이 없으면 확인하지 못한 날로 남긴다.
"""
from __future__ import annotations

import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
from loguru import logger

from core.http_session import session
from core.krx_session import krx_session_hours

AFTER_MARKET_SINCE = date(2026, 9, 14)
DAYS_URL = "https://finance.daum.net/api/quote/A{symbol}/days"
QUOTE_URL = "https://finance.daum.net/api/quotes/A{symbol}"
ROWS_PER_PAGE = 100
MAX_PAGES = 12
TIMEOUT = 10
MAX_FAILURES = 2                # 이만큼 잇달아 실패하면
RETRY_AFTER = 300               # 이만큼(초) 쉬었다가 다시 묻는다
FIELDS = {"open": "openingPrice", "high": "highPrice", "low": "lowPrice",
          "close": "tradePrice", "volume": "accTradeVolume"}

_failures = 0
_failed_at = 0.0                # 마지막으로 실패한 때(time.monotonic)


def _read(url: str, symbol: str, **params) -> dict:
    response = session().get(
        url.format(symbol=symbol), params=params, timeout=TIMEOUT,
        headers={"User-Agent": "Mozilla/5.0", "Referer": f"https://finance.daum.net/quotes/A{symbol}"},
    )
    response.raise_for_status()
    return response.json()


def fetch_regular_bars(symbol: str, since: date) -> dict[date, dict[str, float]]:
    """since부터 최근까지의 정규장 봉. 최근 날짜부터 한 쪽씩 읽는다."""
    bars: dict[date, dict[str, float]] = {}
    for page in range(1, MAX_PAGES + 1):
        rows = _read(DAYS_URL, symbol, symbolCode=f"A{symbol}", page=page, perPage=ROWS_PER_PAGE)["data"]
        for row in rows:
            bars[date.fromisoformat(row["date"][:10])] = {name: float(row[key]) for name, key in FIELDS.items()}
        if len(rows) < ROWS_PER_PAGE or min(bars) <= since:
            break
    return bars


def fetch_regular_price(symbol: str, day: date) -> float:
    """현재가 자료에 따로 적힌 그날의 정규장 가격. 없거나 다른 날의 값이면 0."""
    quote = _read(QUOTE_URL, symbol, summary="false", changeStatistics="true")
    return float(quote.get("regularTradePrice") or 0) if quote.get("date") == day.isoformat() else 0.0


def last_finished_session(now: datetime) -> date:
    """정규장이 끝난 것으로 볼 수 있는 마지막 날짜. 오늘은 저녁 거래가 시작되는 16시부터 넣는다."""
    today = now.date()
    return today if now >= krx_session_hours(now).confirmed_at else date.fromordinal(today.toordinal() - 1)


def to_regular_session(symbol: str, frame: pd.DataFrame, now: datetime | None = None) -> tuple[pd.DataFrame, set[date]]:
    """저녁 거래가 섞였을 수 있는 봉을 정규장 봉으로 바꾼다. 반환: (일봉, 정규장으로 확인하지 못한 날)."""
    global _failures, _failed_at
    now = now or datetime.now(ZoneInfo("Asia/Seoul"))
    days, today = [stamp.date() for stamp in frame.index], now.date()
    last = last_finished_session(now)
    suspect = {day for day in days if AFTER_MARKET_SINCE <= day <= last}
    if not suspect:
        return frame, set()
    if _failures >= MAX_FAILURES and time.monotonic() - _failed_at < RETRY_AFTER:
        return frame, suspect
    try:
        bars = fetch_regular_bars(symbol, min(suspect))
    except Exception as exc:                                  # 확인용 자료가 없다고 시세 조회까지 막지는 않는다
        _failures, _failed_at = _failures + 1, time.monotonic()
        logger.warning("종목 {} 정규장 봉 조회 실패({}) — 저녁 거래가 섞인 값을 그대로 쓴다", symbol, type(exc).__name__)
        return frame, suspect
    _failures = 0
    if today in suspect and today in bars:
        try:
            close = fetch_regular_price(symbol, today)
        except Exception as exc:
            logger.warning("종목 {} 오늘 정규장 가격 조회 실패({})", symbol, type(exc).__name__)
            close = 0.0
        bars = {**bars, today: {**bars[today], "close": close}}
    fixed, unverified = frame.copy(), set()
    columns = {str(name).lower(): name for name in fixed.columns if str(name).lower() in FIELDS}
    fixed[list(columns.values())] = fixed[list(columns.values())].astype(float)
    for position, day in enumerate(days):
        if day not in suspect:
            continue
        bar = bars.get(day)
        if bar is None or not bar["close"] > 0 or abs(bar["open"] - float(frame[columns["open"]].iloc[position])) > 1e-6:
            unverified.add(day)
            continue
        for name, column in columns.items():
            fixed.iloc[position, fixed.columns.get_loc(column)] = bar[name]
    return fixed, unverified
