"""한국 주식·ETF의 정규장 시각과 일봉을 종가로 확인할 수 있는 시각."""
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo


class SessionHours(NamedTuple):
    open_at: datetime
    close_at: datetime

    @property
    def confirmed_at(self) -> datetime:
        return self.close_at + timedelta(minutes=30)


# 개장이나 마감 시각이 다른 날. 거래소가 공지한 날짜에만 적용한다.
_SPECIAL_SESSIONS = {
    # 수능일. https://kind.krx.co.kr/external/2026/11/05/000141/20261105000216/99303.htm
    date(2026, 11, 19): (time(10), time(16, 30)),
    # 새해 첫 거래일은 개장식 때문에 한 시간 늦게 열고 평소대로 닫는다(거래소 2026-12-17 안내).
    date(2027, 1, 4): (time(10), time(15, 30)),
}


def read_krx_holidays(path: Path = Path(__file__).resolve().parents[1] / "config" / "holidays.yaml") -> set[str]:
    """저장된 휴장일만 읽는다. 조회 중에 달력을 갱신하지 않는다."""
    import yaml
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("invalid trading holiday calendar")
    values = data.get("holidays", data.get("dates", []))
    if not isinstance(values, list) or not values:
        raise ValueError("trading holiday calendar is missing")
    return {str(day)[:10] for day in values}


def previous_krx_session(day: date, holidays: set[str]) -> date:
    previous = day - timedelta(days=1)
    while previous.weekday() >= 5 or previous.isoformat() in holidays:
        previous -= timedelta(days=1)
    return previous


def krx_session_hours(at: datetime, *, regular_open: time = time(9),
                      regular_close: time = time(15, 30)) -> SessionHours:
    """시간대 없는 원장 시각은 한국 시각으로 취급한다."""
    local = at.astimezone(ZoneInfo("Asia/Seoul")) if at.tzinfo else at
    day = local.date()
    opening, closing = _SPECIAL_SESSIONS.get(day, (regular_open, regular_close))
    return SessionHours(datetime.combine(day, opening, local.tzinfo),
                        datetime.combine(day, closing, local.tzinfo))
