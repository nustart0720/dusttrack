"""The collector: it reads only what is not there yet.

* look    - once an hour, at :47: every rectangle of the real-time feed. The
            feed shows for every place the reading of the hour that is over.
            Districts and counties get theirs about 40 minutes after the hour,
            stations and city nodes a minute or two before the next hour ends
            (outside China up to six minutes before): so from about :45 to
            about :54 every place shows the hour before the current one, and
            that is when it is read. A place whose readings are what the last
            look saw has not had that reading released yet; it is left to a
            history read. Places do not get theirs at the same time, and some
            come more than an hour late, so what a look files is provisional:
            the page shows it at once, and it counts only once the history has
            had it. The look is over by :53:30, because after that the first
            places already show the reading of the hour that is ending, which
            would be filed under the hour before. Only what could not be read
            is read again: a second reading of a rectangle that was read well
            would bring the next hour's values.
* history - the publisher's own hourly history, one request per series. It
            names an hour by its end (the hour from 14:00 to 15:00 is "15:00"),
            so an hour of it is kept one earlier than it is named: under the
            hour it is about, where the real-time readings are. It is read only
            when that can add something: a series never read, or one the
            history has got hours for since it was last read, holes and
            real-time hours alike. The history is the authority for every hour
            it covers. How far it has got is learned by asking one place now
            and then, because its newest hour sits still for hours and then
            jumps. The newest hour the history gave for a series is written
            down; nothing at or before it is asked for again.
* wind    - every twelve hours: the hours since the last time, and a forecast.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import time
from collections.abc import Coroutine, Sequence

import httpx

from . import db
from .config import (
    DETAIL_REGIONS, HISTORY_PROBE_EVERY_MINUTES, SERIES, SNAPSHOT_LOG_DAYS, STANDARDS, TILES, Tile, wind_step_of,
    WIND_FORECAST_HOURS, WIND_GRID_STEP, WIND_KEEP_DAYS, WIND_REGION, WIND_REVISE_HOURS, kind_of,
)
from .sources import open_meteo
from .sources.air_matters import AirMatters
from .timeutil import epoch, hour_key, iso, parse_iso, parse_source_time, shift_hours, to_key, to_num, utcnow

log = logging.getLogger("dusttrack.collector")

LOOK_SLOTS = (47,)  # the minute of every clock hour at which a look starts: by then every place has published the hour that is over, and a look of about five minutes is over before the first move on to the next one, around :54
LOOK_LAG = dt.timedelta(hours=1)  # what the feed shows now belongs to the hour before the current one
LOOK_CLEARANCE = dt.timedelta(seconds=15)  # history reads stop this long before a look
LOOK_LAST = dt.timedelta(minutes=6, seconds=30)  # a look must be over this long before the hour turns: from about :54 the first places show the reading of the hour that is ending
LOOK_LEAST = dt.timedelta(minutes=3)  # a look starts only while this long is left before it must be over: with less it would get through too few rectangles to be worth asking
LOOK_REST = dt.timedelta(seconds=20)  # how long a look that has read something steps back when the source fails several times in a row
LOOK_AGAIN_PAUSE = dt.timedelta(seconds=45)  # between a look and the one at what it could not read
LOOK_THIN_SHARE = 0.5  # a look that saw fewer places than this share of the field points was answered thinly, and is not taken as the picture of the hour
HISTORY_NAMES_BY_END = dt.timedelta(hours=1)  # the publisher's history names an hour by its end: one later than the hour it is about
# The wind source counts a call per grid point and allows 10,000 a day. One
# read of both grids is 3,401, so they are read every twelve hours: the past
# hours since the last read, and a forecast of three and a half days.
WIND_SLOT_HOURS = 12
WIND_PAST_DAYS = 3  # what the first read of the wind asks for
PROBE_EVERY = dt.timedelta(minutes=HISTORY_PROBE_EVERY_MINUTES)
BACKFILL_CHECK_EVERY = dt.timedelta(minutes=1)
FAILURES_BEFORE_PAUSE = 5  # requests in a row that failed after which both sources are left alone
PAUSE = dt.timedelta(minutes=5)
CITY_HISTORY_TRIES = 3  # how often a city's daily history is asked for again after it failed


def place_from_row(row: dict, now: str) -> dict:
    place = row["place"]
    parent = place.get("parent") or {}
    return {
        "place_id": place["place_id"],
        "name": place.get("name") or "",
        "type": place.get("type") or "",
        "level": db.level_of(place.get("type")),
        "lat": float(place["lat"]),
        "lon": float(place["lon"]),
        "parent_id": parent.get("place_id"),
        "parent_name": parent.get("name"),
        "url_key": place.get("url_key"),
        "crowdsource": int(place.get("crowdsource") or 0),
        "first_seen": now,
        "last_seen": now,
    }


def number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def history_hour(text) -> str | None:
    """The hour a point of the history is about. The publisher names an hour
    by its end; it is kept here by the hour it is about, as the real-time
    readings are, so that the two meet under the same hour."""
    moment = parse_source_time(text)
    return hour_key(moment - HISTORY_NAMES_BY_END) if moment is not None else None


def newest_hour(points: list[dict]) -> str | None:
    """The newest hour an answer of the history has a value for."""
    newest = None
    for point in points:
        hour = history_hour(point.get("time"))
        if hour is not None and number(point.get("value")) is not None:
            newest = max(newest or hour, hour)
    return newest


def next_look(now: dt.datetime) -> dt.datetime:
    """When the look of this clock hour starts; it is due once that moment
    has come."""
    return now.replace(minute=LOOK_SLOTS[0], second=0, microsecond=0)


def look_ends(now: dt.datetime) -> dt.datetime:
    """When the look of this clock hour must be over: before the first places
    move on to the hour that is ending."""
    return now.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1) - LOOK_LAST


def unchanged(values: dict, before: dict | None) -> bool:
    """Whether a place's readings are the same as they were last seen, which
    for several pollutants at once almost always means it has not published
    since. A place with only a reading or two is easily the same by chance;
    leaving it to the next look costs a gap that a history read fills, while
    filing it again would put one hour's value under the next."""
    if not before:
        return False
    shared = [key for key in values if key in before]
    return bool(shared) and all(before[key] == values[key] for key in shared)


