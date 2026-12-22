"""Checks of the collector's decisions and of the storage, run without any network:

    uv run python -m unittest discover -s tests
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

os.environ["DUSTTRACK_DATA_DIR"] = tempfile.mkdtemp(prefix="dusttrack-tests-")  # set before the app reads it

import math

import httpx  # noqa: E402

from app import db  # noqa: E402
from app import collector as module  # noqa: E402
from app.collector import Collector, unchanged  # noqa: E402
from app.config import Tile  # noqa: E402
from app.collector import look_ends  # noqa: E402
from app.timeutil import epoch, hour_key, to_key, to_num  # noqa: E402

UTC = dt.timezone.utc
MONDAY = dt.datetime(2026, 12, 9, 16, 20, tzinfo=UTC)  # a Monday afternoon, UTC
TWO_TILES = (Tile("one", 39.5, 116.5, 2.0, 2.0), Tile("two", 38.5, 115.0, 2.0, 2.0))
PM25, AQI_US, AQI_CN, PM10 = range(4)

# How schema version 3 kept things: hours as text, a note per series of when its history was last read.
VERSION_3 = """
CREATE TABLE places (place_id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, level TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, parent_id TEXT, parent_name TEXT, url_key TEXT,
    crowdsource INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
CREATE TABLE readings (place_id TEXT NOT NULL, data_hour TEXT NOT NULL, kind TEXT NOT NULL, standard TEXT NOT NULL,
    value REAL, source TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (place_id, data_hour, kind, standard)) WITHOUT ROWID;
CREATE TABLE snapshot_log (place_id TEXT NOT NULL, data_hour TEXT NOT NULL, kind TEXT NOT NULL, standard TEXT NOT NULL,
    value REAL NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (place_id, data_hour, kind, standard)) WITHOUT ROWID;
CREATE TABLE observed (place_id TEXT PRIMARY KEY, data_hour TEXT NOT NULL, readings TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE snapshots (id INTEGER PRIMARY KEY, data_hour TEXT NOT NULL, reference_time TEXT, fetched_at TEXT NOT NULL,
    places INTEGER NOT NULL, changed INTEGER NOT NULL, unchanged INTEGER NOT NULL);
CREATE TABLE history_checks (place_id TEXT NOT NULL, kind TEXT NOT NULL, standard TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (place_id, kind, standard)) WITHOUT ROWID;
CREATE TABLE wind (data_hour TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, speed10 REAL, dir10 REAL,
    speed100 REAL, dir100 REAL, PRIMARY KEY (data_hour, lat, lon)) WITHOUT ROWID;
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class FakeSource:
    """What the publisher answers, without the network."""

    def __init__(self) -> None:
        self.feed: dict[str, dict] = {}  # place_id -> {name, lat, lon, readings}
        self.looks = 0
        self.on_request = None  # called before every request for a rectangle, e.g. to move the clock
        self.history_points: list[dict] = []
        self.history_calls: list[tuple[str, str, str]] = []

    async def map_data(self, tile, standard: str, lang: str = "zh-Hans") -> list[dict]:
        if self.on_request:
            self.on_request()
        self.looks += 1
        rows = []
        for place_id, entry in self.feed.items():
            readings = []
            for key, value in entry["readings"].items():
                if key in ("aqi_us", "aqi_cn"):
                    if key == standard:
                        readings.append({"kind": "aqi", "value": str(value)})
                else:
                    readings.append({"kind": key, "value": str(value)})
            rows.append({
                "place": {
                    "place_id": place_id, "name": entry["name"], "lat": entry["lat"], "lon": entry["lon"],
                    "type": entry.get("type", "station"), "parent": entry.get("parent"), "url_key": entry.get("url_key"),
                },
                "latest": {"readings": readings},
            })
        return rows

    async def history(self, place_id: str, kind: str, standard: str, interval: str = "hourly") -> list[dict]:
        if self.on_request:
            self.on_request()
        self.history_calls.append((place_id, kind, standard))
        return self.history_points

    def add(
        self, place_id: str, name: str, lat: float, lon: float, pm25: float, aqi_us: float, type: str = "station",
        url_key: str | None = None,
    ) -> None:
        """A place in the feed. Its key on the publisher's site is Chinese unless one is given."""
        self.feed[place_id] = {
            "name": name, "lat": lat, "lon": lon, "type": type, "url_key": f"china/test/{place_id}" if url_key is None else url_key,
            "readings": {"pm25": pm25, "pm10": pm25 * 1.4, "aqi_us": aqi_us, "aqi_cn": aqi_us * 0.6, "co": 900.0},
        }

    def publish(self, place_id: str, pm25: float) -> None:
        """Hourly values of a place move on."""
        entry = self.feed[place_id]
        entry["readings"].update(pm25=pm25, pm10=pm25 * 1.4, aqi_us=pm25 * 3, aqi_cn=pm25 * 2)


def hours_of(place_id: str, series: int = PM25) -> list[str]:
    with db.connect() as con:
        return [to_key(row[0]) for row in con.execute(
            "SELECT hour FROM readings WHERE place_id = ? AND series = ? ORDER BY hour", (place_id, series)
        )]


def values_of(place_id: str, series: int = PM25) -> dict[str, float]:
    with db.connect() as con:
        return {
            to_key(row[0]): row[1] / 10 for row in con.execute(
                "SELECT hour, value FROM readings WHERE place_id = ? AND series = ? ORDER BY hour", (place_id, series)
            )
        }


def through_of(place_id: str, series: int = PM25) -> str | None:
    with db.connect() as con:
        hour = con.execute("SELECT through FROM progress WHERE place_id = ? AND series = ?", (place_id, series)).fetchone()
    return to_key(hour[0]) if hour and hour[0] is not None else None


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        db.init()
        self.clock = MONDAY
        self._real_now, self._real_tiles = module.utcnow, module.TILES
        module.utcnow = lambda: self.clock
        module.TILES = TWO_TILES
        self.source = FakeSource()
        self.http = httpx.AsyncClient()
        self.collector = Collector(self.http)
        self.collector.air = self.source
        self.collector._reach = to_num("2026-12-09T06:00Z")  # the history is known to reach 06:00

    async def asyncTearDown(self) -> None:
        module.utcnow, module.TILES = self._real_now, self._real_tiles
        await self.http.aclose()

    def feed_three(self) -> None:
        self.source.add("a", "甲", 39.9, 116.4, 40.0, 140.0)
        self.source.add("b", "乙", 39.1, 117.2, 30.0, 90.0)
        self.source.add("c", "丙", 38.0, 114.5, 80.0, 230.0)

    async def tick(self, collector: Collector | None = None) -> None:
        """Do what the loop does at one moment, and let what it starts finish."""
        collector = collector or self.collector
        collector._tick()
        await asyncio.gather(*list(collector._tasks))

    async def seen_once(self) -> None:
        """A first look: every place is remembered, nothing is filed yet."""
        await self.collector.look()
        for place_id in ("a", "b", "c"):
            self.source.publish(place_id, 50.0)

    # -- looks -------------------------------------------------------------

    async def test_a_look_files_what_changed_since_the_last_one_under_the_hour_that_is_ending(self) -> None:
        self.feed_three()
        await self.collector.look()  # 16:20, asked for by hand
        self.assertEqual(self.source.looks, 4)
        # A place seen for the first time is only remembered: there is no telling which hour its readings are.
        self.assertEqual(hours_of("a"), [])
        self.source.publish("a", 55.0)
        self.source.publish("c", 60.0)
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z"])  # the hour that is ending
        self.assertEqual(hours_of("a", AQI_US), ["2026-12-09T15:00Z"])
        self.assertEqual(hours_of("a", AQI_CN), ["2026-12-09T15:00Z"])
        self.assertEqual(hours_of("a", PM10), ["2026-12-09T15:00Z"])
        self.assertEqual(hours_of("b"), [])  # 乙 has not published the hour: it keeps what it had
        self.assertEqual(values_of("a"), {"2026-12-09T15:00Z": 55.0})
        look = self.collector.status["last_look"]
        self.assertEqual(
            (look["data_hour"], look["places"], look["changed"], look["pending"]), ("2026-12-09T15:00Z", 3, 2, round(1 / 3, 4))
        )
        with db.connect() as con:
            # only what the page shows is stored; the other pollutants just help tell a change
            self.assertEqual(con.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 8)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM snapshot_log").fetchone()[0], 8)
            self.assertEqual(con.execute("SELECT changed, unchanged FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()[:], (2, 1))

    async def test_a_look_that_runs_over_the_end_of_the_hour_stays_under_the_hour_that_was_ending(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()  # all three have published the hour that ends at 17:00
        self.source.publish("a", 70.0)
        self.source.publish("b", 71.0)
        self.source.publish("c", 72.0)
        self.clock = MONDAY.replace(hour=17, minute=59)
        moves = [dt.timedelta(minutes=1)] * 4  # every request takes a minute: 18:00, 18:01, 18:02, 18:03
        self.source.on_request = lambda: setattr(self, "clock", self.clock + moves.pop(0)) if moves else None
        await self.collector.look()
        self.source.on_request = None
        self.assertEqual(self.clock, MONDAY.replace(hour=18, minute=3))  # most of it was read after the hour
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z", "2026-12-09T16:00Z"])  # and all of it belongs to the hour that was ending
        self.assertEqual(values_of("a"), {"2026-12-09T15:00Z": 50.0, "2026-12-09T16:00Z": 70.0})
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 3)  # one filing per look

    async def test_the_same_readings_at_the_next_hour_are_left_to_a_history_read(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()
        self.assertEqual(hours_of("b"), ["2026-12-09T15:00Z"])
        self.source.publish("a", 61.0)
        self.clock += dt.timedelta(hours=1)  # 17:59: only 甲 has new readings
        await self.collector.look()
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z", "2026-12-09T16:00Z"])
        self.assertEqual(hours_of("b"), ["2026-12-09T15:00Z"])  # not the same value again under the next hour

    async def test_the_loop_looks_once_an_hour_before_the_hour_turns(self) -> None:
        self.feed_three()
        for moment in (MONDAY.replace(minute=46, second=3), MONDAY.replace(hour=17, second=3), MONDAY.replace(hour=17, minute=46, second=3)):
            self.clock = moment
            await self.tick()
        self.assertEqual(self.source.looks, 0)  # no look is due before the 47th minute
        self.clock = MONDAY.replace(hour=17, minute=47, second=3)
        await self.tick()
        await self.tick()  # the loop comes round again in the same minute
        self.assertEqual(self.source.looks, 4)  # once
        self.clock = MONDAY.replace(hour=18, minute=47, second=3)
        await self.tick()
        self.assertEqual(self.source.looks, 8)  # and once in the next hour

    async def test_a_look_asked_for_by_hand_files_nothing_twice(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()
        looks = self.source.looks
        await self.collector.look()  # asked for by hand a moment later
        self.assertEqual(self.source.looks, looks + 4)
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z"])

    def eight_rectangles(self) -> tuple[Tile, ...]:
        return tuple(Tile(f"t{number}", 39.0, 116.0 + number * 0.1, 0.1, 0.1) for number in range(8))

    @staticmethod
    async def failing(tile, standard, lang, rows, names) -> list:
        """Nothing for the rectangles in ``names``, what the source would have said for the rest."""
        if tile.name in names:
            raise RuntimeError("502 Bad Gateway")
        return rows

    def answering(self, answer) -> None:
        """Let the source answer through ``answer(tile, standard, lang, rows)``, which gets what it would have said."""
        said = self.source.map_data

        async def map_data(tile, standard, lang="zh-Hans"):
            return await answer(tile, standard, lang, await said(tile, standard, lang))

        self.source.map_data = map_data

    async def test_a_look_goes_on_past_rectangles_the_source_does_not_answer(self) -> None:
        """Five rectangles in a row that failed used to end the look, and with it the hour
        (2026-12-21: 73 of 2,690 places came back). The look steps back once and reads on;
        what it could not read is what the next look reads."""
        self.feed_three()
        await self.seen_once()
        for place_id in "abc":
            self.source.publish(place_id, 50.0)
        failing = {f"t{number}" for number in range(1, 6)}
        self.answering(lambda tile, standard, lang, rows: self.failing(tile, standard, lang, rows, failing))
        with mock.patch.object(module, "LOOK_REST", dt.timedelta(0)):
            unread, seen = await self.collector.look(tiles=self.eight_rectangles())
        self.assertEqual([tile.name for tile in unread], ["t1", "t2", "t3", "t4", "t5"])
        self.assertEqual(seen, {"a", "b", "c"})
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z"])
        look = self.collector.status["last_look"]
        self.assertEqual((look["places"], look["failed_rectangles"], look["paused"]), (3, 5, False))
        self.assertFalse(self.collector.resting())

    async def test_a_look_that_reads_nothing_gives_up_at_once_and_leaves_the_source_alone(self) -> None:
        self.feed_three()
        self.answering(lambda tile, standard, lang, rows: self.failing(tile, standard, lang, rows, {tile.name}))
        self.clock = MONDAY.replace(minute=54)
        unread, seen = await self.collector.look(tiles=self.eight_rectangles())
        self.assertEqual((len(unread), seen, self.source.looks), (8, set(), 5))  # five in a row, then no more
        look = self.collector.status["last_look"]
        self.assertEqual((look["places"], look["failed_rectangles"], look["paused"]), (0, 8, True))
        self.assertTrue(self.collector.resting())

    async def test_what_a_look_could_not_read_is_read_again_right_away(self) -> None:
        self.feed_three()
        await self.seen_once()
        for place_id in "abc":
            self.source.publish(place_id, 50.0)
        misses: Counter = Counter()

        async def answer(tile, standard, lang, rows):  # the second rectangle fails the first time, both standards
            if tile.name == "two" and not misses[tile.name]:  # the first standard that is asked for is not answered
                misses[tile.name] += 1
                raise RuntimeError("502 Bad Gateway")
            return rows

        self.answering(answer)
        with mock.patch.object(module, "LOOK_AGAIN_PAUSE", dt.timedelta(0)):
            look = await self.collector.look_again(deadline=self.clock + dt.timedelta(hours=1))
        self.assertEqual((look["places"], look["changed"], look["failed_rectangles"], look["passes"]), (3, 3, 0, 2))
        self.assertEqual(self.source.looks, 9)  # the first sight's four, three requests, then the two of the rectangle that had failed
        self.assertEqual([hours_of(place_id) for place_id in "abc"], [["2026-12-09T15:00Z"]] * 3)

    async def test_rectangles_that_answer_with_nothing_are_read_again(self) -> None:
        """The source answered every rectangle without a reading, and nothing failed
        (2026-12-19: 175 of 2,693 places came back). That is not a reading of them:
        they are read again right away, and what is filed then is filed once."""
        self.feed_three()
        await self.seen_once()
        for place_id in "abc":
            self.source.publish(place_id, 50.0)
        calls: Counter = Counter()

        async def answer(tile, standard, lang, rows):
            calls[tile.name] += 1
            return [] if calls[tile.name] <= 2 else rows  # nothing the first time each rectangle is asked

        self.answering(answer)
        with mock.patch.object(module, "LOOK_AGAIN_PAUSE", dt.timedelta(0)):
            look = await self.collector.look_again(deadline=self.clock + dt.timedelta(hours=1))
        self.assertEqual((look["places"], look["changed"], look["failed_rectangles"], look["passes"]), (3, 3, 0, 2))
        self.assertEqual([hours_of(place_id) for place_id in "abc"], [["2026-12-09T15:00Z"]] * 3)

    async def test_a_rectangle_no_place_is_known_in_is_not_read_again(self) -> None:
        """The grid has rectangles over the sea, and over countries that are not
        collected: they always answer without a reading, and that is no failure
        to read again, nor a rectangle that could not be read."""
        self.feed_three()
        await self.collector.look()  # a first sight
        for place_id in "abc":
            self.source.publish(place_id, 50.0)

        async def answer(tile, standard, lang, rows):
            return [] if tile.name == "sea" else rows

        self.answering(answer)
        sea = Tile("sea", 30.0, 125.0, 1.8, 1.8)
        with mock.patch.object(module, "TILES", TWO_TILES + (sea,)), mock.patch.object(module, "LOOK_AGAIN_PAUSE", dt.timedelta(0)):
            look = await self.collector.look_again(deadline=self.clock + dt.timedelta(hours=1))
        self.assertEqual((look["places"], look["changed"], look["failed_rectangles"]), (3, 3, 0))
        self.assertNotIn("passes", look)
        self.assertEqual(self.source.looks, 10)  # the first sight's four, then each rectangle once in both standards

    async def test_what_was_read_is_not_read_again(self) -> None:
        """A rectangle that answered with little is not read a second time: a second
        reading, minutes later, brings the reading of the hour that is ending for the
        places that have moved on, and would file it under the hour before."""
        self.feed_three()
        await self.collector.look()  # a first sight: every place is remembered with what it shows
        self.source.publish("a", 50.0)  # the other two have not

        async def answer(tile, standard, lang, rows):  # each rectangle answers with one place only
            return [row for row in rows if row["place"]["place_id"] == ("a" if tile.name == "one" else "c")]

        self.answering(answer)
        with mock.patch.object(module, "LOOK_AGAIN_PAUSE", dt.timedelta(0)):
            look = await self.collector.look_again(deadline=self.clock + dt.timedelta(hours=1))
        self.assertEqual((look["places"], look["changed"], look["failed_rectangles"]), (2, 1, 0))  # little was filed, and that is left to a history read
        self.assertNotIn("passes", look)
        self.assertEqual([hours_of(place_id) for place_id in "abc"], [["2026-12-09T15:00Z"], [], []])

    async def test_no_second_look_once_the_hour_is_about_to_turn(self) -> None:
        """From about :54 the first places show the reading of the hour that is ending:
        a look then would file it under the hour before."""
        self.feed_three()
        await self.seen_once()
        self.answering(lambda tile, standard, lang, rows: self.failing(tile, standard, lang, rows, {"two"}))
        self.clock = MONDAY.replace(minute=53, second=20)  # the look must be over by 16:53:30
        look = await self.collector.look_again(deadline=look_ends(self.clock))
        self.assertNotIn("passes", look)
        self.assertEqual((look["failed_rectangles"], self.source.looks), (1, 7))  # the first sight's four, then three

    async def test_a_restart_carries_on_instead_of_starting_over(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59, second=0)
        await self.collector.look()
        again = Collector(self.http)  # the service starts again half a minute later
        again.air = self.source
        looks = self.source.looks
        self.clock += dt.timedelta(seconds=30)  # 16:59:30: inside the hour of the look that just ran
        await self.tick(again)
        self.assertEqual(self.source.looks, looks)  # it is not done a second time
        self.clock = MONDAY.replace(hour=17, minute=47, second=3)
        await self.tick(again)
        self.assertEqual(self.source.looks, looks + 4)  # the next one is

    async def test_a_place_that_is_somebodys_parent_is_not_collected(self) -> None:
        self.feed_three()
        self.source.add("d", "丁区", 39.5, 117.0, 35.0, 110.0, type="sublocality_level_1")
        self.source.feed["a"]["parent"] = {"place_id": "d", "name": "丁区"}  # the site lists 甲 as one of 丁区's stations
        await self.collector.look()
        self.source.publish("a", 51.0)
        self.source.publish("d", 36.0)
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()
        self.assertEqual(hours_of("d"), [])  # an average of finer places: those are collected instead
        self.assertEqual(hours_of("a"), ["2026-12-09T15:00Z"])
        self.assertEqual(db_level("d"), "district")

    async def test_a_place_outside_china_is_not_collected(self) -> None:
        # The rectangles of the north and the south also answer with places of the countries around China.
        self.feed_three()
        self.source.add("x", "乌兰巴托", 47.9, 106.9, 20.0, 70.0, url_key="mongolia/ulaanbaatar/x")
        self.source.add("hk", "香港", 22.4, 114.1, 15.0, 55.0, type="administrative_area_level_1", url_key="")
        self.source.add("k", "中区", 22.28, 114.15, 15.0, 55.0, url_key="")  # Hong Kong carries no key: known by what is above it
        self.source.feed["k"]["parent"] = {"place_id": "hk", "name": "香港"}
        await self.collector.look()
        for place_id in ("a", "b", "c", "x", "k"):
            self.source.publish(place_id, 50.0)
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()
        self.assertEqual(hours_of("x"), [])
        self.assertEqual(hours_of("k"), ["2026-12-09T15:00Z"])
        self.assertEqual(self.collector.status["last_look"]["places"], 4)
        with db.connect() as con:
            self.assertEqual(db.field_point_ids(con), ["a", "b", "c", "k"])
            self.assertNotIn("x", {row[0] for row in con.execute("SELECT place_id FROM observed")})
            self.assertNotIn("x", {row[0] for row in con.execute("SELECT place_id FROM places")})  # not even kept

    # -- history -----------------------------------------------------------

    async def test_history_is_read_once_and_then_only_what_is_new(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)  # the look of the hour
        await self.collector.look()
        self.source.history_points = [{"time": "2026-12-09 02:00", "value": "70"}]  # the publisher names an hour by its end: this is 01:00
        await self.collector.backfill()
        # every series of every place is read once, PM2.5 of all places first
        self.assertEqual(len(self.source.history_calls), 12)
        self.assertEqual([call[1] for call in self.source.history_calls[:3]], ["pm25"] * 3)
        self.assertEqual([call[1:] for call in self.source.history_calls[3:6]], [("aqi", "aqi_us")] * 3)
        self.assertEqual(through_of("a"), "2026-12-09T01:00Z")
        self.assertEqual(through_of("c", PM10), "2026-12-09T01:00Z")
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 12)  # complete as far as the history goes: not asked again

        self.clock += dt.timedelta(hours=7)  # 23:27: the history has seven more hours by now
        self.source.history_points = [{"time": f"2026-12-09 {hour + 1:02d}:00", "value": str(60 + hour)} for hour in range(1, 9)]
        await self.collector.probe_history()  # asking one place tells how far it has got
        self.assertEqual(to_key(self.collector._reach), "2026-12-09T08:00Z")
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 25)  # twelve, one to ask, twelve
        self.assertEqual(through_of("a"), "2026-12-09T08:00Z")

    async def test_the_history_is_the_authority_for_the_hours_it_covers(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)  # the look of the hour
        await self.collector.look()
        self.assertEqual(values_of("a"), {"2026-12-09T15:00Z": 50.0})
        self.source.history_points = [{"time": "2026-12-09 14:00", "value": "40"}, {"time": "2026-12-09 15:00", "value": "41"}]  # about 13:00 and 14:00
        await self.collector.backfill(limit=1)
        self.assertEqual(values_of("a"), {"2026-12-09T13:00Z": 40.0, "2026-12-09T14:00Z": 41.0, "2026-12-09T15:00Z": 50.0})
        self.assertEqual(through_of("a"), "2026-12-09T15:00Z")  # the history reaches 14:00, the feed had 15:00

    async def test_a_gap_left_by_the_feed_is_what_a_history_read_is_for(self) -> None:
        self.feed_three()
        await self.seen_once()
        self.clock = MONDAY.replace(minute=59)  # the look of the hour
        await self.collector.look()
        self.source.history_points = [{"time": "2026-12-09 15:00", "value": "44"}]  # about 14:00
        await self.collector.backfill()
        self.clock += dt.timedelta(hours=1)  # 17:59: 乙 does not publish
        self.source.publish("a", 61.0)
        self.source.publish("c", 62.0)
        await self.collector.look()
        self.clock += dt.timedelta(hours=1)  # 18:59: all three publish again
        self.source.publish("a", 71.0)
        self.source.publish("b", 72.0)
        self.source.publish("c", 73.0)
        await self.collector.look()
        self.assertEqual(hours_of("b"), ["2026-12-09T14:00Z", "2026-12-09T15:00Z", "2026-12-09T17:00Z"])
        self.assertEqual(through_of("a"), "2026-12-09T17:00Z")  # every hour since the last watermark is there
        self.assertEqual(through_of("b"), "2026-12-09T15:00Z")  # 16:00 is missing: the watermark stays

        self.clock += dt.timedelta(hours=18)  # 12:27 next day: the history has had 16:00 for six hours
        self.source.history_points = [  # about 14:00 to 23:00; the last of them is named by midnight of the next day
            {"time": (MONDAY.replace(hour=0) + dt.timedelta(hours=hour + 1)).strftime("%Y-%m-%d %H:%M"), "value": str(30 + hour)}
            for hour in range(14, 24)
        ]
        await self.collector.probe_history()
        self.source.history_calls.clear()
        await self.collector.backfill()
        # The history has nine more hours for every series now: the hole of 乙, and the
        # real-time hours of all three, which it is the authority for.
        self.assertEqual(len(self.source.history_calls), 12)
        self.assertEqual((through_of("a"), through_of("b")), ("2026-12-09T23:00Z", "2026-12-09T23:00Z"))
        self.assertEqual(values_of("b"), {
            "2026-12-09T14:00Z": 44.0, "2026-12-09T15:00Z": 45.0,
        } | {f"2026-12-09T{hour:02d}:00Z": float(30 + hour) for hour in range(16, 24)})
        self.assertEqual(values_of("a"), {f"2026-12-09T{hour:02d}:00Z": float(30 + hour) for hour in range(14, 24)})
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 12)  # and nothing is asked again until the history moves on

    async def test_a_place_that_publishes_late_is_set_right_by_the_history(self) -> None:
        self.feed_three()
        self.clock = MONDAY.replace(minute=59)
        await self.collector.look()  # 16:59: every place is remembered with what it shows
        self.clock += dt.timedelta(hours=1)
        self.source.publish("a", 61.0)  # 甲 and 丙 publish the reading of the hour that ended at 17:00
        self.source.publish("c", 62.0)
        await self.collector.look()  # 17:59: 乙 still shows what it showed, it has not published that hour
        self.assertEqual(hours_of("b"), [])
        self.clock += dt.timedelta(hours=1)  # 18:59: 甲 and 丙 are on time again, 乙 is an hour late
        self.source.publish("a", 81.0)
        self.source.publish("c", 82.0)
        self.source.publish("b", 63.0)  # this is 乙's reading of the hour that ended at 17:00
        await self.collector.look()
        self.assertEqual(values_of("b"), {"2026-12-09T17:00Z": 63.0})  # filed by the clock: an hour off for 乙
        self.source.history_points = [  # the history of these places: 70 at 16:00, 71 at 17:00, nothing later
            {"time": "2026-12-09 17:00", "value": "70"}, {"time": "2026-12-09 18:00", "value": "71"},
        ]
        await self.collector.backfill()
        # What the history covers is what it says: 乙's late reading is no longer under 17:00, and its
        # reading of 16:00, which no look ever saw, is there. Real-time readings of hours the history
        # has not reached would stay, provisionally, until it does.
        self.assertEqual(
            {place: values_of(place) for place in "abc"},
            {place: {"2026-12-09T16:00Z": 70.0, "2026-12-09T17:00Z": 71.0} for place in "abc"},
        )
        with db.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM readings WHERE source = ?", (db.FEED,)).fetchone()[0], 0)

    async def test_a_series_the_history_has_nothing_for_is_asked_again_the_next_day(self) -> None:
        self.feed_three()
        await self.collector.look()
        self.source.history_points = []
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 3)  # PM2.5 of the three places; nothing there, so the rest waits too
        self.assertEqual(through_of("a"), None)
        self.assertEqual(through_of("a", PM10), None)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 3)
        self.clock += dt.timedelta(hours=24, minutes=5)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 6)
        self.source.history_points = [{"time": "2026-12-09 11:00", "value": "20"}]  # about 10:00
        self.clock += dt.timedelta(hours=24, minutes=5)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 18)  # now there is something: the other series follow
        self.assertEqual(through_of("a", AQI_US), "2026-12-09T10:00Z")

    async def test_a_read_that_gains_nothing_waits_longer_each_time(self) -> None:
        self.feed_three()
        await self.collector.look()
        self.collector._reach = to_num("2026-12-09T20:00Z")
        # The history of these places is far behind that of the others.
        self.source.history_points = [{"time": "2026-12-09 01:00", "value": "70"}]
        await self.collector.backfill()
        calls = len(self.source.history_calls)
        self.clock += dt.timedelta(minutes=30)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls)  # never twice within the hour
        self.clock += dt.timedelta(minutes=31)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls + 12)  # still six hours behind what the history has
        self.clock += dt.timedelta(hours=1, minutes=2)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls + 12)  # that one gained nothing: two hours now
        self.clock += dt.timedelta(hours=1, minutes=2)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls + 24)

    async def test_a_series_behind_is_not_asked_again_until_the_history_has_moved_on(self) -> None:
        self.feed_three()
        await self.collector.look()
        self.collector._reach, self.collector._reach_at = to_num("2026-12-09T12:00Z"), MONDAY  # it moved on just now
        self.source.history_points = [{"time": "2026-12-09 02:00", "value": "70"}]  # about 01:00
        await self.collector.backfill()
        calls = len(self.source.history_calls)
        self.assertEqual(through_of("a"), "2026-12-09T01:00Z")  # these places' own history is far behind
        self.clock += dt.timedelta(hours=2)
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls)  # nothing has moved on since: they would bring the same
        self.source.history_points = [{"time": f"2026-12-09 {hour + 1:02d}:00", "value": str(30 + hour)} for hour in range(1, 21)]
        await self.collector.probe_history()
        self.assertEqual((to_key(self.collector._reach), self.collector._reach_at), ("2026-12-09T20:00Z", self.clock))
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), calls + 13)  # one to ask, then every series behind
        self.assertEqual(through_of("a"), "2026-12-09T20:00Z")

    async def test_history_reads_stop_at_their_deadline_and_the_next_pass_goes_on_from_there(self) -> None:
        self.feed_three()
        await self.collector.look()
        self.source.history_points = [{"time": "2026-12-09 02:00", "value": "70"}]
        self.source.on_request = lambda: setattr(self, "clock", self.clock + dt.timedelta(minutes=10))  # every request takes ten minutes
        await self.collector.backfill(deadline=self.clock + dt.timedelta(minutes=25))
        job = self.collector.status["jobs"]["backfill"]
        self.assertEqual((job["done"], job["total"]), (3, 12))  # out of time after three
        await self.collector.backfill()
        self.assertEqual(len(self.source.history_calls), 12)  # the next pass reads the nine that are still due

    async def test_history_reads_step_aside_for_the_looks(self) -> None:
        self.feed_three()
        await self.collector.look()
        self.source.history_points = [{"time": "2026-12-09 02:00", "value": "70"}]
        # In the quarter minute before the look due at 16:47, with a clock that runs.
        base = [MONDAY.replace(minute=46, second=45, microsecond=200_000)]
        started = time.monotonic()
        module.utcnow = lambda: base[0] + dt.timedelta(seconds=time.monotonic() - started)
        reads = []
        self.source.on_request = lambda: reads.append(module.utcnow().strftime("%H:%M:%S"))
        reading = asyncio.create_task(self.collector.backfill())
        await asyncio.sleep(0.1)
        self.assertEqual(self.source.history_calls, [])  # nothing just before a look
        self.collector._looking = True
        await asyncio.sleep(0.1)
        self.assertEqual(self.source.history_calls, [])  # nor while it runs
        base[0] += dt.timedelta(minutes=4)  # the look takes four minutes over the whole country
        self.collector._looking = False
        await reading
        self.source.on_request = None
        self.assertEqual((len(self.source.history_calls), reads[0][:6]), (12, "16:50:"))  # only once the look is over

    # -- wind --------------------------------------------------------------

    def fake_grid(self) -> list[dict]:
        """Answer the wind reads without the network, and note what each one asks for."""
        asked: list[dict] = []

        async def fake_grid(client, points, **when):
            callbacks = {name: when.pop(name) for name in ("on_progress", "on_wait", "on_rows") if name in when}
            when.pop("done", None)
            when.pop("deadline", None)
            asked.append(when)
            self.clock += dt.timedelta(minutes=9)
            rows = [("2026-12-09T10:00Z", points[0][0], points[0][1], 3.0, 90.0, 5.0, 95.0)]
            callbacks["on_rows"](rows)  # what was read is stored as it comes
            callbacks["on_progress"](1, 1)
            return rows

        self._real_grid = module.open_meteo.fetch_grid
        self.addCleanup(setattr, module.open_meteo, "fetch_grid", self._real_grid)
        module.open_meteo.fetch_grid = fake_grid
        return asked

    async def test_the_wind_reads_only_the_hours_since_the_last_time(self) -> None:
        asked = self.fake_grid()
        await self.collector.refresh_wind()
        self.assertEqual(asked[0], {"past_hours": 72, "forecast_hours": module.WIND_FORECAST_HOURS})
        job = self.collector.status["jobs"]["wind"]
        expected_chunks = math.ceil(sum(len(grid) for grid in module.wind_points()) / module.open_meteo.CHUNK)
        self.assertEqual((job["done"], job["total"]), (expected_chunks, expected_chunks))
        self.clock += dt.timedelta(hours=12)  # 04:20 next day: a slot's worth of hours later
        await self.collector.refresh_wind()
        self.assertEqual(asked[1], {"past_hours": 18, "forecast_hours": module.WIND_FORECAST_HOURS})  # twelve new hours and six revised ones

    async def test_a_wind_read_stops_at_its_deadline_and_the_next_one_goes_on_from_there(self) -> None:
        seen = []
        real = module.open_meteo.fetch_grid

        async def cut_short(client, points, **when):
            seen.append((when["done"], when["deadline"]))
            when["on_rows"]([("2026-12-09T10:00Z", *points[when["done"]], 3.0, 90.0, 5.0, 95.0)])
            when["on_progress"](1, 35)
            raise module.open_meteo.OutOfTime("the time for this read is over")

        module.open_meteo.fetch_grid = cut_short
        self.addCleanup(setattr, module.open_meteo, "fetch_grid", real)
        await self.collector.refresh_wind(deadline=module.utcnow() + dt.timedelta(minutes=8))
        job = self.collector.status["jobs"]["wind"]
        self.assertIn("下次接着读", job["message"])
        self.assertLess(seen[0][1], time.monotonic() + 8 * 60 + 1)  # a moment on the clock of the monotonic kind
        await self.collector.refresh_wind(deadline=module.utcnow() + dt.timedelta(minutes=8))
        self.assertEqual(seen[1][0], 100)  # the read was not counted as done: the next one starts after the hundred points it stored
        with db.connect() as con:
            self.assertIsNone(db.get_setting(con, "wind_through"))

    async def test_a_restart_inside_the_slot_hour_does_not_read_the_wind_again(self) -> None:
        self.fake_grid()
        self.clock = MONDAY.replace(hour=23, minute=50)
        await self.collector.refresh_wind()  # asked for by hand, ten minutes before the slot
        again = Collector(self.http)  # the service starts again at two minutes past midnight
        again.air = self.source
        self.clock = MONDAY.replace(hour=0) + dt.timedelta(days=1, minutes=6)
        await self.tick(again)
        self.assertNotIn("wind", again.status["jobs"])  # the grid over the whole country is there; the next slot reads again
        self.clock += dt.timedelta(hours=12)  # 12:06
        await self.tick(again)
        self.assertEqual(again.status["jobs"]["wind"]["state"], "done")

    async def test_the_wind_is_read_at_startup_while_the_country_grid_is_incomplete(self) -> None:
        with db.connect() as con:
            db.replace_wind(con, [(to_num("2026-12-09T10:00Z"), 40.0, 116.0, 3.0, 90.0, 5.0, 95.0)])  # a read that was cut short
        self.fake_grid()
        self.collector.read_wind_at_start()
        self.assertEqual(self.collector.status["jobs"]["wind"]["state"], "running")
        await asyncio.gather(*list(self.collector._tasks))
        self.assertEqual(self.collector.status["jobs"]["wind"]["state"], "done")
        with db.connect() as con:  # the grid over the whole country is read up to now: a start waits for the next slot
            db.replace_wind(con, [(to_num("2026-12-09T10:00Z"), 30.0 + n / 100, 110.0, 3.0, 90.0, 5.0, 95.0) for n in range(2560)])
        again = Collector(self.http)
        again.air = self.source
        again.read_wind_at_start()
        self.assertNotIn("wind", again.status["jobs"])

    async def test_a_first_read_that_was_cut_short_goes_on_where_it_stopped(self) -> None:
        seen = []
        real = module.open_meteo.fetch_grid

        async def cut_short(client, points, **when):
            seen.append(when["done"])
            when["on_rows"]([("2026-12-09T10:00Z", *points[when["done"]], 3.0, 90.0, 5.0, 95.0)])
            when["on_progress"](1, 2)
            if len(seen) == 1:
                raise RuntimeError("the service was stopped")

        module.open_meteo.fetch_grid = cut_short
        self.addCleanup(setattr, module.open_meteo, "fetch_grid", real)
        with self.assertRaises(RuntimeError):
            await self.collector.refresh_wind()
        again = Collector(self.http)  # starting again
        again.air = self.source
        await again.refresh_wind()
        self.assertEqual(seen, [0, 100])  # the second read starts after the hundred points of the first
        await again.refresh_wind()
        self.assertEqual(seen, [0, 100, 0])  # a complete read was made since: the next one starts over


