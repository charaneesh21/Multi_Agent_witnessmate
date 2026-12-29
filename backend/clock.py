"""backend/clock.py
The one place that decides what "today" means.

Timestamps are stored in UTC, but a working day belongs to the company's time
zone (company.timezone in the YAML template). 8pm in New York is already
tomorrow in UTC, so comparing plain dates gives wrong answers in the evening.
Instead we turn a local day into a UTC start and end, and compare with those.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import yaml

from config.settings import get_settings


@dataclass(frozen=True)
class DayRange:
    day: date   # the local calendar day
    start: str  # first moment of that day, in UTC (included)
    end: str    # first moment of the NEXT day, in UTC (not included)


def utc_now() -> datetime:
    """Current UTC time without tzinfo, which is how the database stores it."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


@lru_cache
def _company_timezone() -> ZoneInfo:
    with open(get_settings().active_template_path, encoding="utf-8") as fh:
        company = yaml.safe_load(fh).get("company", {})
    return ZoneInfo(company.get("timezone", "UTC"))


def local_day(moment: datetime) -> date:
    """The company's calendar day at this UTC moment."""
    return moment.replace(tzinfo=timezone.utc).astimezone(_company_timezone()).date()


def local_time(moment: datetime) -> str:
    """A UTC moment in the company's time zone, like "Dec 28, 7:05 PM"."""
    local = moment.replace(tzinfo=timezone.utc).astimezone(_company_timezone())
    return f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M %p}"


def day_range(day: date | None = None) -> DayRange:
    """UTC start and end of a local day (default: today).

    Use in SQL as: datetime(column) >= :start AND datetime(column) < :end
    """
    tz = _company_timezone()
    if day is None:
        day = local_day(utc_now())

    def midnight_in_utc(d: date) -> str:
        local = datetime.combine(d, time.min, tzinfo=tz)
        # Same format SQLite's datetime() returns, so text comparison works
        return local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Two midnights (not "+24 hours") so 23h and 25h clock-change days are right
    return DayRange(day, midnight_in_utc(day), midnight_in_utc(day + timedelta(days=1)))
