"""Checks of the one run a scheduled job does, run without any network:

    uv run python -m unittest discover -s tests
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import json
import os
import tempfile
import unittest
from array import array
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

os.environ["DUSTTRACK_DATA_DIR"] = tempfile.mkdtemp(prefix="dusttrack-tests-hosted-")  # set before the app reads it

from app import collector as collector_module  # noqa: E402
from app import db, hosted  # noqa: E402
from app.config import WEB_DIR  # noqa: E402
from app.collector import wind_points  # noqa: E402
from app.timeutil import hour_key, parse_hour, shift_hours, to_num, utcnow  # noqa: E402

MONDAY = parse_hour("2026-12-09T10:00Z")  # a Monday morning, UTC


class Clock:
    """The clock held where a test puts it, for the app and for the collector
    alike, with no pause before a look that comes again and none before the
    source is left alone."""

    def __init__(self, minute: int, second: int = 0) -> None:
        self.now = [parse_hour("2026-12-09T16:00Z") + dt.timedelta(minutes=minute, seconds=second)]

    def __enter__(self):
        self.stack = ExitStack()
        for replaced in (
            mock.patch("app.timeutil.utcnow", side_effect=lambda: self.now[0]),
            mock.patch.object(collector_module, "utcnow", side_effect=lambda: self.now[0]),
            mock.patch.object(collector_module, "LOOK_AGAIN_PAUSE", dt.timedelta(0)),
            mock.patch.object(collector_module, "LOOK_REST", dt.timedelta(0)),
        ):
            self.stack.enter_context(replaced)
        return self

    def __exit__(self, *exc) -> None:
        self.stack.close()


def place(place_id: str) -> dict:
    """A station in China: its key on the publisher's site says so."""
    return {
        "place_id": place_id, "name": place_id.upper(), "type": "station", "level": "station",
        "lat": 39.9, "lon": 116.4, "parent_id": None, "parent_name": None,
        "url_key": f"china/test/{place_id}", "crowdsource": 0,
        "first_seen": "2026-12-09T00:00:00Z", "last_seen": "2026-12-09T00:00:00Z",
    }


def reading(place_id: str, hour: str, value: float, series: int = 0) -> tuple:
    return (series, to_num(hour), place_id, db.tenths(value), db.FEED)


def city(place_id: str, name: str) -> dict:
    """A city on the publisher's site, with nothing above it."""
    return place(place_id) | {"name": name, "type": "city", "level": "city", "url_key": f"china/test/{place_id}"}


def station(place_id: str, city_id: str) -> dict:
    return place(place_id) | {"parent_id": city_id}