def city_node(place_id: str) -> dict:
    """A city of the kind the daily history is read for."""
    return {
        "place_id": place_id, "name": place_id * 2, "type": "city", "level": "city",
        "lat": 30.0, "lon": 120.0, "parent_id": None, "parent_name": None,
        "url_key": f"china/test/{place_id}", "crowdsource": 0,
        "first_seen": "2026-12-09T00:00:00Z", "last_seen": "2026-12-09T00:00:00Z",
    }


class DailySource(FakeSource):
    """The publisher's daily history: two days for every city, except for those it is down for."""

    def __init__(self) -> None:
        super().__init__()
        self.down: set[str] = set()
        self.daily_calls: list[tuple[str, str, str]] = []

    async def history(self, place_id, kind, standard, interval="hourly") -> list[dict]:
        if interval != "daily":
            return []
        if self.on_request:
            self.on_request()
        if place_id in self.down:
            raise RuntimeError("HTTP 503 Service Unavailable")
        self.daily_calls.append((place_id, kind, standard))
        return [{"time": "2026-12-01T00:00:00Z", "value": "33.3"}, {"time": "2026-12-02", "value": "44.4"}]


class CityDailyHistoryTests(unittest.IsolatedAsyncioTestCase):
    """The source's daily history of the cities, read over as many runs as it takes."""

    one_city = [("pm25", "aqi_us"), ("aqi", "aqi_us"), ("aqi", "aqi_cn"), ("pm10", "aqi_us")]  # what is asked of each city

    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        db.init()
        self.clock = MONDAY
        self._real_now, self._real_sleep = module.utcnow, module.asyncio.sleep
        module.utcnow = lambda: self.clock
        with db.connect() as con:
            db.upsert_places(con, [city_node(place_id) for place_id in ("x", "y", "z")])
        self.source = DailySource()
        self.http = httpx.AsyncClient()
        self.collector = Collector(self.http)
        self.collector.air = self.source

    async def asyncTearDown(self) -> None:
        module.utcnow, module.asyncio.sleep = self._real_now, self._real_sleep
        await self.http.aclose()

    def stored(self) -> dict[str, list[int]]:
        with db.connect() as con:
            return {
                city_id: [row[0] for row in con.execute("SELECT DISTINCT day FROM city_daily WHERE city_id = ?", (city_id,))]
                for city_id in ("x", "y", "z")
            }

    def progress(self) -> tuple[list[str], dict]:
        """Which cities' daily history has been read, and which failed how often."""
        with db.connect() as con:
            done = json.loads(db.get_setting(con, "daily_history_done") or "[]")
            return done, json.loads(db.get_setting(con, "daily_history_failed") or "{}")

    async def test_every_city_is_read_once_for_every_series_and_never_again(self) -> None:
        await self.collector.backfill_city_daily_history()
        self.assertEqual(self.source.daily_calls, [(place_id, *asked) for place_id in "xyz" for asked in self.one_city])
        self.assertEqual(self.stored(), {place_id: [20261201, 20261202] for place_id in "xyz"})
        self.assertEqual(self.progress(), (["x", "y", "z"], {}))
        self.assertFalse(self.collector._city_history_pending)  # the loop does not start it again
        self.source.daily_calls.clear()
        restarted = Collector(self.http)  # nor does the next start, which only knows what is in the database
        restarted.air = self.source
        await restarted.backfill_city_daily_history()
        self.assertEqual(self.source.daily_calls, [])
        self.assertEqual(restarted.status["jobs"]["dailyhistory"]["total"], 0)

    async def test_a_run_that_runs_out_of_time_goes_on_where_it_stopped(self) -> None:
        self.source.on_request = lambda: setattr(self, "clock", self.clock + dt.timedelta(minutes=1))  # a request takes a minute
        await self.collector.backfill_city_daily_history(deadline=MONDAY + dt.timedelta(minutes=6))
        self.assertEqual([place_id for place_id, _, _ in self.source.daily_calls], ["x"] * 4 + ["y"] * 4)
        self.assertEqual(self.progress(), (["x", "y"], {}))  # z was not started
        self.assertIn("时间用完", self.collector.status["jobs"]["dailyhistory"]["message"])
        self.assertTrue(self.collector._city_history_pending)  # there is something left to read
        self.source.daily_calls.clear()
        await self.collector.backfill_city_daily_history()
        self.assertEqual([place_id for place_id, _, _ in self.source.daily_calls], ["z"] * 4)
        self.assertEqual(self.stored(), {place_id: [20261201, 20261202] for place_id in "xyz"})
        self.assertEqual(self.progress(), (["x", "y", "z"], {}))
        self.assertFalse(self.collector._city_history_pending)

    async def test_a_city_that_cannot_be_read_is_asked_again_up_to_three_times_and_no_more(self) -> None:
        module.asyncio.sleep = fake_sleep  # the wait after a failure is not sat out
        self.source.down.add("y")
        for tries in (1, 2, 3):
            await self.collector.backfill_city_daily_history()
            self.assertEqual(self.progress(), (["x", "z"], {"y": tries}))
            self.assertEqual(self.stored()["y"], [])
            self.assertEqual(self.collector._city_history_pending, tries < 3)
        self.source.daily_calls.clear()
        self.source.down.clear()
        await self.collector.backfill_city_daily_history()
        self.assertEqual(self.source.daily_calls, [])  # given up on: it is not asked a fourth time

    async def test_a_city_that_comes_back_is_filled_in(self) -> None:
        module.asyncio.sleep = fake_sleep
        self.source.down.add("y")
        await self.collector.backfill_city_daily_history()
        self.assertEqual(self.stored()["y"], [])
        self.source.down.clear()
        self.source.daily_calls.clear()
        await self.collector.backfill_city_daily_history()
        self.assertEqual(self.source.daily_calls, [("y", *asked) for asked in self.one_city])  # only the one that failed
        self.assertEqual(self.stored()["y"], [20261201, 20261202])
        self.assertEqual(self.progress(), (["x", "y", "z"], {}))
        self.assertFalse(self.collector._city_history_pending)

    async def test_a_day_we_have_readings_for_is_not_taken_from_the_source(self) -> None:
        with db.connect() as con:
            db.record_city_daily(con, 20261201, {(0, "x"): (600.0, 30)})  # thirty readings that add up to 600
        await self.collector.backfill_city_daily_history()
        with db.connect() as con:
            rows = con.execute("SELECT series, value, src FROM city_daily WHERE city_id = 'x' AND day = 20261201 ORDER BY series").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(0, 20.0, 0), (1, 33.3, 1), (2, 33.3, 1), (3, 33.3, 1)])


