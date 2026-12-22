"""SQLite storage.

All timestamps are UTC. To keep a year of the whole country small on disk,
hours are kept as whole hours since the epoch and values as tenths of a unit.

A series is one kind of value of one place: PM2.5, AQI by the US standard, AQI
by the Chinese standard, PM10. A pollutant's concentration does not depend on
the AQI standard, so only the two AQI series carry one.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from array import array
from contextlib import contextmanager
from typing import Iterable, Sequence

from .config import (
    DATA_DIR, DB_PATH, EMPTY_RETRY_HOURS, HISTORY_GAIN_HOURS, HISTORY_MIN_GAP_HOURS, HISTORY_PATIENCE, SERIES,
)
from .timeutil import UTC, epoch, hour_key, parse_hour, to_num

SCHEMA_VERSION = 7
SERIES_INDEX = {key: number for number, key in enumerate(SERIES)}
MISSING = -32768  # how a frame marks a point without a value at an hour
SCALE = 10  # frame values are in tenths of a unit
FEED, HISTORY = 0, 1  # where a reading came from

SCHEMA = """
CREATE TABLE IF NOT EXISTS places (
    place_id    TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    type        TEXT NOT NULL,
    level       TEXT NOT NULL,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    parent_id   TEXT,
    parent_name TEXT,
    url_key     TEXT,
    crowdsource INTEGER NOT NULL DEFAULT 0,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS places_parent ON places (parent_id);

-- place_id, hour and value of a series. The key is in the order the rows are
-- written and read back: one series over a range of hours. An hour is named by
-- where it begins, from the real-time feed and from the history alike; the
-- publisher's history names it by where it ends, which is taken off when a
-- history is read.
CREATE TABLE IF NOT EXISTS readings (
    series   INTEGER NOT NULL,
    hour     INTEGER NOT NULL,
    place_id TEXT NOT NULL,
    value    INTEGER NOT NULL,
    source   INTEGER NOT NULL,
    PRIMARY KEY (series, hour, place_id)
) WITHOUT ROWID;

-- What the real-time feed said, exactly as it said it. A history read later
-- replaces the same hours in ``readings``; keeping the first version lets a
-- check compare the two, hour by hour.
CREATE TABLE IF NOT EXISTS snapshot_log (
    series   INTEGER NOT NULL,
    hour     INTEGER NOT NULL,
    place_id TEXT NOT NULL,
    value    INTEGER NOT NULL,
    PRIMARY KEY (series, hour, place_id)
) WITHOUT ROWID;

-- The newest readings seen for each place. A place has published a new hour
-- when what the feed returns differs from this. A place seen for the first
-- time is remembered with an empty hour: nothing of it is filed until the
-- next look shows that it has moved on.
CREATE TABLE IF NOT EXISTS observed (
    place_id   TEXT PRIMARY KEY,
    data_hour  TEXT NOT NULL,
    readings   TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id             INTEGER PRIMARY KEY,
    data_hour      TEXT NOT NULL,
    reference_time TEXT,
    fetched_at     TEXT NOT NULL,
    places         INTEGER NOT NULL,
    changed        INTEGER NOT NULL,
    unchanged      INTEGER NOT NULL
);

-- How far each series has been collected. ``through`` is the newest hour up
-- to which every hour is accounted for: nothing at or before it is asked for
-- again; a hole after it is what a history read fills. ``given`` is the
-- newest hour the history itself gave: once the history has moved six hours
-- past it, the series is read again, whatever ``through`` says, so that the
-- history can stand over the real-time hours filed since.
CREATE TABLE IF NOT EXISTS progress (
    place_id TEXT NOT NULL,
    series   INTEGER NOT NULL,
    through  INTEGER,
    fetched  INTEGER NOT NULL,
    misses   INTEGER NOT NULL DEFAULT 0,
    given    INTEGER,
    PRIMARY KEY (place_id, series)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS progress_through ON progress (series, through);

CREATE TABLE IF NOT EXISTS wind (
    hour      INTEGER NOT NULL,
    lat       REAL NOT NULL,
    lon       REAL NOT NULL,
    speed10   REAL,
    dir10     REAL,
    speed100  REAL,
    dir100    REAL,
    PRIMARY KEY (hour, lat, lon)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS city_daily (
    city_id TEXT NOT NULL,
    day     INTEGER NOT NULL,  -- UTC 日期，如 20261211
    series  INTEGER NOT NULL,
    value   REAL NOT NULL,     -- 当日实测均值（该城市成员场点整点读数的平均）
    points  INTEGER NOT NULL,  -- 参与平均的（场点，整点）读数条数
    src     INTEGER NOT NULL,  -- 0=由我们的小时读数算出, 1=来源方的日均历史
    PRIMARY KEY (city_id, day, series)
) WITHOUT ROWID;
"""

PLACE_COLS = (
    "place_id", "name", "type", "level", "lat", "lon", "parent_id", "parent_name",
    "url_key", "crowdsource", "first_seen", "last_seen",
)

LEVELS = {
    "country": "country",
    "continent": "country",
    "locality": "city",
    "station": "station",
}


def level_of(place_type: str | None) -> str:
    if not place_type:
        return "other"
    if place_type.startswith("administrative_area_level_"):
        return "province" if place_type == "administrative_area_level_1" else "city"
    if place_type.startswith("sublocality"):
        return "district"
    return LEVELS.get(place_type, "other")


def tenths(value: float) -> int:
    return max(-32000, min(32000, round(value * 10)))


def init() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 3, 4, 5, 6, SCHEMA_VERSION):
            raise RuntimeError(
                f"{DB_PATH} was written by schema version {version}, this version expects {SCHEMA_VERSION}. "
                "Move the file aside and let the collector fill a new one."
            )
        if version == 3:
            # The tables whose layout changes are set aside; the rest stay as they are.
            for name in ("readings", "snapshot_log", "wind"):
                con.execute(f"ALTER TABLE {name} RENAME TO old_{name}")
        # One statement at a time, so that a move from an older layout stays one transaction.
        sql = "\n".join(line for line in SCHEMA.splitlines() if not line.lstrip().startswith("--"))
        for statement in sql.split(";"):
            if statement.strip():
                con.execute(statement)
        if version == 3:
            _from_v3(con)
        if version in (3, 4):  # neither wrote down what the history had given each series
            if version == 4:
                con.execute("ALTER TABLE progress ADD COLUMN given INTEGER")
            _learn_what_the_history_gave(con)
        if version == 5:
            _from_v5(con)
        if version == 6:
            _from_v6(con)
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    if version == 3:
        with connect() as con:  # the pages the old tables left are given back to the file system
            con.execute("VACUUM")


def _learn_what_the_history_gave(con) -> None:
    """The readings that came from the history tell what it had given each series."""
    con.execute(f"CREATE TEMP TABLE given AS SELECT place_id, series, MAX(hour) AS hour FROM readings WHERE source = {int(HISTORY)} GROUP BY place_id, series")
    con.execute(
        """UPDATE progress SET given = (SELECT hour FROM given WHERE given.place_id = progress.place_id AND given.series = progress.series)"""
    )
    con.execute("DROP TABLE given")


def _from_v3(con) -> None:
    """Schema 3 kept hours as text and one row of source and fetch time per
    reading. What its history checks knew becomes the watermarks: a series is
    complete through the newest hour its history had and the hours without a
    gap that follow it."""
    series = "CASE kind WHEN 'pm25' THEN 0 WHEN 'pm10' THEN 3 ELSE CASE standard WHEN 'aqi_us' THEN 1 ELSE 2 END END"
    hour = "CAST(strftime('%s', substr(data_hour, 1, 19)) AS INTEGER) / 3600"
    con.execute(
        f"""INSERT OR REPLACE INTO readings (series, hour, place_id, value, source)
            SELECT {series}, {hour}, place_id, CAST(ROUND(value * 10) AS INTEGER),
                   CASE source WHEN 'history' THEN 1 ELSE 0 END
            FROM old_readings WHERE value IS NOT NULL"""
    )
    con.execute(
        f"""INSERT OR REPLACE INTO snapshot_log (series, hour, place_id, value)
            SELECT {series}, {hour}, place_id, CAST(ROUND(value * 10) AS INTEGER)
            FROM old_snapshot_log WHERE value IS NOT NULL"""
    )
    for name in ("readings", "snapshot_log", "wind"):
        con.execute(f"DROP TABLE old_{name}")
    newest = {
        (place_id, series_number): hour
        for place_id, series_number, hour in con.execute(
            "SELECT place_id, series, MAX(hour) FROM readings WHERE source = ? GROUP BY place_id, series", (HISTORY,)
        )
    }
    rows = []
    for place_id, kind, standard, fetched_at in con.execute(
        "SELECT place_id, kind, standard, fetched_at FROM history_checks"
    ).fetchall():
        series_number = SERIES_INDEX.get(standard if kind == "aqi" else kind)
        if series_number is None:
            continue
        try:
            fetched = epoch(dt.datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC))
        except (TypeError, ValueError):
            fetched = 0
        rows.append((place_id, series_number, run_forward(con, place_id, series_number, newest.get((place_id, series_number))), fetched))
    con.executemany("INSERT OR REPLACE INTO progress (place_id, series, through, fetched) VALUES (?, ?, ?, ?)", rows)
    con.execute("DROP TABLE history_checks")
    con.execute("DELETE FROM settings WHERE key = 'backfilled_at'")


def _from_v5(con) -> None:
    """Schema 5 worked a city's daily average out over the UTC day, took every
    node of city level for a city (a county's townships among them), and kept
    such rows for days whose readings are gone since. The day is China's
    calendar day now and the cities are the ranking's rule. The rows of days
    that can no longer be worked out again are handed to the source: they are
    kept as what the source's daily history stands for, until the history is
    read again from the start and gives its own value for that day — so no day
    goes blank in between. The rows of places that are not a city are dropped."""
    oldest = con.execute("SELECT MIN(hour) FROM readings").fetchone()[0]
    if oldest is None:
        con.execute("UPDATE city_daily SET src = ?, points = 0 WHERE src = ?", (CITY_DAILY_SOURCE, CITY_DAILY_OURS))
    else:
        first_full = -(-(oldest + LOCAL_OFFSET_HOURS) // 24)  # the earliest day whose every hour is still in the readings
        stamp = int(dt.datetime.fromtimestamp(first_full * 24 * 3600, UTC).strftime("%Y%m%d"))
        con.execute("UPDATE city_daily SET src = ?, points = 0 WHERE src = ? AND day < ?", (CITY_DAILY_SOURCE, CITY_DAILY_OURS, stamp))
    cities = sorted(city_members(con))
    if cities:
        con.execute(f"DELETE FROM city_daily WHERE city_id NOT IN ({','.join('?' * len(cities))})", cities)
    else:
        con.execute("DELETE FROM city_daily")
    con.execute("DELETE FROM settings WHERE key IN ('daily_history_done', 'daily_history_failed', 'daily_history_cursor')")


def _from_v6(con) -> None:
    """Schema 6 kept an hour of the publisher's history under the hour it is
    named by, which is where the hour ends: the hour from 14:00 to 15:00 as
    15:00. The real-time readings were kept by the hour they are about, so one
    and the same reading was an hour apart in the two, and what the history
    replaced a real-time hour with was the hour before it. Every hour of the
    history moves to the hour it is about, and so do the watermarks (one lower
    than the readings may reach: the next history read of a series sets it
    right) and what the history gave."""
    con.execute(f"CREATE TEMP TABLE moved AS SELECT series, hour - 1 AS hour, place_id, value FROM readings WHERE source = {int(HISTORY)}")
    con.execute(f"DELETE FROM readings WHERE source = {int(HISTORY)}")
    con.execute(f"INSERT OR REPLACE INTO readings (series, hour, place_id, value, source) SELECT series, hour, place_id, value, {int(HISTORY)} FROM moved")
    con.execute("DROP TABLE moved")
    con.execute("UPDATE progress SET through = through - 1 WHERE through IS NOT NULL")
    con.execute("UPDATE progress SET given = given - 1 WHERE given IS NOT NULL")
    con.execute("UPDATE settings SET value = CAST(CAST(value AS INTEGER) - 1 AS TEXT) WHERE key = 'history_reach'")


@contextmanager
def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=30000")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def hour_range(start: str, end: str) -> list[str]:
    """Every hour from ``start`` to ``end``, both included."""
    hours = []
    moment, stop = parse_hour(start), parse_hour(end)
    while moment <= stop:
        hours.append(hour_key(moment))
        moment += dt.timedelta(hours=1)
    return hours


# -- places ---------------------------------------------------------------

def upsert_places(con, places: Sequence[dict]) -> None:
    con.executemany(
        """INSERT INTO places ({cols}) VALUES ({marks})
           ON CONFLICT(place_id) DO UPDATE SET
             name = excluded.name, type = excluded.type, level = excluded.level,
             lat = excluded.lat, lon = excluded.lon, parent_id = excluded.parent_id,
             parent_name = excluded.parent_name, url_key = excluded.url_key,
             crowdsource = excluded.crowdsource, last_seen = excluded.last_seen""".format(
            cols=", ".join(PLACE_COLS), marks=", ".join("?" * len(PLACE_COLS))
        ),
        [tuple(place[col] for col in PLACE_COLS) for place in places],
    )


def parents(con) -> set[str]:
    """Places that others name as their parent. Only the finest point of an
    area, the one that is nobody's parent, is collected as a series."""
    return {row[0] for row in con.execute("SELECT parent_id FROM places WHERE parent_id IS NOT NULL")}


def places(con) -> list[dict]:
    """The places in China, each with whether it is a field point."""
    rows = con.execute("SELECT * FROM places ORDER BY level DESC, place_id").fetchall()
    known = parents(con)
    national = national_ids(con)
    return [dict(row) | {"field": row["place_id"] not in known} for row in rows if row["place_id"] in national]


NATIONAL_KEYS = ("china/", "taiwan/", "hong-kong/", "macau/")
NATIONAL_NAMES = ("中国", "台湾", "香港", "澳门")


def national_ids(con) -> set[str]:
    """Places in China. The map answers for a rectangle also list the places of
    the countries around it. A place is in China when a place on the way up
    from it carries one of the Chinese keys, or is one of the four by name:
    the nodes of Taiwan, Hong Kong and Macau carry no key."""
    by_id = {row["place_id"]: row for row in con.execute("SELECT place_id, name, url_key, parent_id FROM places")}
    out = set()
    for place_id in by_id:
        node, walked = by_id[place_id], set()
        while True:
            if (node["url_key"] or "").startswith(NATIONAL_KEYS) or node["name"] in NATIONAL_NAMES:
                out.add(place_id)
                break
            parent = node["parent_id"]
            if parent not in by_id or parent in walked:
                break  # the top of what is known, or a loop
            walked.add(node["place_id"])
            node = by_id[parent]
    return out


def field_point_ids(con) -> list[str]:
    """The places that are collected as series: in China, and nobody's parent."""
    known = parents(con)
    return sorted(place_id for place_id in national_ids(con) if place_id not in known)


def forget_places(con, place_ids: Sequence[str]) -> None:
    """Drop what was kept of places that are no longer collected: an average
    that finer places have appeared under since, or a place outside China."""
    if not place_ids:
        return
    marks = ", ".join("?" * len(place_ids))
    for table in ("observed", "progress"):
        con.execute(f"DELETE FROM {table} WHERE place_id IN ({marks})", tuple(place_ids))


def drop_places_outside_china(con) -> int:
    """Forget the places outside China that the last look heard of; returns
    how many there were."""
    outside = [row[0] for row in con.execute("SELECT place_id FROM places") if row[0] not in national_ids(con)]
    for start in range(0, len(outside), 500):
        batch = outside[start:start + 500]
        con.execute(
            "DELETE FROM places WHERE place_id IN ({})".format(", ".join("?" * len(batch))), tuple(batch)
        )
    return len(outside)


# -- readings -------------------------------------------------------------

def latest_hour(con) -> str | None:
    """The newest hour that a fair share of the places have a reading for. In
    the first minutes of an hour only a few have published, which is no
    picture yet: the page keeps showing the hour before until more arrive."""
    newest = con.execute("SELECT MAX(hour) FROM readings WHERE series = 0").fetchone()[0]
    if newest is None:
        return None
    needed = max(1, len(field_point_ids(con)) // 5)
    hours = con.execute(
        "SELECT hour, COUNT(*) FROM readings WHERE series = 0 AND hour >= ? GROUP BY hour ORDER BY hour DESC",
        (newest - 48,),
    )
    for hour, count in hours:
        if count >= needed:
            return _key(hour)
    return _key(newest)


def missing_hours(con, start: str, end: str) -> list[str]:
    """Hours between two hours that have no reading at all."""
    have = {row[0] for row in con.execute(
        "SELECT DISTINCT hour FROM readings WHERE series = 0 AND hour >= ? AND hour <= ?",
        (to_num(start), to_num(end)),
    )}
    if not have:
        return []
    out = []
    for hour in range(min(have), max(have) + 1):
        if hour not in have:
            out.append(hour_key(dt.datetime.fromtimestamp(hour * 3600, UTC)))
    return out


def record_look(con, readings, log, observed, meta: dict) -> None:
    """File what one look of the real-time feed showed: the readings of the
    places that have published since the last look, the same again as what the
    feed said, and what every place showed last."""
    con.executemany("INSERT OR REPLACE INTO readings VALUES (?, ?, ?, ?, ?)", readings)
    con.executemany("INSERT OR REPLACE INTO snapshot_log VALUES (?, ?, ?, ?)", log)
    con.executemany("INSERT OR REPLACE INTO observed VALUES (?, ?, ?, ?)", observed)
    con.execute(
        """INSERT INTO snapshots (data_hour, reference_time, fetched_at, places, changed, unchanged)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            meta["data_hour"], meta["reference_time"], meta["fetched_at"],
            meta["places"], meta["changed"], meta["unchanged"],
        ),
    )


def last_look(con, label: str) -> tuple[int, int] | None:
    """How many places the newest look filed under ``label`` saw, and how many
    of them it filed; None when no look did."""
    row = con.execute("SELECT places, changed FROM snapshots WHERE data_hour = ? ORDER BY id DESC LIMIT 1", (label,)).fetchone()
    return (row[0], row[1]) if row else None


def observed_values(con) -> dict[str, dict[str, float]]:
    """The newest readings the real-time feed showed for each place, by series key."""
    return {row[0]: json.loads(row[1]) for row in con.execute("SELECT place_id, readings FROM observed")}


def prune_snapshot_log(con, before: str) -> None:
    con.execute("DELETE FROM snapshot_log WHERE hour < ?", (to_num(before),))


# -- how far each series is collected -------------------------------------

def set_progress(
    con, place_id: str, series: int, through: int | None, fetched: int, misses: int = 0, given: int | None = None,
) -> None:
    con.execute(
        "INSERT OR REPLACE INTO progress VALUES (?, ?, ?, ?, ?, ?)", (place_id, series, through, fetched, misses, given)
    )


def run_forward(con, place_id: str, series: int, hour: int | None) -> int | None:
    """The end of the run of hours without a gap that starts at ``hour``."""
    while hour is not None and con.execute(
        "SELECT 1 FROM readings WHERE series = ? AND hour = ? AND place_id = ?", (series, hour + 1, place_id)
    ).fetchone():
        hour += 1
    return hour


def advance_progress(con, filed: dict[int, Iterable[str]], hour: str, fetched: int) -> None:
    """Real-time readings of ``hour`` were filed for these places, by series.
    A series that was complete through the hour before is now complete through
    this one. One with a hole in between keeps its watermark: the hole is what
    a history read fills."""
    target = to_num(hour)
    con.execute("CREATE TEMP TABLE IF NOT EXISTS filed (place_id TEXT PRIMARY KEY)")
    for series, place_ids in filed.items():
        con.execute("DELETE FROM filed")
        con.executemany("INSERT OR IGNORE INTO filed VALUES (?)", [(place_id,) for place_id in place_ids])
        con.execute(
            """UPDATE progress SET through = ?, fetched = ?, misses = 0
               WHERE series = ? AND through = ? AND place_id IN (SELECT place_id FROM filed)""",
            (target, fetched, series, target - 1),
        )
    con.execute("DELETE FROM filed")


def apply_history(con, place_id: str, series: int, hours: dict[str, float], fetched: int) -> str | None:
    """Store one history read and return how far the series is complete now.

    The history is the authority for the hours it covers: its values replace
    what the real-time feed filed for them, which was filed by the clock and
    may be an hour off for a place that publishes late. The watermark moves to
    the newest hour the read brought and on over the hours without a gap that
    follow it.
    """
    row = con.execute(
        "SELECT through, misses, given FROM progress WHERE place_id = ? AND series = ?", (place_id, series)
    ).fetchone()
    if not hours:
        # Nothing there, or nothing new: ask again later, and later each time.
        set_progress(con, place_id, series, row[0] if row else None, fetched, (row[1] if row else 0) + 1, row[2] if row else None)
        return _key(row[0]) if row else None
    given = row[2] if row else None  # the newest hour the history had given this series so far
    values = {to_num(hour): tenths(value) for hour, value in hours.items()}
    oldest, newest = min(values), max(values)
    # A real-time reading between two hours the history has, that the history
    # does not confirm, was filed under the wrong hour.
    stray = [
        hour for hour in range(oldest + 1, newest)
        if hour not in values and hour - 1 in values and hour + 1 in values
        and con.execute(
            "SELECT 1 FROM readings WHERE series = ? AND hour = ? AND place_id = ? AND source = ?",
            (series, hour, place_id, FEED),
        ).fetchone()
    ]
    if stray:
        con.executemany(
            "DELETE FROM readings WHERE series = ? AND hour = ? AND place_id = ?",
            [(series, hour, place_id) for hour in stray],
        )
    con.executemany(
        "INSERT OR REPLACE INTO readings VALUES (?, ?, ?, ?, ?)",
        [(series, hour, place_id, value, HISTORY) for hour, value in values.items()],
    )
    through = run_forward(con, place_id, series, newest)
    if row and row[0] is not None and through is not None and row[0] > through:
        through = row[0]  # a watermark never moves back
    # A read that brought no hour the series did not have from the history yet
    # is most likely ahead of this place's own history: ask again later.
    gained = given is None or newest > given or (row is None or row[0] is None or through > row[0])
    set_progress(
        con, place_id, series, through, fetched, 0 if gained else (row[1] if row else 0) + 1,
        newest if given is None or newest > given else given,
    )
    return _key(through)


def _key(hour: int | None) -> str | None:
    return hour_key(dt.datetime.fromtimestamp(hour * 3600, UTC)) if hour is not None else None


def history_tasks(
    con, place_ids: Sequence[str], target: str, now: dt.datetime, since: dt.datetime | None = None,
) -> list[tuple[str, int]]:
    """(place, series) pairs whose history is worth reading now, most urgent first.

    ``target`` is the newest hour the history is known to have, over all
    places. A series is asked for only when the read can add something: it was
    never asked, or the history as a whole is ``HISTORY_GAIN_HOURS`` ahead of
    what this series was ever given by its own history. Then it has hours the
    series is missing, or it has reached real-time hours of the series that
    were never held against it. That second case is what makes the archive
    right: a real-time reading is filed by the clock, which is an hour off for
    a place that publishes more than an hour late, so every real-time hour is
    replaced or confirmed by a history read once the history has reached it.
    What the history gave is never asked for again. A read that gained nothing
    waits longer each time; and when ``since`` is known, the moment the history
    last moved on, it is not asked before that moment again at all, unless it
    has waited long enough several times: its own history may fill in while
    the newest hour stays where it is.

    Of the series that are due, the one that is furthest from being complete
    is read first, and among those the one that was read longest ago. Going by
    the kind instead (every PM2.5 series, then every AQI series) starved the
    last kinds: in three days they were not read once while the first was
    read again and again, so their hours stayed empty.
    """
    progress = {
        (row[0], row[1]): (row[2], row[3], row[4], row[5])
        for row in con.execute("SELECT place_id, series, through, fetched, misses, given FROM progress")
    }
    reach = to_num(target)
    empty_after = epoch(now - dt.timedelta(hours=EMPTY_RETRY_HOURS))
    moved_on = epoch(since) if since else 0
    fresh: list[tuple[str, int]] = []
    behind: list[tuple[str, int]] = []
    empty: list[tuple[str, int]] = []
    for series in range(len(SERIES)):
        for place_id in place_ids:
            pair = (place_id, series)
            through, fetched, misses, newest = progress.get(pair, (None, 0, 0, None))
            if through is None and newest is None:
                if not fetched:
                    fresh.append(pair)
                elif fetched < empty_after:
                    empty.append(pair)
            elif newest is None or reach - newest >= HISTORY_GAIN_HOURS:
                again = epoch(now - dt.timedelta(hours=HISTORY_MIN_GAP_HOURS * 2 ** min(misses, 4)))
                if fetched < again and (not since or fetched < moved_on or misses >= HISTORY_PATIENCE):
                    behind.append(pair)

    def waiting(pair: tuple[str, int]) -> tuple[bool, int, int]:
        through, fetched, _, _ = progress.get(pair, (None, 0, 0, None))
        return (through is not None, through or 0, fetched)

    return fresh + sorted(behind, key=waiting) + empty


def progress_summary(con, target: str) -> dict:
    """How many series there are, how many were never read and how many are
    not yet complete as far as the history reaches (``target``), and between
    which hours they are complete."""
    total, unread, short, oldest, newest = con.execute(
        """SELECT COUNT(*), SUM(through IS NULL),
                  SUM(through IS NOT NULL AND through < ?),
                  MIN(through), MAX(through)
           FROM progress""",
        (to_num(target),),
    ).fetchone()
    return {
        "series": total, "unread": unread or 0, "short": short or 0,
        "oldest": _key(oldest), "newest": _key(newest),
    }


# -- settings -------------------------------------------------------------

def get_setting(con, key: str) -> str | None:
    row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_setting(con, key: str, value) -> None:
    con.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))


# -- frames for the page --------------------------------------------------

def frames(con, start: str, end: str, place_ids: Sequence[str], keys=SERIES) -> tuple[list[str], dict[str, array]]:
    """For each series key, one value in tenths of a unit per place per hour
    of the range, ``MISSING`` where there is none."""
    hours = hour_range(start, end)
    slot = {place_id: i for i, place_id in enumerate(place_ids)}
    first = to_num(start)
    count = len(place_ids)
    out = {}
    for key in keys:
        data = array("h", [MISSING]) * (len(hours) * count)
        for hour, place_id, value in con.execute(
            "SELECT hour, place_id, value FROM readings WHERE series = ? AND hour >= ? AND hour <= ?",
            (SERIES_INDEX[key], first, first + len(hours) - 1),
        ):
            index = slot.get(place_id)
            if index is not None:
                data[(hour - first) * count + index] = value
        out[key] = data
    return hours, out


# -- wind -----------------------------------------------------------------

def replace_wind(con, rows: Iterable[tuple]) -> None:
    con.executemany("INSERT OR REPLACE INTO wind VALUES (?, ?, ?, ?, ?, ?, ?)", rows)


def prune_wind(con, before: str) -> None:
    con.execute("DELETE FROM wind WHERE hour < ?", (to_num(before),))


def prune(con, before: str) -> None:
    """Drop everything older than an hour: the readings, what the real-time
    feed said, and the wind. City daily averages are kept: they are the
    historical record, and small. A copy that is kept elsewhere keeps only
    its last days this way."""
    for table in ("readings", "snapshot_log", "wind"):
        con.execute(f"DELETE FROM {table} WHERE hour < ?", (to_num(before),))


# -- 城市日均值 ------------------------------------------------------------

CITY_DAILY_OURS, CITY_DAILY_SOURCE = 0, 1
LOCAL_OFFSET_HOURS = 8  # 城市日均值按北京时间的日历日：全国（含港澳台）都是东八区
CITY_DAY_MIN_READINGS = 6  # 至少几条读数才计一个城市的日均值
CITY_DAY_MIN_HOURS = 18  # 已经过去的一天至少覆盖几个整点才算；不够的留给来源方的日均历史
CITY_BUNDLE_DAYS = 400  # 给页面的数据包带上这么多天：够排“过去一年”的名次
# 来源方的层级里，这些“省级”节点本身就是一座城市：它们下面的市/区级节点是它的区。
WHOLE_REGIONS = ("香港", "澳门", "台北市", "新北市", "桃园市", "台中市", "台南市", "高雄市")


def local_day(hour: int) -> int:
    """The calendar day an hour belongs to on China's clock: days since the epoch."""
    return (hour + LOCAL_OFFSET_HOURS) // 24


def record_city_daily(con, day: int, values: dict[tuple[int, str], tuple[float, int]]) -> None:
    """Store one day of city averages computed from our own hourly readings.
    ``values`` maps (series, city_id) to (the sum of the day's readings, how
    many there were); the mean of the two is what is kept. Rows that the
    source's own daily history already filled are kept (they cover days we do
    not have hourly data for); ours replace them only for the same day."""
    con.execute("DELETE FROM city_daily WHERE day = ? AND src = ?", (day, CITY_DAILY_OURS))
    con.executemany(
        "INSERT OR REPLACE INTO city_daily VALUES (?, ?, ?, ?, ?, ?)",
        [(city_id, day, series, round(total / count, 1), count, CITY_DAILY_OURS)
         for (series, city_id), (total, count) in values.items()],
    )


def record_city_daily_source(con, day: int, series: int, city_id: str, value: float) -> None:
    """Fill one day from the source's own daily history. Days we compute
    ourselves take precedence: this only fills what we have nothing for."""
    ours = con.execute(
        "SELECT 1 FROM city_daily WHERE city_id = ? AND day = ? AND series = ? AND src = ?",
        (city_id, day, series, CITY_DAILY_OURS),
    ).fetchone()
    if ours:
        return
    con.execute(
        "INSERT OR REPLACE INTO city_daily VALUES (?, ?, ?, ?, ?, ?)",
        (city_id, day, series, round(value, 1), 0, CITY_DAILY_SOURCE),
    )


def city_daily_days(con) -> list[int]:
    """The UTC days that have at least one city daily value, oldest first."""
    return [row[0] for row in con.execute("SELECT DISTINCT day FROM city_daily ORDER BY day")]


def city_members(con) -> dict[str, list[str]]:
    """The points of each city, {city_id: [place_id, ...]}, by the rule the
    ranking states: a point's city is the highest node of city level between it
    and its province, so a county's townships fold into the county and a
    prefecture's counties into the prefecture; and where the region of province
    level is itself one city (WHOLE_REGIONS), that region is the city. Points
    with no city above them are left out."""
    places = {row["place_id"]: row for row in con.execute("SELECT place_id, level, name, parent_id FROM places")}
    members: dict[str, list[str]] = {}
    for place_id in places:
        city, node, seen = None, place_id, set()
        while node in places and node not in seen:
            seen.add(node)
            row = places[node]
            if row["level"] in ("province", "country"):  # the region the city has to be directly under
                if row["name"] in WHOLE_REGIONS:
                    city = node
                break
            if row["level"] == "city":
                city = node  # the one nearest the province wins over any below it
            if not row["parent_id"]:
                break
            node = row["parent_id"]
        if city:
            members.setdefault(city, []).append(place_id)
    return members


def compute_city_daily(con, day_nums: list[int], today: int | None = None) -> int:
    """Recompute city daily averages from our own hourly readings for the given
    days on China's clock (see `local_day`). Each city's day value is the mean
    over every (member point, hour) reading of that day, where the day runs from
    midnight to midnight in Beijing time; at least CITY_DAY_MIN_READINGS readings
    are required, and a day that is over needs readings from most of its hours
    (``today`` is the day still going on, where fewer is all there is). Rows from
    the source's daily history are kept for days we compute nothing for.
    Returns how many days got rows."""
    city_of: dict[str, str] = {}
    for city_id, place_ids in city_members(con).items():
        for place_id in place_ids:
            city_of[place_id] = city_id
    computed = 0
    for day in day_nums:
        start, end = day * 24 - LOCAL_OFFSET_HOURS, day * 24 + 24 - LOCAL_OFFSET_HOURS - 1
        stamp = int(dt.datetime.fromtimestamp(day * 24 * 3600, UTC).strftime("%Y%m%d"))
        going_on = today is not None and day == today
        # (series, city_id) -> [sum, readings, one bit per hour of the day that has a reading]
        totals: dict[tuple[int, str], list] = {}
        for series in range(len(SERIES)):
            for _, place_id, value, hour in con.execute(
                "SELECT series, place_id, value, hour FROM readings WHERE series = ? AND hour >= ? AND hour <= ?",
                (series, start, end),
            ):
                city_id = city_of.get(place_id)
                if city_id is None:
                    continue
                slot = totals.setdefault((series, city_id), [0.0, 0, 0])
                slot[0] += value
                slot[1] += 1
                slot[2] |= 1 << (hour - start)
        con.execute("DELETE FROM city_daily WHERE day = ? AND src = ?", (stamp, CITY_DAILY_OURS))
        rows = [
            (city_id, stamp, series, round(total / count / SCALE, 1), count, CITY_DAILY_OURS)
            for (series, city_id), (total, count, hours) in totals.items()
            if count >= CITY_DAY_MIN_READINGS and (going_on or hours.bit_count() >= CITY_DAY_MIN_HOURS)
        ]
        con.executemany("INSERT OR REPLACE INTO city_daily VALUES (?, ?, ?, ?, ?, ?)", rows)
        computed += 1
    # 旧格式（纪元天数）的一次性清理：日期整数是唯一格式
    con.execute("DELETE FROM city_daily WHERE day < 100000")
    return computed


def city_daily_bundle(con, days: int = CITY_BUNDLE_DAYS) -> dict:
    """Everything the ranking page needs: cities with province, the days, and
    per-day values for all four series (null where nothing was measured)."""
    cities = []
    by_id = {row["place_id"]: dict(row) for row in con.execute("SELECT place_id, name, level, parent_id FROM places")}

    def province_of(place_id):
        seen = set()
        node = place_id
        while node in by_id and node not in seen:
            seen.add(node)
            row = by_id[node]
            if row["level"] in ("province", "country"):
                return row["name"]
            node = row["parent_id"]
        return ""

    for row in con.execute(
        "SELECT DISTINCT city_id FROM city_daily ORDER BY city_id"
    ):
        city_id = row[0]
        name = by_id.get(city_id, {}).get("name", "")
        if not name:
            continue
        province = province_of(city_id)
        if province.rstrip("市") == name.rstrip("市"):  # 北京、香港、台北市……：上面就是自己，不用再写一遍
            province = ""
        cities.append({"id": city_id, "name": name, "province": province})

    day_list = city_daily_days(con)[-days:]
    data = {}
    for day in day_list:
        rows = {}
        for series, city_id, value in con.execute(
            "SELECT series, city_id, value FROM city_daily WHERE day = ? ORDER BY src ASC", (day,)
        ):
            rows.setdefault(city_id, {})[series] = value
        data[str(day)] = {
            city_id: [row.get(series) for series in range(len(SERIES))]
            for city_id, row in rows.items()
        }
    return {"series": list(SERIES), "cities": cities, "days": day_list, "data": data}


def wind_ready(con) -> bool:
    """Whether any wind is stored, read without counting rows."""
    return con.execute("SELECT 1 FROM wind LIMIT 1").fetchone() is not None


def wind_points_stored(con) -> int:
    """How many grid points have wind stored."""
    return con.execute("SELECT COUNT(*) FROM (SELECT DISTINCT lat, lon FROM wind)").fetchone()[0]


def keep_wind_points(con, latitudes: Sequence[float], longitudes: Sequence[float]) -> None:
    """Drop rows of grid points that are no longer part of either grid."""
    con.execute(
        "DELETE FROM wind WHERE lat NOT IN ({}) OR lon NOT IN ({})".format(
            ", ".join("?" * len(latitudes)), ", ".join("?" * len(longitudes))
        ),
        (*latitudes, *longitudes),
    )


def wind_frames(con, start: str, end: str, points) -> tuple[list[str], dict[str, array]]:
    """East and north wind in centimetres per second for each point per hour
    that has any wind stored in the range, at 10 m and at 100 m. Hours without
    wind are not in the list at all: the page can tell a read-through from a
    gap and falls back on the hour before. A point without a value reads as
    calm."""
    slot = {point: i for i, point in enumerate(points)}
    first = to_num(start)
    count = len(points)
    numbers = [row[0] for row in con.execute(
        "SELECT DISTINCT hour FROM wind WHERE hour >= ? AND hour <= ? ORDER BY hour", (first, to_num(end)),
    )]
    place = {hour: i for i, hour in enumerate(numbers)}
    out = {name: array("h", [0]) * (len(numbers) * count) for name in ("u10", "v10", "u100", "v100")}
    for hour, lat, lon, s10, d10, s100, d100 in con.execute(
        "SELECT hour, lat, lon, speed10, dir10, speed100, dir100 FROM wind WHERE hour >= ? AND hour <= ?",
        (first, to_num(end)),
    ):
        index = slot.get((lat, lon))
        if index is None:
            continue
        base = place[hour] * count + index
        for level, speed, bearing in (("10", s10, d10), ("100", s100, d100)):
            if speed is None or bearing is None:
                continue
            radians = math.radians(bearing)
            out[f"u{level}"][base] = max(-32768, min(32767, round(-speed * 100 * math.sin(radians))))
            out[f"v{level}"][base] = max(-32768, min(32767, round(-speed * 100 * math.cos(radians))))
    return [_key(hour) for hour in numbers], out