def read_frame(path: Path) -> tuple[dict, array]:
    """The line of JSON a frame starts with, and all the 16-bit numbers after it."""
    raw = path.read_bytes()
    end = raw.index(10)
    numbers = raw[end + 1:]
    return json.loads(raw[:end]), array("h", numbers[: (len(numbers) // 2) * 2])


class PruneTests(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        db.init()

    def test_what_is_older_than_the_hour_is_dropped_of_the_readings_the_log_and_the_wind(self):
        old, kept = "2026-12-05T09:00Z", "2026-12-05T10:00Z"
        wind = [(to_num(hour), 40.0, 116.0, 3.0, 90.0, 5.0, 90.0) for hour in (old, kept)]
        with db.connect() as con:
            db.upsert_places(con, [place("a")])
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", [reading("a", hour, 10.0) for hour in (old, kept, "2026-12-06T10:00Z")])
            con.executemany("INSERT INTO snapshot_log VALUES (?, ?, ?, ?)", [(0, to_num(hour), "a", 100) for hour in (old, kept)])
            db.replace_wind(con, wind)
            db.prune(con, kept)
            counts = [con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("readings", "snapshot_log", "wind")]
            hours = [row[0] for row in con.execute("SELECT hour FROM wind")]
        self.assertEqual(counts, [2, 1, 1])
        self.assertEqual(hours, [to_num(kept)])


class WriteSiteTests(unittest.TestCase):
    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
        db.init()
        self.out = Path(tempfile.mkdtemp(prefix="dusttrack-site-"))

    def store(self, values: dict[str, float], place_ids=("a", "b")) -> None:
        """PM2.5 readings of the places, in units by hour."""
        with db.connect() as con:
            db.upsert_places(con, [place(place_id) for place_id in place_ids])
            con.executemany(
                "INSERT INTO readings VALUES (?, ?, ?, ?, ?)",
                [reading(place_id, hour, value) for hour, value in values.items() for place_id in place_ids],
            )

    def stored_hours(self) -> list[int]:
        with db.connect() as con:
            return sorted(row[0] for row in con.execute("SELECT DISTINCT hour FROM readings"))

    def test_the_page_its_data_and_what_tells_the_page_that_it_is_on_its_own(self):
        self.store({"2026-12-09T08:00Z": 41.0, "2026-12-09T09:00Z": 55.0})
        with db.connect() as con:
            summary = hosted.write_site(con, self.out, 5, MONDAY)
        self.assertEqual((summary["latest_hour"], summary["field_points"], summary["wind"]), ("2026-12-09T09:00Z", 2, False))
        for name in ("index.html", ".nojekyll", "geo/provinces.json", "geo/cities.json", "static/app.js", "static/record.js"):
            self.assertTrue((self.out / name).is_file(), name)
        # The page asks the service's API unless this line says otherwise.
        settings = (self.out / "static" / "hosted.js").read_text()
        self.assertIn('window.DUSTTRACK_HOSTED = {"days": 5, "wind": false, "first": "aqi_us"};', settings)
        status = json.loads((self.out / "data" / "status.json").read_text())
        self.assertEqual(status["collector"], {"jobs": {}})  # nothing runs behind the page
        self.assertEqual(status["latest_hour"], "2026-12-09T09:00Z")
        places = json.loads((self.out / "data" / "places.json").read_text())
        self.assertEqual([entry["place_id"] for entry in places["places"]], ["a", "b"])
        self.assertFalse((self.out / "data" / "wind.bin").exists())  # no wind is stored, so there is no file of it
        for kind in ("pm25", "aqi_us", "aqi_cn", "pm10"):
            plain = (self.out / "data" / f"{kind}.bin").read_bytes()
            self.assertEqual(gzip.decompress((self.out / "data" / f"{kind}.bin.gz").read_bytes()), plain)
            header, numbers = read_frame(self.out / "data" / f"{kind}.bin")
            self.assertEqual(
                (header["kinds"], header["ids"], header["start"], header["end"]),
                ([kind], ["a", "b"], "2026-12-09T08:00Z", "2026-12-09T09:00Z"),  # the timeline begins where the data does
            )
            self.assertEqual(len(header["hours"]), 2)
            self.assertEqual(len(numbers), 2 * 2)
        header, numbers = read_frame(self.out / "data" / "pm25.bin")
        self.assertEqual(list(numbers), [410, 410, 550, 550])  # in tenths of a unit

    def test_the_timeline_begins_where_the_data_does_not_with_a_stray_reading(self):
        places = [f"p{number}" for number in range(50)]
        with db.connect() as con:
            db.upsert_places(con, [place(place_id) for place_id in places])
            early = [reading("p0", "2026-12-08T01:00Z", 10.0)]  # one place out of fifty: under 3%, not where the data begins
            few = [reading(place_id, "2026-12-08T02:00Z", 10.0) for place_id in places[:2]]  # two out of fifty: 4%, it begins here
            late = [reading(place_id, hour, 20.0) for hour in ("2026-12-09T08:00Z", "2026-12-09T09:00Z") for place_id in places]
            con.executemany("INSERT INTO readings VALUES (?, ?, ?, ?, ?)", early + few + late)
        with db.connect() as con:
            summary = hosted.write_site(con, self.out, 5, MONDAY)
        self.assertEqual(summary["latest_hour"], "2026-12-09T09:00Z")
        header, numbers = read_frame(self.out / "data" / "pm25.bin")
        self.assertEqual((header["start"], header["end"]), ("2026-12-08T02:00Z", "2026-12-09T09:00Z"))
        self.assertEqual(len(header["hours"]), 32)  # from the hour the data begins to the newest one
        self.assertEqual(len(numbers), 32 * 50)
        self.assertEqual([numbers[0], numbers[1], numbers[2], numbers[49]], [100, 100, db.MISSING, db.MISSING])  # the two of the first hour, and the rest with none
        self.assertEqual([numbers[2 * 50], numbers[3 * 50]], [db.MISSING, db.MISSING])  # the hour with the stray reading is not in the window
        self.assertEqual(numbers[31 * 50], 200)
        self.assertFalse((self.out / "data" / "wind.bin").exists())

    def test_the_hosted_page_carries_the_google_tag_at_the_top_of_its_head(self):
        """Google asks for its tag right after <head>, once. Only the hosted page has it: the page the
        local service shows is one person's tool and has no reason to tell Google about itself."""
        self.store({"2026-12-09T09:00Z": 12.0})
        with db.connect() as con:
            hosted.write_site(con, self.out, 5, MONDAY)
        page = (self.out / "index.html").read_text()
        self.assertEqual(page.count("googletagmanager.com/gtm.js?id=GTM-KT69XVDT"), 1)
        head = page[page.index("<head>"):page.index("</head>")]
        self.assertLess(head.index("gtm.js?id="), head.index("document.documentElement.dataset"))  # before the page's own first script
        self.assertLess(head.index('<meta charset'), head.index("gtm.js?id="))  # the charset still comes first
        self.assertNotIn("googletagmanager", (WEB_DIR / "index.html").read_text())
        with self.assertRaises(ValueError):
            hosted.page_with_google_tag(page)  # one Google tag per page

    def test_the_wind_is_a_file_of_its_own_when_any_is_stored(self):
        self.store({"2026-12-09T09:00Z": 12.0})
        coarse, fine = wind_points()
        lat, lon = coarse[0]
        with db.connect() as con:
            db.replace_wind(con, [(to_num("2026-12-09T09:00Z"), lat, lon, 3.6, 90.0, 7.2, 180.0)])
            summary = hosted.write_site(con, self.out, 1, MONDAY)
        self.assertTrue(summary["wind"])
        self.assertIn('"wind": true', (self.out / "static" / "hosted.js").read_text())
        header, numbers = read_frame(self.out / "data" / "wind.bin")
        points = len(coarse) + len(fine)
        self.assertEqual((header["coarse"], header["fine"], len(header["lat"])), (len(coarse), len(fine), points))
        self.assertEqual(header["hours"], ["2026-12-09T09:00Z"])  # hours without any wind are not in the file
        self.assertEqual(len(numbers), 4 * points)
        # east and north wind in centimetres per second: a wind from the east only moves air westwards
        blocks = {name: numbers[i * points:(i + 1) * points] for i, name in enumerate(("u10", "v10", "u100", "v100"))}
        first = coarse.index((lat, lon))
        self.assertEqual([blocks[name][first] for name in blocks], [-360, 0, 0, 720])
        other = (first + 1) % points
        self.assertEqual([blocks[name][other] for name in blocks], [0, 0, 0, 0])  # a point without a value is calm

    def test_a_state_without_readings_still_gets_a_page_that_says_it_is_on_its_own(self):
        with db.connect() as con:
            summary = hosted.write_site(con, self.out, 5, MONDAY)
        self.assertIsNone(summary["latest_hour"])
        self.assertEqual(sorted(path.name for path in (self.out / "data").iterdir()), ["city_daily.json", "city_daily.json.gz", "places.json", "status.json"])
        self.assertIn('"latest_hour":null', (self.out / "data" / "status.json").read_text())
        self.assertIn('"wind": false', (self.out / "static" / "hosted.js").read_text())

    def test_a_run_that_collects_nothing_keeps_the_last_days_and_writes_the_site(self):
        cutoff = hour_key(utcnow() - dt.timedelta(days=1))
        self.store({shift_hours(cutoff, -3): 80.0, shift_hours(cutoff, 1): 30.0, shift_hours(cutoff, 5): 45.0})
        state = Path(os.environ["DUSTTRACK_DATA_DIR"])
        args = argparse.Namespace(  # what `python -m app.hosted --no-collect --keep-days 1` comes to
            state=state, out=self.out, keep_days=1, early_minutes=20, history_minutes=20, wind_minutes=15,
            city_history_minutes=4, wind=False, no_collect=True,
        )
        summary = asyncio.run(hosted.run(args))
        self.assertEqual(summary["latest_hour"], shift_hours(cutoff, 5))
        self.assertEqual(self.stored_hours(), [to_num(shift_hours(cutoff, step)) for step in (1, 5)])  # the older reading is gone
        self.assertTrue((self.out / "data" / "pm25.bin.gz").is_file())

    def arguments(self, **overrides) -> argparse.Namespace:
        return argparse.Namespace(
            **{
                "state": Path(os.environ["DUSTTRACK_DATA_DIR"]), "out": self.out, "keep_days": 5,
                "early_minutes": 20, "history_minutes": 20, "wind_minutes": 15, "city_history_minutes": 4, "wind": False,
                "no_collect": False,
            }
            | overrides,
        )

    def test_two_runs_as_the_schedule_does_them_remember_a_place_and_then_file_its_reading(self):
        feed = {"pm25": "40.0"}

        class Source:
            """The feed with one station, which publishes what `feed` says."""

            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                return [{
                    "place": {"place_id": "a", "name": "甲", "lat": 39.9, "lon": 116.4, "type": "station", "url_key": "china/test/a"},
                    "latest": {"readings": [{"kind": "pm25", "value": feed["pm25"]}]},
                }]

            async def history(self, place_id, kind, standard, interval="hourly"):
                return []

        with mock.patch.object(collector_module, "AirMatters", Source), Clock(49):  # 16:49: the look due at 16:47 is due now
            first = asyncio.run(hosted.run(self.arguments(history_minutes=0)))  # a first sight only remembers the place
            self.assertIsNone(first["latest_hour"])
            self.assertEqual(
                {name: job["state"] for name, job in first["jobs"].items()},
                {"snapshot": "done", "probe": "done", "backfill": "done", "citydaily": "done", "dailyhistory": "done"},
            )
            feed["pm25"] = "55.0"
            second = asyncio.run(hosted.run(self.arguments(history_minutes=0)))
        self.assertEqual(second["look"]["changed"], 1)
        self.assertEqual(second["latest_hour"], "2026-12-09T15:00Z")  # what the feed shows at 16:49 is the hour that ended at 16:00
        self.assertEqual(second["field_points"], 1)
        self.assertTrue((self.out / "data" / "pm25.bin.gz").is_file())

    def test_a_run_that_is_early_reads_history_until_the_look_of_its_hour_and_then_looks(self):
        """Runs come one after the other and each books the next at its start, so a run usually
        starts half an hour before its look. That time is spent on the history that is waiting;
        the look itself waits for its minute, and is over before the hour turns."""
        calls = []

        class Source:
            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                calls.append(("look", collector_module.utcnow()))
                return [{
                    "place": {"place_id": "a", "name": "甲", "lat": 39.9, "lon": 116.4, "type": "station", "url_key": "china/test/a"},
                    "latest": {"readings": [{"kind": "pm25", "value": "40"}]},
                }]

            async def history(self, place_id, kind, standard, interval="hourly"):
                calls.append(("history", collector_module.utcnow()))
                return [{"time": "2026-12-09 15:00", "value": "40"}]  # named by its end: about 14:00

        with db.connect() as con:  # the place is known, and how far the history reaches
            db.upsert_places(con, [place("a")])
            db.set_setting(con, "history_reach", to_num("2026-12-09T20:00Z"))

        async def sleep(seconds):  # waiting moves the clock on
            clock.now[0] += dt.timedelta(seconds=seconds)

        clock = Clock(20)
        with mock.patch.object(collector_module, "AirMatters", Source), clock, mock.patch.object(hosted.asyncio, "sleep", sleep):
            summary = asyncio.run(hosted.run(self.arguments()))
        self.assertEqual((summary["jobs"]["early"]["state"], summary["jobs"]["early"]["done"]), ("done", 4))  # four series, read at 16:20
        self.assertEqual(summary["look"]["fetched_at"], "2026-12-09T16:47:00Z")  # and the look waited for its minute
        self.assertEqual([kind for kind, _ in calls][:5], ["history"] * 4 + ["look"])
        self.assertEqual(summary["latest_hour"], "2026-12-09T14:00Z")

    def test_a_run_that_starts_after_the_minute_of_the_look_waits_for_the_next_hour(self):
        """From about :54 the first places show the reading of the hour that is ending.
        A look then would file it under the hour before, so a run that starts too
        late for this hour's look reads history and looks at the next hour's."""

        class Source:
            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                return [{
                    "place": {"place_id": "a", "name": "甲", "lat": 39.9, "lon": 116.4, "type": "station", "url_key": "china/test/a"},
                    "latest": {"readings": [{"kind": "pm25", "value": "40"}]},
                }]

            async def history(self, place_id, kind, standard, interval="hourly"):
                return []

        with db.connect() as con:
            db.upsert_places(con, [place("a")])

        async def sleep(seconds):  # waiting moves the clock on
            clock.now[0] += dt.timedelta(seconds=seconds)

        for minute in (51, 55):  # too little of the look's minute is left, and none of it
            clock = Clock(minute)
            with mock.patch.object(collector_module, "AirMatters", Source), clock, mock.patch.object(hosted.asyncio, "sleep", sleep):
                summary = asyncio.run(hosted.run(self.arguments(history_minutes=0)))
            self.assertEqual((summary["look"]["fetched_at"], summary["look"]["data_hour"]), ("2026-12-09T17:47:00Z", "2026-12-09T16:00Z"))
            self.assertEqual(summary["jobs"]["early"]["started_at"], f"2026-12-09T16:{minute}:00Z")  # the time was spent on history

    def test_a_run_that_starts_after_a_good_look_of_its_hour_does_not_look_again(self):
        """A second look at the same hour, minutes after the first, reads the places that
        have moved on in the meantime under the hour before: the look that is there is kept."""
        looks = []

        class Source:
            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                looks.append(tile.name)
                return []

            async def history(self, place_id, kind, standard, interval="hourly"):
                return []

        with db.connect() as con:
            db.upsert_places(con, [place("a")])
            con.execute(
                "INSERT INTO snapshots (data_hour, reference_time, fetched_at, places, changed, unchanged) VALUES (?, NULL, ?, 1, 1, 0)",
                ("2026-12-09T15:00Z", "2026-12-09T16:47:00Z"),
            )
        with mock.patch.object(collector_module, "AirMatters", Source), Clock(48):
            summary = asyncio.run(hosted.run(self.arguments(history_minutes=0)))
        self.assertEqual((summary["look"]["state"], summary["look"]["data_hour"]), ("skipped", "2026-12-09T15:00Z"))
        self.assertEqual(looks, [])  # nothing was asked of the feed

    def test_a_run_that_reads_nothing_of_the_feed_fails_instead_of_passing_quietly(self):
        class Down:
            """A source that answers every rectangle with an error."""

            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                raise RuntimeError("HTTP 403 Forbidden")

        with mock.patch.object(collector_module, "AirMatters", Down), mock.patch("logging.disable", mock.ANY), Clock(49):
            with self.assertRaises(SystemExit) as stopped:
                asyncio.run(hosted.run(self.arguments(history_minutes=0)))
        self.assertIn("一个点位都没有给", str(stopped.exception))
        self.assertFalse((self.out / "index.html").exists())  # the run ended before any page was written

    def store_a_city(self, hours: list[str], first: float = 20.0, second: float = 40.0) -> None:
        with db.connect() as con:
            db.upsert_places(con, [city("x", "甲市"), station("a", "x"), station("b", "x")])
            con.executemany(
                "INSERT INTO readings VALUES (?, ?, ?, ?, ?)",
                [reading("a", hour, first) for hour in hours] + [reading("b", hour, second) for hour in hours],
            )

    def beijing_day_hours(self, moment: dt.datetime, count: int = 24) -> list[str]:
        """The first ``count`` hours of the calendar day of ``moment`` on China's clock: from midnight there."""
        midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        return [shift_hours(shift_hours(hour_key(midnight), -8), step) for step in range(count)]

    def test_a_run_works_out_the_daily_average_of_every_city_and_the_page_gets_it(self):
        """A scheduled run has no loop to leave the averages to: it works them out itself."""
        day = utcnow() - dt.timedelta(days=2)
        self.store_a_city(self.beijing_day_hours(day, 20))
        with db.connect() as con:
            db.record_city_daily_source(con, 20260101, 0, "x", 12.5)  # from before there were readings of our own
        summary = asyncio.run(hosted.run(self.arguments(no_collect=True)))
        self.assertEqual(summary["jobs"]["citydaily"]["state"], "done")
        self.assertNotIn("dailyhistory", summary["jobs"])  # nothing is asked of the sources
        stamp = int(day.strftime("%Y%m%d"))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        self.assertEqual(gzip.decompress((self.out / "data" / "city_daily.json.gz").read_bytes()), (self.out / "data" / "city_daily.json").read_bytes())
        self.assertEqual(bundle["cities"], [{"id": "x", "name": "甲市", "province": ""}])
        self.assertEqual(bundle["days"], [20260101, stamp])
        self.assertEqual(bundle["data"][str(stamp)], {"x": [30.0, None, None, None]})  # the mean of both stations' twenty hours
        self.assertEqual(bundle["data"]["20260101"], {"x": [12.5, None, None, None]})
        with db.connect() as con:
            row = con.execute("SELECT value, points, src FROM city_daily WHERE city_id = 'x' AND day = ? AND series = 0", (stamp,)).fetchone()
        self.assertEqual(tuple(row), (30.0, 40, db.CITY_DAILY_OURS))

    def test_a_day_is_midnight_to_midnight_on_chinas_clock(self):
        """The calendar day is China's: its last hour is 15:00 UTC, and 16:00 UTC already belongs to the next day."""
        day = utcnow() - dt.timedelta(days=2)
        hours = self.beijing_day_hours(day, 24)
        self.store_a_city(hours[:23], 10.0, 10.0)
        self.store_a_city(hours[23:], 70.0, 70.0)  # 15:00 UTC: still the same day in China
        asyncio.run(hosted.run(self.arguments(no_collect=True)))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        stamp = str(int(day.strftime("%Y%m%d")))
        self.assertEqual(bundle["data"][stamp]["x"][0], 12.5)  # (23 × 10 + 70) / 24: 15:00 UTC is still that day in China

    def test_four_in_the_afternoon_utc_already_belongs_to_the_next_day(self):
        """16:00 UTC is midnight in China: that hour is the first of the next calendar day there.
        The clock is fixed to ten in the morning there: a few hours count for a day only while it
        is still going on, so on the real clock this holds only until four in the afternoon UTC."""
        morning = dt.datetime(2026, 12, 10, 2, 0, tzinfo=dt.UTC)  # the 10th in China; the 9th in UTC
        self.store_a_city(self.beijing_day_hours(morning, 3), 500.0, 500.0)  # three hours of two stations: six readings
        with mock.patch("app.timeutil.utcnow", return_value=morning), mock.patch.object(collector_module, "utcnow", return_value=morning):
            asyncio.run(hosted.run(self.arguments(no_collect=True)))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        self.assertEqual(bundle["days"], [20261210])  # the 10th in China, and nothing on the 9th
        self.assertEqual(bundle["data"]["20261210"], {"x": [500.0, None, None, None]})

    def test_a_past_day_that_was_read_for_only_a_few_hours_gets_no_average_of_our_own(self):
        """Half a day of readings is not a daily average: the source's own value for that day stays."""
        day = utcnow() - dt.timedelta(days=2)
        self.store_a_city(self.beijing_day_hours(day, 9))
        with db.connect() as con:
            db.record_city_daily_source(con, int(day.strftime("%Y%m%d")), 0, "x", 12.5)
        asyncio.run(hosted.run(self.arguments(no_collect=True)))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        self.assertEqual(bundle["data"][str(int(day.strftime("%Y%m%d")))], {"x": [12.5, None, None, None]})

    def test_the_day_still_going_on_counts_what_there_is(self):
        """Five hours are not a day, but while the day is going on they are what there is."""
        morning = dt.datetime(2026, 12, 10, 7, 0, tzinfo=dt.UTC)  # three in the afternoon in China on the 10th
        self.store_a_city(self.beijing_day_hours(morning, 5), 30.0, 30.0)
        with mock.patch("app.timeutil.utcnow", return_value=morning), mock.patch.object(collector_module, "utcnow", return_value=morning):
            asyncio.run(hosted.run(self.arguments(no_collect=True)))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        self.assertEqual(bundle["data"]["20261210"], {"x": [30.0, None, None, None]})

    def test_how_a_point_is_matched_to_its_city(self):
        """The rule the ranking states: the highest node of city level under the province; a county's townships
        fold into the county; a region that is itself one city is the city."""
        def node(place_id, name, level, parent, place_type="locality"):
            return {"place_id": place_id, "name": name, "type": place_type, "level": level, "lat": 30.0, "lon": 120.0,
                    "parent_id": parent, "parent_name": None, "url_key": f"china/test/{place_id}", "crowdsource": 0,
                    "first_seen": "2026-12-09T00:00:00Z", "last_seen": "2026-12-09T00:00:00Z"}
        with db.connect() as con:
            db.upsert_places(con, [
                node("zj", "浙江", "province", None),
                node("hz", "杭州", "city", "zj"), node("xh", "西湖区", "district", "hz"), node("s1", "站一", "station", "xh"),
                node("tw", "台湾", "country", None, "administrative_area_level_1"),
                node("twprov", "台湾省", "province", "tw", "administrative_area_level_1"),
                node("hc", "新竹县", "city", "twprov", "administrative_area_level_2"),
                node("zd", "竹东镇", "city", "hc", "administrative_area_level_3"), node("s2", "站二", "station", "zd"),
                node("tp", "台北市", "province", "tw", "administrative_area_level_1"),
                node("wh", "万华区", "city", "tp", "administrative_area_level_3"), node("s3", "站三", "station", "wh"),
                node("hk", "香港", "province", None), node("island", "香港岛", "city", "hk"), node("s4", "站四", "station", "island"),
            ])
            members = {city_id: set(points) for city_id, points in db.city_members(con).items()}
            for city_id, name in (("hz", "杭州"), ("hc", "新竹县"), ("tp", "台北市"), ("hk", "香港")):
                db.record_city_daily_source(con, 20261210, 0, city_id, 50.0)
                db.upsert_places(con, [node(city_id, name, {"tp": "province", "hk": "province"}.get(city_id, "city"), {"tp": "tw", "hk": None, "hc": "twprov", "hz": "zj"}[city_id])])
            bundle = db.city_daily_bundle(con)
        self.assertEqual(members, {
            "hz": {"hz", "xh", "s1"}, "hc": {"hc", "zd", "s2"}, "tp": {"tp", "wh", "s3"}, "hk": {"hk", "island", "s4"},
        })
        by_id = {entry["id"]: entry for entry in bundle["cities"]}
        self.assertEqual((by_id["hz"]["province"], by_id["hc"]["province"], by_id["tp"]["province"], by_id["hk"]["province"]), ("浙江", "台湾省", "", ""))


if __name__ == "__main__":
    unittest.main()