async def fake_sleep(seconds: float) -> None:
    return None


class Storage(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        db.init()

    def test_unchanged_needs_a_reading_that_matches(self) -> None:
        values = {"pm25": 12.0, "aqi_us": 50.0, "co": 700.0}
        self.assertFalse(unchanged(values, None))
        self.assertTrue(unchanged(values, {"pm25": 12.0}))  # one reading is enough to leave the place to the next look
        self.assertTrue(unchanged(values, {"pm25": 12.0, "aqi_us": 50.0, "co": 700.0, "no2": 20.0}))
        self.assertFalse(unchanged(values, {"pm25": 12.0, "aqi_us": 51.0, "co": 700.0}))
        self.assertFalse(unchanged(values, {"no2": 20.0}))  # nothing in common: no way to tell

    def test_frames_keep_an_hour_nobody_captured_in_its_place(self) -> None:
        with db.connect() as con:
            db.replace_wind(con, [])
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", [
                (PM25, to_num("2026-12-09T10:00Z"), "a", 10, db.HISTORY),
                (PM25, to_num("2026-12-09T11:00Z"), "a", 25, db.HISTORY),
                (PM25, to_num("2026-12-09T14:00Z"), "a", 37, db.FEED),
                (PM25, to_num("2026-12-09T10:00Z"), "b", 90, db.HISTORY),
                (AQI_US, to_num("2026-12-09T10:00Z"), "a", 500, db.HISTORY),
            ])
            hours, data = db.frames(con, "2026-12-09T10:00Z", "2026-12-09T14:00Z", ["a", "b"], ["pm25", "aqi_us"])
        self.assertEqual(hours, ["2026-12-09T10:00Z", "2026-12-09T11:00Z", "2026-12-09T12:00Z", "2026-12-09T13:00Z", "2026-12-09T14:00Z"])
        self.assertEqual(data["pm25"].tolist(), [10, 90, 25, db.MISSING, db.MISSING, db.MISSING, db.MISSING, db.MISSING, 37, db.MISSING])
        self.assertEqual(data["aqi_us"].tolist()[:3], [500, db.MISSING, db.MISSING])
        with db.connect() as con:
            self.assertEqual(db.latest_hour(con), "2026-12-09T14:00Z")
            self.assertEqual(db.missing_hours(con, "2026-12-09T09:00Z", "2026-12-09T15:00Z"), ["2026-12-09T12:00Z", "2026-12-09T13:00Z"])

    def test_a_series_is_asked_for_only_what_the_history_can_still_give_it(self) -> None:
        now = MONDAY + dt.timedelta(hours=2)  # 18:20: the history reaches 04:00
        target = hour_key(now - dt.timedelta(hours=14))
        reach = to_num(target)
        read_at = lambda hours: epoch(now - dt.timedelta(hours=hours))  # noqa: E731
        with db.connect() as con:
            for series in range(4):
                # (what is complete through, when it was read last, what the history itself gave)
                db.set_progress(con, "a", series, reach, read_at(50), 0, reach)  # complete as far as the history reaches
                db.set_progress(con, "b", series, reach - 5, read_at(20), 0, reach - 5)  # less than six hours behind the history
                db.set_progress(con, "c", series, reach - 7, read_at(3), 0, reach - 7)  # a hole the history has
                db.set_progress(con, "d", series, None, 0)  # never read
                db.set_progress(con, "e", series, reach - 2, read_at(3), 0, reach - 20)  # real-time hours the history has reached since
                db.set_progress(con, "f", series, reach + 3, read_at(3), 0, reach)  # real-time hours newer than the history
        with db.connect() as con:
            self.assertEqual(
                db.history_tasks(con, list("abcdef"), target, now),
                # never read first, then the series with the older hole, whatever kind it is
                [("d", series) for series in range(4)] + [(place, series) for place in "ce" for series in range(4)],
            )
            summary = db.progress_summary(con, target)
            # b, c and e are not complete as far as the history reaches; d was never read.
            self.assertEqual((summary["series"], summary["unread"], summary["short"]), (24, 4, 12))
            for series in range(4):
                db.set_progress(con, "g", series, reach - 7, read_at(3), 1)  # read three hours ago, gained nothing; nothing from the history yet
            self.assertEqual(db.history_tasks(con, ["g"], target, now, since=now - dt.timedelta(hours=10)), [])  # the history has not moved on since
            self.assertEqual(db.history_tasks(con, ["g"], target, now), [("g", series) for series in range(4)])  # or it is not known when it did
            for series in range(4):
                db.set_progress(con, "g", series, reach - 7, read_at(17), 4)  # it has waited long enough, several times
            self.assertEqual(db.history_tasks(con, ["g"], target, now, since=now), [("g", series) for series in range(4)])
            for series in range(4):
                db.set_progress(con, "g", series, reach - 7, read_at(11), 1)  # read before the history moved on
            self.assertEqual(db.history_tasks(con, ["g"], target, now, since=now - dt.timedelta(hours=10)), [("g", series) for series in range(4)])

    def test_of_the_series_that_are_due_the_one_furthest_behind_is_read_first(self) -> None:
        """Read in the order of the kinds, the last kinds were never reached: PM2.5 of every place was due
        again before PM10 of any place had its turn. What decides now is how far behind a series is."""
        now = MONDAY + dt.timedelta(hours=2)
        target = hour_key(now - dt.timedelta(hours=14))
        reach = to_num(target)
        read_at = lambda hours: epoch(now - dt.timedelta(hours=hours))  # noqa: E731
        behind = {  # (what is complete through, when it was read last): every series of the place
            "a": (reach - 7, read_at(4)), "b": (reach - 60, read_at(50)), "c": (reach - 60, read_at(30)),
        }
        with db.connect() as con:
            for place_id, (through, fetched) in behind.items():
                for series in range(4):
                    db.set_progress(con, place_id, series, through, fetched, 0, through)
            for series in range(4):
                db.set_progress(con, "d", series, None, read_at(3), 1)  # asked three hours ago and nothing came: asked again tomorrow
            self.assertEqual(db.history_tasks(con, list("abcd"), target, now), [
                ("b", series) for series in range(4)]  # two and a half days behind, read longest ago
                + [("c", series) for series in range(4)]  # as far behind, read more recently
                + [("a", series) for series in range(4)])  # a week's hole, read four hours ago

    def test_a_schema_6_database_moves_its_history_to_the_hour_it_is_about(self) -> None:
        """Schema 6 kept the publisher's history under the hour it is named by, its end. The
        same reading was an hour apart in the history and in the real-time feed; what the
        history later replaced a real-time hour with was the hour before it."""
        hour = to_num("2026-12-09T15:00Z")
        with db.connect() as con:  # schema 7's tables, filled as schema 6 had them
            db.upsert_places(con, [_place("a", "station"), _place("b", "station")])
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", [
                (PM25, hour, "a", 150, db.FEED), (PM25, hour + 3, "a", 180, db.FEED),  # 15:00 and 18:00, filed by the clock
                (PM25, hour + 1, "a", 155, db.HISTORY), (PM25, hour + 2, "a", 165, db.HISTORY),  # named 16:00 and 17:00: about 15:00 and 16:00
                (AQI_US, hour + 1, "b", 500, db.HISTORY),  # named 16:00: about 15:00
            ])
            db.set_progress(con, "a", PM25, hour + 2, 7, 0, hour + 2)
            db.set_progress(con, "a", AQI_US, None, 0)
            db.set_progress(con, "b", AQI_US, hour + 1, 7, 0, hour + 1)
            db.set_setting(con, "history_reach", hour + 2)
            db.set_setting(con, "wind_through", hour)
            con.execute("PRAGMA user_version = 6")

        db.init()

        with db.connect() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            rows = con.execute("SELECT series, hour, place_id, value, source FROM readings ORDER BY series, place_id, hour").fetchall()
            self.assertEqual([tuple(row) for row in rows], [
                (PM25, hour, "a", 155, db.HISTORY),  # what the history has for 15:00 stands over what the feed filed
                (PM25, hour + 1, "a", 165, db.HISTORY),  # and for 16:00, where it used to go under 17:00
                (PM25, hour + 3, "a", 180, db.FEED),  # newer than the history: kept
                (AQI_US, hour, "b", 500, db.HISTORY),
            ])
            self.assertEqual(
                [tuple(row) for row in con.execute("SELECT place_id, series, through, given FROM progress ORDER BY place_id, series")],
                [("a", PM25, hour + 1, hour + 1), ("a", AQI_US, None, None), ("b", AQI_US, hour, hour)],
            )
            self.assertEqual(
                {row[0]: row[1] for row in con.execute("SELECT key, value FROM settings")},
                {"history_reach": str(hour + 1), "wind_through": str(hour)},  # the wind was always by the hour it is about
            )

    def test_a_reading_filed_under_the_wrong_hour_between_confirmed_hours_is_dropped(self) -> None:
        with db.connect() as con:
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", [
                (PM25, to_num("2026-12-09T13:00Z"), "a", 130, db.HISTORY),
                (PM25, to_num("2026-12-09T14:00Z"), "a", 140, db.FEED),  # the station has nothing for 14:00
                (PM25, to_num("2026-12-09T15:00Z"), "a", 150, db.FEED),
                (PM25, to_num("2026-12-09T16:00Z"), "a", 160, db.FEED),  # newer than the history: kept
            ])
            db.set_progress(con, "a", PM25, to_num("2026-12-09T12:00Z"), 0)
            through = db.apply_history(
                con, "a", PM25,
                {"2026-12-09T11:00Z": 11.1, "2026-12-09T12:00Z": 11.2, "2026-12-09T13:00Z": 11.3, "2026-12-09T15:00Z": 15.5}, 7,
            )
        self.assertEqual(through, "2026-12-09T16:00Z")  # the history reaches 15:00, the feed had 16:00
        with db.connect() as con:
            rows = con.execute("SELECT hour, value, source FROM readings ORDER BY hour").fetchall()
            self.assertEqual([(to_key(row[0]), row[1], row[2]) for row in rows], [
                ("2026-12-09T11:00Z", 111, db.HISTORY), ("2026-12-09T12:00Z", 112, db.HISTORY), ("2026-12-09T13:00Z", 113, db.HISTORY),
                ("2026-12-09T15:00Z", 155, db.HISTORY), ("2026-12-09T16:00Z", 160, db.FEED),
            ])

    def test_only_the_points_nobody_else_is_the_parent_of_are_read(self) -> None:
        with db.connect() as con:
            db.upsert_places(con, [
                _place("a", "station"), _place("b", "station"), _place("d", "sublocality_level_1"), _place("d2", "sublocality_level_1"),
            ])
            con.execute("UPDATE places SET parent_id = 'd' WHERE place_id = 'a'")
        with db.connect() as con:
            self.assertEqual(db.field_point_ids(con), ["a", "b", "d2"])  # 丁区 is 甲's parent: 甲 is the finer point
            self.assertEqual([row["place_id"] for row in db.places(con) if row["field"]], ["a", "b", "d2"])

    def test_wind_frames_turn_speed_and_bearing_into_east_and_north(self) -> None:
        with db.connect() as con:
            db.replace_wind(con, [
                (to_num("2026-12-09T10:00Z"), 40.0, 116.0, 5.0, 90.0, None, None),  # from the east
                (to_num("2026-12-09T10:00Z"), 41.0, 116.0, 4.0, 180.0, 8.0, 0.0),  # from the south
            ])
            hours, data = db.wind_frames(con, "2026-12-09T09:00Z", "2026-12-09T10:00Z", [(40.0, 116.0), (41.0, 116.0)])
        self.assertEqual(hours, ["2026-12-09T10:00Z"])  # hours without any wind are not in the list at all
        self.assertEqual(data["u10"].tolist(), [-500, 0])
        self.assertEqual(data["v10"].tolist(), [0, 400])
        self.assertEqual(data["v100"].tolist(), [0, -800])  # from the north at 100 m: calm where there is no value

    def test_a_schema_3_database_moves_to_the_new_layout(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        with db.connect() as con:
            con.executescript(VERSION_3)
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?, ?, ?)", [
                ("a", "2026-12-09T02:00Z", "pm25", "", 12.0, "history", "2026-12-09T10:00:00Z"),
                ("a", "2026-12-09T03:00Z", "pm25", "", 13.0, "snapshot", "2026-12-09T11:00:00Z"),
                ("a", "2026-12-09T02:00Z", "aqi", "aqi_us", 50.0, "history", "2026-12-09T10:00:00Z"),
                ("a", "2026-12-09T02:00Z", "aqi", "aqi_cn", 40.0, "history", "2026-12-09T10:00:00Z"),
                ("b", "2026-12-09T04:00Z", "pm10", "", 30.0, "history", "2026-12-09T10:00:00Z"),
            ])
            con.execute("INSERT INTO snapshot_log VALUES ('a', '2026-12-09T03:00Z', 'pm25', '', 13.0, '2026-12-09T11:00:00Z')")
            con.executemany("INSERT INTO history_checks VALUES (?, ?, ?, ?)", [
                ("a", "pm25", "", "2026-12-09T10:00:00Z"), ("a", "aqi", "aqi_us", "2026-12-09T10:00:00Z"),
                ("a", "aqi", "aqi_cn", "2026-12-09T10:00:00Z"), ("b", "pm10", "", "2026-12-09T10:00:00Z"),
            ])
            con.execute("INSERT INTO settings VALUES ('backfilled_at', '2026-12-09T10:00:00Z')")
            con.execute("INSERT INTO wind VALUES ('2026-12-09T10:00Z', 40.0, 116.0, 1.0, 10.0, NULL, NULL)")
            con.execute("PRAGMA user_version = 3")

        db.init()
        db.init()  # and again: nothing left to move

        with db.connect() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            rows = con.execute("SELECT series, hour, place_id, value, source FROM readings ORDER BY series, hour, place_id").fetchall()
            self.assertEqual(
                [(row[0], to_key(row[1]), row[2], row[3], row[4]) for row in rows],
                [
                    (PM25, "2026-12-09T02:00Z", "a", 120, db.HISTORY), (PM25, "2026-12-09T03:00Z", "a", 130, db.FEED),
                    (AQI_US, "2026-12-09T02:00Z", "a", 500, db.HISTORY), (AQI_CN, "2026-12-09T02:00Z", "a", 400, db.HISTORY),
                    (PM10, "2026-12-09T04:00Z", "b", 300, db.HISTORY),
                ],
            )
            # A series is complete through the newest hour its history had, and over the hours that follow without a gap.
            self.assertEqual(
                sorted((row[0], row[1], to_key(row[2])) for row in con.execute("SELECT place_id, series, through FROM progress")),
                [("a", PM25, "2026-12-09T03:00Z"), ("a", AQI_US, "2026-12-09T02:00Z"), ("a", AQI_CN, "2026-12-09T02:00Z"), ("b", PM10, "2026-12-09T04:00Z")],
            )
            self.assertEqual(con.execute("SELECT fetched FROM progress WHERE place_id = 'a' AND series = 0").fetchone()[0], epoch(MONDAY.replace(hour=10, minute=0)))
            # and what the history itself had given each series
            self.assertEqual(
                sorted((row[0], row[1], to_key(row[2])) for row in con.execute("SELECT place_id, series, given FROM progress")),
                [("a", PM25, "2026-12-09T02:00Z"), ("a", AQI_US, "2026-12-09T02:00Z"), ("a", AQI_CN, "2026-12-09T02:00Z"), ("b", PM10, "2026-12-09T04:00Z")],
            )
            self.assertEqual(con.execute("SELECT COUNT(*) FROM snapshot_log").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM wind").fetchone()[0], 0)  # another grid now; read again
            self.assertEqual(con.execute("SELECT COUNT(*) FROM settings").fetchone()[0], 0)
            names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertFalse(names & {"history_checks", "old_readings", "old_snapshot_log", "old_wind"})

    def test_a_schema_5_database_hands_over_the_daily_rows_of_days_that_cannot_be_worked_out_again(self) -> None:
        """Schema 5 kept a city's daily average over the UTC day, for every node of city level, and for
        days whose readings are gone since. Those days are left to the source's history, which is read
        again from the start and replaces them; what can still be worked out again stays ours."""
        with db.connect() as con:
            db.upsert_places(con, [city_node("x"), city_node("zd") | {"parent_id": "x", "name": "竹东镇"}])
            con.executemany("INSERT INTO city_daily VALUES (?, ?, ?, ?, ?, ?)", [
                ("x", 20261201, 0, 11.0, 30, db.CITY_DAILY_OURS),  # of a day no reading is left for
                ("x", 20261209, 0, 13.0, 30, db.CITY_DAILY_OURS),
                ("zd", 20261201, 0, 12.0, 30, db.CITY_DAILY_SOURCE),  # a township: not a city by the ranking's rule
                ("x", 20261201, 1, 14.0, 0, db.CITY_DAILY_SOURCE),
            ])
            con.execute("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", (PM25, to_num("2026-12-08T16:00Z"), "s", 100, db.FEED))
            con.executemany("INSERT INTO settings VALUES (?, ?)", [("daily_history_done", '["x"]'), ("wind_through", "500000")])
            con.execute("PRAGMA user_version = 5")

        db.init()

        with db.connect() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertEqual(
                sorted(tuple(row) for row in con.execute("SELECT city_id, day, series, value, src FROM city_daily")),
                [("x", 20261201, 0, 11.0, db.CITY_DAILY_SOURCE), ("x", 20261201, 1, 14.0, db.CITY_DAILY_SOURCE), ("x", 20261209, 0, 13.0, db.CITY_DAILY_OURS)],
            )
            self.assertEqual([row[0] for row in con.execute("SELECT key FROM settings")], ["wind_through"])  # the history is read again

    def test_a_schema_4_database_learns_what_the_history_gave_from_its_readings(self) -> None:
        with db.connect() as con:  # schema 4: the same, without the column that says what the history gave
            con.execute("ALTER TABLE progress DROP COLUMN given")
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", [
                (PM25, to_num("2026-12-09T02:00Z"), "a", 120, db.HISTORY),
                (PM25, to_num("2026-12-09T05:00Z"), "a", 150, db.HISTORY),
                (PM25, to_num("2026-12-09T06:00Z"), "a", 160, db.FEED),  # newer than the history
                (AQI_US, to_num("2026-12-09T01:00Z"), "a", 500, db.HISTORY),
                (PM25, to_num("2026-12-09T06:00Z"), "b", 60, db.FEED),  # real-time only
            ])
            con.executemany("INSERT INTO progress VALUES (?, ?, ?, ?, ?)", [
                ("a", PM25, to_num("2026-12-09T06:00Z"), 7, 0), ("a", AQI_US, to_num("2026-12-09T01:00Z"), 7, 0), ("b", PM25, to_num("2026-12-09T06:00Z"), 7, 0),
            ])
            con.execute("PRAGMA user_version = 4")

        db.init()

        with db.connect() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            self.assertEqual(
                sorted((row[0], row[1], row[2]) for row in con.execute("SELECT place_id, series, given FROM progress")),
                [("a", PM25, to_num("2026-12-09T05:00Z")), ("a", AQI_US, to_num("2026-12-09T01:00Z")), ("b", PM25, None)],
            )  # from the readings that came from the history, whatever the real-time rows say
            # The history has moved on to 10:00: 甲 has hours to be held against it, 乙 has never been given anything.
            # The history has moved on to 10:00. 甲's PM2.5 is less than six hours behind it and stays
            # where it is; its AQI is nine hours behind; 乙 was never given anything by the history.
            self.assertEqual(
                db.history_tasks(con, ["a", "b"], "2026-12-09T10:00Z", MONDAY + dt.timedelta(hours=2)),
                [("b", AQI_US), ("a", AQI_CN), ("b", AQI_CN), ("a", PM10), ("b", PM10)]  # never read: every other series
                + [("a", AQI_US), ("b", PM25)],  # then the one with the older hole, whatever kind it is
            )



def _place(place_id: str, place_type: str) -> dict:
    return {
        "place_id": place_id, "name": place_id, "type": place_type, "level": db.level_of(place_type),
        "lat": 39.5, "lon": 116.5, "parent_id": None, "parent_name": None, "url_key": f"china/test/{place_id}",
        "crowdsource": 0, "first_seen": "2026-12-09T16:20:00Z", "last_seen": "2026-12-09T16:20:00Z",
    }


def db_level(place_id: str) -> str:
    with db.connect() as con:
        return con.execute("SELECT level FROM places WHERE place_id = ?", (place_id,)).fetchone()[0]


if __name__ == "__main__":
    unittest.main()