def due_slot(now: dt.datetime) -> int | None:
    """The look of this clock hour whose minute has come, the latest if several have."""
    passed = [slot for slot in LOOK_SLOTS if slot <= now.minute + now.second / 60]
    return passed[-1] if passed else None


def seconds_to_slot(now: dt.datetime) -> float:
    for slot in LOOK_SLOTS:
        at = now.replace(minute=slot, second=0, microsecond=0)
        if at > now:
            return (at - now).total_seconds()
    at = (now + dt.timedelta(hours=1)).replace(minute=LOOK_SLOTS[0], second=0, microsecond=0)
    return (at - now).total_seconds()


def grid(region, step: float) -> list[tuple[float, float]]:
    """Points from the south-west corner of a region, ``step`` apart."""
    west, south, east, north = region[:4]
    points = []
    for row in range(math.floor((north - south) / step + 1e-9) + 1):
        for column in range(math.floor((east - west) / step + 1e-9) + 1):
            points.append((round(south + row * step, 4), round(west + column * step, 4)))
    return points


def wind_points() -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """The coarse grid over the whole country, and the fine one over the detail
    regions. A fine point that a coarse point also covers stays in the list:
    every region is then one complete equal-step grid, and a read that was cut
    short goes on from a point count that does not move."""
    coarse = grid(WIND_REGION, WIND_GRID_STEP)
    fine = [point for region in DETAIL_REGIONS for point in grid(region, wind_step_of(region))]
    return coarse, fine


