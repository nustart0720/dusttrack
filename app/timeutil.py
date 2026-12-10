"""UTC time helpers. A data hour is written as ``2026-12-09T14:00Z``."""

from __future__ import annotations

import datetime as dt

UTC = dt.timezone.utc
HOUR = "%Y-%m-%dT%H:00Z"


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(stamp: str) -> dt.datetime:
    """Read what ``iso`` wrote."""
    return dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def hour_floor(moment: dt.datetime) -> dt.datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def hour_key(moment: dt.datetime) -> str:
    return hour_floor(moment).strftime(HOUR)


def parse_hour(key: str) -> dt.datetime:
    return dt.datetime.strptime(key, HOUR).replace(tzinfo=UTC)


def shift_hours(key: str, hours: int) -> str:
    return hour_key(parse_hour(key) + dt.timedelta(hours=hours))


def to_num(key: str) -> int:
    """The hour as the database keeps it: whole hours since the epoch."""
    return int(parse_hour(key).timestamp()) // 3600


def to_key(num: int) -> str:
    return hour_key(dt.datetime.fromtimestamp(num * 3600, UTC))


def epoch(moment: dt.datetime) -> int:
    """Seconds since the epoch, as the database keeps moments."""
    return int(moment.timestamp())


def from_epoch(seconds: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(seconds, UTC)


def parse_source_time(text) -> dt.datetime | None:
    """Read the station site's timestamps, e.g. ``2026-12-09 14:51:00`` or ``2026-12-06T15:00``. They are UTC."""
    if not text:
        return None
    text = str(text).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None