class Collector:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self.air = AirMatters(http)
        self.status: dict = {"started_at": None, "jobs": {}, "last_look": None, "last_error": None}
        self._tasks: set[asyncio.Task] = set()
        self._slot_done = ""  # the look of the current clock hour that was due last
        self._looking = False
        self._pause_until: dt.datetime | None = None
        self._next_backfill_check = utcnow()
        self._wind_slot = ""
        self._wind_read: dt.datetime | None = None  # when the last read of the wind completed
        self.verify_all = False  # a request to read every series' history once more, waiting for the next gap between jobs
        self._city_history_pending = True  # the source's daily history for cities, filled once
        self._reach: int | None = None  # the newest hour the history is known to have
        self._reach_at: dt.datetime | None = None  # when it last moved on; not known until it is seen to
        self._read_at: dt.datetime | None = None  # when a history last told how far it reaches
        with db.connect() as con:
            last = con.execute("SELECT fetched_at FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
            if last:  # a restart picks up where the last look left off
                now = utcnow()
                slot = due_slot(now)
                if slot is not None and parse_iso(last["fetched_at"]) >= now.replace(minute=slot, second=0, microsecond=0):
                    self._slot_done = f"{hour_key(now)}:{slot}"  # the look that was finished last was this slot's
            through = db.get_setting(con, "wind_through")
            if through:
                self._wind_read = dt.datetime.fromtimestamp(int(through) * 3600, dt.timezone.utc)
            self._wind_complete = db.wind_points_stored(con) >= len(wind_points()[0])
            reach, reach_at = db.get_setting(con, "history_reach"), db.get_setting(con, "history_reach_at")
            if reach:
                self._reach = int(reach)
                if reach_at:  # a restart keeps knowing when the history last moved on
                    self._reach_at = dt.datetime.fromtimestamp(int(reach_at), dt.timezone.utc)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.status["started_at"] = iso(utcnow())
        self._spawn_task(self._run())

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _run(self) -> None:
        self.read_wind_at_start()
        while True:
            try:
                self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("collector tick failed")
            await asyncio.sleep(5)

    def read_wind_at_start(self) -> None:
        """The first read starts now, not at the next slot; so does one that a
        restart cut short before the grid over the whole country was there."""
        if not self._wind_complete:
            self.spawn("wind", self.refresh_wind())

    def _paused(self, now: dt.datetime) -> bool:
        return self._pause_until is not None and now < self._pause_until

    def resting(self) -> bool:
        """Whether the source failed so many times in a row that it is being
        left alone for the next few minutes."""
        return self._paused(utcnow())

    def _tick(self) -> None:
        now = utcnow()

        slot = due_slot(now)
        if slot is not None:
            mark = f"{hour_key(now)}:{slot}"
            if mark != self._slot_done:
                self._slot_done = mark
                if self._paused(now):
                    log.warning("look at %s skipped: the source failed %d times in a row", now.strftime("%H:%M"), FAILURES_BEFORE_PAUSE)
                elif not self._looking:
                    self._spawn_task(self._guarded("snapshot", self.look_again(deadline=look_ends(now))))

        wind_slot = now.strftime("%Y-%m-%dT%H") if now.hour % WIND_SLOT_HOURS == 0 and now.minute >= 5 else ""
        # A restart, or a read asked for by hand shortly before, must not read it all again.
        recent = self._wind_read is not None and now - self._wind_read < dt.timedelta(hours=WIND_SLOT_HOURS // 2)
        if wind_slot and wind_slot != self._wind_slot and not recent and not self._paused(now):
            self._wind_slot = wind_slot
            self.spawn("wind", self.refresh_wind())

        job = self.status["jobs"].get("backfill")
        if (self.verify_all or now >= self._next_backfill_check) and not (job and job["state"] == "running") and not self._paused(now):
            self._next_backfill_check = now + BACKFILL_CHECK_EVERY
            if self.spawn("backfill", self.backfill(force=self.verify_all)):
                self.verify_all = False  # asked for through the API: once every series, then back to what is due

        # How far the history has got is learned from what the reads bring; when
        # none is due, one place is asked now and then.
        if (self._read_at is None or now - self._read_at >= PROBE_EVERY) and not self._paused(now):
            self.spawn("probe", self.probe_history())

        # 城市日均：每轮把最近几天的日均值重算一遍（纯本地，秒级）。
        if not (self.status["jobs"].get("citydaily") and self.status["jobs"]["citydaily"]["state"] == "running"):
            self.spawn("citydaily", self.recompute_city_daily())

        # 来源方的日均历史（约 90 天，实测）：一次性按城市补齐我们没记录的更早日期。
        # 首轮要约两千个请求（按来源方的间隔放慢，约 40 分钟），补完不再跑。
        if self._city_history_pending and not self._paused(now):
            self.spawn("dailyhistory", self.backfill_city_daily_history())

    def spawn(self, name: str, coroutine: Coroutine) -> bool:
        """Start a named job unless one of that name is still running."""
        job = self.status["jobs"].get(name)
        if job and job["state"] == "running":
            coroutine.close()
            return False
        task = asyncio.create_task(self._guarded(name, coroutine))  # first, so a failure leaves no "running" behind
        self.status["jobs"][name] = self._job_entry()
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def run_now(self, name: str, coroutine: Coroutine) -> None:
        """Do one job to its end and say how it went, where a scheduled run does
        not have a loop to start it in."""
        await self._guarded(name, coroutine)

    def finished(self, name: str, message: str = "") -> None:
        """Note a job as done that had nothing to do."""
        self.status["jobs"][name] = self._job_entry() | {"state": "done", "finished_at": iso(utcnow()), "message": message}

    @staticmethod
    def _job_entry() -> dict:
        return {
            "state": "running", "started_at": iso(utcnow()), "finished_at": None,
            "done": 0, "total": None, "message": "",
        }

    def _spawn_task(self, coroutine: Coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guarded(self, name: str, coroutine: Coroutine) -> None:
        job = self.status["jobs"][name] = self._job_entry()
        try:
            await coroutine
        except asyncio.CancelledError:
            job.update(state="cancelled", finished_at=iso(utcnow()))
            raise
        except Exception as exc:
            log.exception("%s job failed", name)
            job.update(state="error", finished_at=iso(utcnow()), message=f"{type(exc).__name__}: {exc}"[:300])
            self.status["last_error"] = f"{name}: {type(exc).__name__}: {exc}"
        else:
            job.update(state="done", finished_at=iso(utcnow()))

    # -- looks at the real-time feed ---------------------------------------

    async def look(
        self, label: str | None = None, tiles: Sequence[Tile] | None = None, deadline: dt.datetime | None = None,
    ) -> tuple[list[Tile], set[str]]:
        """Read every rectangle once and file the places that have published
        since the last look. Returns the rectangles that could not be read and
        the places that were read. All of one look goes under ``label``, the
        hour before the one the look starts in unless a later look names the
        hour of the first: what a place shows then is what has been released
        for that hour, and whether it has moved on since the last look is what
        tells that it has."""
        self._looking = True
        try:
            return await self._look(label or hour_key(utcnow() - LOOK_LAG), TILES if tiles is None else tiles, deadline)
        finally:
            self._looking = False

    async def look_again(self, deadline: dt.datetime) -> dict:
        """The look of the hour, and while ``deadline`` has not come another
        one at the rectangles the first could not read, or that answered with
        nothing. What was read is not read again, however little it brought:
        a second reading of a rectangle would bring the next hour's values for
        the places that have moved on, and file them under this hour. A place
        the first look filed shows the second the same readings and is left
        alone, so nothing is filed twice. Returns what the status says of the
        look."""
        label = hour_key(utcnow() - LOOK_LAG)
        first, unread, seen = await self._pass(label, TILES, deadline)
        if unread and utcnow() + LOOK_AGAIN_PAUSE < deadline:
            await asyncio.sleep(LOOK_AGAIN_PAUSE.total_seconds())
            second, unread, again = await self._pass(label, unread, deadline)
            first = second | {  # a place comes back in two rectangles at a boundary: the passes are counted by their union
                "places": len(seen | again), "changed": first["changed"] + second["changed"], "passes": 2,
            }
            self.status["last_look"] = first
        return self.status["last_look"]

    async def _pass(self, label: str, tiles: Sequence[Tile], deadline: dt.datetime | None) -> tuple[dict, list[Tile], set[str]]:
        """One look: what the status says of it, the rectangles it could not
        read and the places it read."""
        unread, seen = await self._look(label, tiles, deadline)
        return self.status["last_look"], unread, seen

    @staticmethod
    def _known_inside(tile: Tile) -> bool:
        """Whether a place that is collected is known to lie in a rectangle.
        Eighteen of the 185 rectangles are over the sea or over a country that
        is not collected: they always answer without a reading, and that is
        no failure to read them again."""
        with db.connect() as con:
            return con.execute(
                "SELECT 1 FROM places WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? LIMIT 1",
                (
                    tile.center_lat - tile.span_lat / 2, tile.center_lat + tile.span_lat / 2,
                    tile.center_lon - tile.span_lon / 2, tile.center_lon + tile.span_lon / 2,
                ),
            ).fetchone() is not None

    async def _look(self, label: str, tiles: Sequence[Tile], deadline: dt.datetime | None) -> tuple[list[Tile], set[str]]:
        fetched_at = iso(utcnow())
        places: dict[str, dict] = {}
        latest: dict[str, dict[str, float]] = {}  # place -> readings by series
        unread: list[Tile] = []
        streak = rested = 0
        gave_up = False
        for index, tile in enumerate(tiles):
            if deadline is not None and utcnow() >= deadline:  # out of time: what is left is for another look or a history read
                unread.extend(tiles[index:])
                break
            try:
                carried = 0  # readings this rectangle brought
                for standard in STANDARDS:
                    for row in await self.air.map_data(tile, standard):
                        place = place_from_row(row, fetched_at)
                        places[place["place_id"]] = place
                        values = latest.setdefault(place["place_id"], {})
                        for reading in (row.get("latest") or {}).get("readings") or []:
                            kind = reading.get("kind") or ""
                            value = number(reading.get("value"))
                            if kind and value is not None:
                                # Every reading is kept to tell the next look whether the place has moved on.
                                values[standard if kind == "aqi" else kind] = value
                                carried += 1
                streak = 0
                if not carried and self._known_inside(tile):
                    # Answered, but with not one reading although places are known in it (2026-12-19: 175 of
                    # 2,693 places came back, nothing had failed): that is not a reading of the rectangle.
                    # It is read again with the ones that could not be.
                    log.warning("rectangle %s answered without a reading", tile.name)
                    unread.append(tile)
            except Exception as exc:  # noqa: BLE001 - one rectangle must not stop the look
                unread.append(tile)
                streak += 1
                log.warning("rectangle %s could not be read: %s", tile.name, exc)
                if streak >= FAILURES_BEFORE_PAUSE:
                    # The source is in trouble. A look that has read nothing gives up at once. One that has read
                    # something steps back once and goes on: the rectangles that follow are often answered again.
                    if rested or not latest:
                        unread.extend(tiles[index + 1:])
                        gave_up = True
                        break
                    rested = 1
                    await asyncio.sleep(LOOK_REST.total_seconds())

        with db.connect() as con:
            db.upsert_places(con, list(places.values()))
            db.drop_places_outside_china(con)  # the rectangles of the borders hear of them again every time
            # Only the finest point of an area that is in China is collected as a series.
            collected = set(db.field_point_ids(con))
            db.forget_places(con, [row[0] for row in con.execute("SELECT place_id FROM observed") if row[0] not in collected])
            seen = db.observed_values(con)
            fetched = epoch(utcnow())
            readings, logged, observed = [], [], []
            filed_by_series: dict[int, list[str]] = {}
            changed = pending = total = 0
            for place_id, values in latest.items():
                if place_id not in collected:
                    continue
                total += 1
                before = seen.get(place_id)
                if before is None:
                    # First sight: only remember what it shows, so that the
                    # next look can tell that it has published.
                    observed.append((place_id, "", json.dumps(values, sort_keys=True), fetched_at))
                    pending += 1
                    continue
                if unchanged(values, before):
                    pending += 1  # not published this hour yet: a history read gets it
                    continue
                changed += 1
                observed.append((place_id, label, json.dumps(values, sort_keys=True), fetched_at))
                hour = to_num(label)
                for key, value in values.items():
                    series = db.SERIES_INDEX.get(key)
                    if series is None:
                        continue
                    tenths = db.tenths(value)
                    readings.append((series, hour, place_id, tenths, db.FEED))
                    logged.append((series, hour, place_id, tenths))
                    filed_by_series.setdefault(series, []).append(place_id)
            db.record_look(con, readings, logged, observed, {
                "data_hour": label, "reference_time": None, "fetched_at": fetched_at,
                "places": total, "changed": changed, "unchanged": total - changed,
            })
            db.advance_progress(con, filed_by_series, label, fetched)
            db.prune_snapshot_log(con, shift_hours(label, -24 * SNAPSHOT_LOG_DAYS))
        # A look that gave up leaves the source alone for a few minutes; one that got to the end does not.
        self._pause_until = utcnow() + PAUSE if gave_up else None
        self.status["last_look"] = {
            "state": "stored", "data_hour": label, "fetched_at": fetched_at,
            "places": total, "changed": changed, "pending": round(pending / max(1, total), 4),
            "failed_rectangles": len(unread), "paused": gave_up,
        }
        return unread, {place_id for place_id in latest if place_id in collected}

    # -- history -----------------------------------------------------------

    async def backfill(
        self, force: bool = False, limit: int | None = None, deadline: dt.datetime | None = None, name: str = "backfill",
    ) -> None:
        """Read the history of every series that is due, most urgent first,
        until ``limit`` reads are done or ``deadline`` has come. A restart or
        the next pass only repeats what is still due."""
        job = self.status["jobs"].setdefault(name, self._job_entry())
        now = utcnow()
        with db.connect() as con:
            tasks = self._history_tasks(con, now, force)
        if limit is not None:
            tasks = tasks[:limit]
        job.update(total=len(tasks), message=f"{len({place for place, _ in tasks})} 个点位")

        done = failed = streak = 0
        empty_places: set[str] = set()
        for place_id, series in tasks:
            if place_id in empty_places:
                continue  # the history has nothing of this place at all
            if deadline is not None and utcnow() >= deadline:
                break  # out of time: what is still due is read by the next pass
            await self._yield_to_looks()
            try:
                newest = await self._read_history(place_id, series)
                self._read_at = utcnow()
                self._note_reach(newest)
                streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one series must not stop the rest
                failed += 1
                streak += 1
                log.warning("history of %s (%s) failed: %s", place_id, SERIES[series], exc)
                job["message"] = f"{type(exc).__name__}: {exc}"
                if streak >= FAILURES_BEFORE_PAUSE:
                    self._pause_until = utcnow() + PAUSE
                    break
            else:
                if newest is None and series == 0:
                    empty_places.add(place_id)
                    self._skip_rest(place_id)  # nothing to read for the other series either, for now
            done += 1
            job["done"] = done
        if not failed:
            job["message"] = ""

    async def recompute_city_daily(self) -> None:
        """城市日均值重算：把最近两周内有读数的日历日（北京时间）各算一遍（纯本地，秒级）。
        每天的值 = 该城市下辖站点当日整点实测读数的平均；今天只算到最新整点。"""
        job = self.status["jobs"].setdefault("citydaily", self._job_entry())
        now = utcnow()
        with db.connect() as con:
            hours = [row[0] for row in con.execute(
                "SELECT DISTINCT hour FROM readings WHERE hour >= ?",
                (to_num(hour_key(now - dt.timedelta(days=14))),),
            )]
            days = sorted({db.local_day(hour) for hour in hours})
            computed = db.compute_city_daily(con, days, today=db.local_day(to_num(hour_key(now))))
            job.update(done=computed, total=computed, state="done", finished_at=iso(now))

    async def backfill_city_daily_history(self, deadline: dt.datetime | None = None) -> None:
        """来源方的日均历史：每个城市、每项指标一次请求（interval=daily），
        约九十天的实测日均值，填进我们没有小时数据的更早日期。城市和排名
        用同一条规则（db.city_members）。按来源方的间隔放慢。

        进度记在库里，哪一轮中断了都从那里接着（托管的一轮一轮地跑，每轮只有几分钟）：
        ``daily_history_done`` 是已经读完的城市，``daily_history_failed`` 是读失败过的
        城市和次数，最多再读 CITY_HISTORY_TRIES 次。到了 ``deadline`` 就停，留着下一轮读。"""
        job = self.status["jobs"].setdefault("dailyhistory", self._job_entry())
        with db.connect() as con:
            cities = sorted(db.city_members(con))
            done_cities = set(json.loads(db.get_setting(con, "daily_history_done") or "[]"))
            failed = json.loads(db.get_setting(con, "daily_history_failed") or "{}")
        todo = [(city_id, False) for city_id in cities if city_id not in done_cities and city_id not in failed]
        todo += [(city_id, True) for city_id in sorted(failed) if failed[city_id] < CITY_HISTORY_TRIES and city_id in cities]
        job.update(total=len(todo) * len(SERIES), message=f"{len(todo)} 个城市")
        done = 0
        out_of_time = False
        for city_id, again in todo:
            if deadline is not None and utcnow() >= deadline:
                job["message"] = "这一轮的时间用完了，下一轮从这里接着读"
                out_of_time = True
                break
            missed = False
            for series in range(len(SERIES)):
                kind, standard = kind_of(SERIES[series])
                await self._yield_to_looks()
                try:
                    points = await self.air.history(city_id, kind, standard or "aqi_us", interval="daily")
                except Exception as exc:  # noqa: BLE001 - 一个城市不能停掉整体
                    job.update(message=f"{city_id} {SERIES[series]}: {exc}")
                    log.warning("city daily history %s failed: %s", city_id, exc)
                    missed = True
                    await asyncio.sleep(5)
                    break
                for point in points:
                    text = str(point.get("time") or "")[:10]
                    try:
                        day = int(text.replace("-", ""))
                    except ValueError:
                        continue
                    value = number(point.get("value"))
                    if value is None:
                        continue
                    with db.connect() as con:
                        db.record_city_daily_source(con, day, series, city_id, value)
                done += 1
                job.update(done=done)
            with db.connect() as con:
                if missed:
                    failed[city_id] = failed.get(city_id, 0) + 1
                else:
                    failed.pop(city_id, None)
                    done_cities.add(city_id)
                db.set_setting(con, "daily_history_done", json.dumps(sorted(done_cities)))
                db.set_setting(con, "daily_history_failed", json.dumps(failed, sort_keys=True))
        if not out_of_time and not [city_id for city_id in failed if failed[city_id] < CITY_HISTORY_TRIES]:
            self._city_history_pending = False  # 没有要读的了：之后不再跑

    def _history_tasks(self, con, now: dt.datetime, force: bool) -> list[tuple[str, int]]:
        ids = db.field_point_ids(con)
        if force:
            return [(place_id, series) for series in range(len(SERIES)) for place_id in ids]
        if self._reach is None:
            return []  # not known yet how far the history reaches: the first probe is on its way
        return db.history_tasks(con, ids, to_key(self._reach), now, since=self._reach_at)

    async def _yield_to_looks(self) -> None:
        """History reads step aside while a look runs and just before one is due."""
        while self._looking or seconds_to_slot(utcnow()) < LOOK_CLEARANCE.total_seconds():
            await asyncio.sleep(0.5)

    async def _read_history(self, place_id: str, series: int) -> str | None:
        """Read one series' history, store it as the authority for the hours it
        covers, and return the newest hour it had a value for."""
        kind, standard = kind_of(SERIES[series])
        points = await self.air.history(place_id, kind, standard or "aqi_us")
        hours = {}
        for point in points:
            hour = history_hour(point.get("time"))
            value = number(point.get("value"))
            if hour is not None and value is not None:
                hours[hour] = value
        with db.connect() as con:
            db.apply_history(con, place_id, series, hours, epoch(utcnow()))
        return max(hours) if hours else None

    async def probe_history(self) -> None:
        """Ask the history of one place to learn how far the history reaches now."""
        with db.connect() as con:
            ids = db.field_point_ids(con)
        if not ids:  # no place known yet: the first look finds them
            self._read_at = utcnow() - PROBE_EVERY + dt.timedelta(minutes=1)
            return
        kind, standard = kind_of(SERIES[0])
        newest = newest_hour(await self.air.history(ids[0], kind, standard or "aqi_us"))
        self._read_at = utcnow()
        self._note_reach(newest)

    def _note_reach(self, newest: str | None) -> None:
        if newest is None:
            return
        hour = to_num(newest)
        if self._reach is None or hour > self._reach:
            moved_on = self._reach is not None  # learned at the start; moved on after that
            self._reach = hour
            with db.connect() as con:
                db.set_setting(con, "history_reach", hour)
                if moved_on:
                    # Series read before this moment were read against an older history.
                    self._reach_at = utcnow()
                    db.set_setting(con, "history_reach_at", epoch(self._reach_at))

    def _skip_rest(self, place_id: str) -> None:
        now = epoch(utcnow())
        with db.connect() as con:
            for series in range(1, len(SERIES)):
                row = con.execute(
                    "SELECT through, given FROM progress WHERE place_id = ? AND series = ?", (place_id, series)
                ).fetchone()
                if row is None or row[0] is None:
                    db.set_progress(con, place_id, series, None, now, 0, row[1] if row else None)

    # -- wind --------------------------------------------------------------

    async def refresh_wind(self, full: bool = False, deadline: dt.datetime | None = None) -> None:
        """Read the wind since the last time (three days the first time) and a
        forecast. With a ``deadline``, the read stops there and keeps what it
        has: nothing is marked as read, so the next one goes on from there."""
        job = self.status["jobs"].setdefault("wind", self._job_entry())
        now = utcnow()
        until = None if deadline is None else time.monotonic() + (deadline - now).total_seconds()
        chunk = open_meteo.CHUNK
        with db.connect() as con:
            through = db.get_setting(con, "wind_through")
            done = 0 if through else int(db.get_setting(con, "wind_points_read") or 0)  # of a first read that was cut short
        if through and not full:
            behind = math.floor((now - dt.datetime.fromtimestamp(int(through) * 3600, dt.timezone.utc)).total_seconds() / 3600)
            past = max(WIND_REVISE_HOURS, min(behind + WIND_REVISE_HOURS, 24 * WIND_PAST_DAYS))
        else:
            past = 24 * WIND_PAST_DAYS  # hours, from the current hour
        coarse, fine = wind_points()
        points = coarse + fine
        done = min(done, len(points))
        job.update(total=math.ceil(len(points) / chunk), done=done // chunk, message="")

        def heard(number: int, total: int) -> None:
            job.update(done=(done + number * chunk) // chunk, message="")
            with db.connect() as con:  # noted as it comes, so that a restart goes on where this stopped
                db.set_setting(con, "wind_points_read", min(len(points), done + number * chunk))

        def waiting(seconds: float) -> None:
            if seconds > 30:  # the allowance of the hour or the day is used up
                job["message"] = f"等数据源的额度，约 {math.ceil(seconds / 60)} 分钟"

        try:
            await open_meteo.fetch_grid(
                self.http, points, past_hours=past, forecast_hours=WIND_FORECAST_HOURS,
                on_progress=heard, on_wait=waiting, on_rows=self._store_wind, done=done,
                deadline=until,
            )
        except open_meteo.OutOfTime as exc:
            job["message"] = f"这次没读完，下次接着读：{exc}"[:300]
            log.warning("the wind was not read in time: %s", exc)
            return
        job["done"] = job["total"]
        with db.connect() as con:
            db.keep_wind_points(con, sorted({lat for lat, _ in points}), sorted({lon for _, lon in points}))
            db.prune_wind(con, shift_hours(hour_key(now), -24 * WIND_KEEP_DAYS))
            db.set_setting(con, "wind_through", to_num(hour_key(now)))
            db.set_setting(con, "wind_points_read", 0)
        self._wind_read = now

    @staticmethod
    def _store_wind(rows: list[tuple]) -> None:
        with db.connect() as con:
            db.replace_wind(con, [(to_num(hour), *row) for hour, *row in rows])
