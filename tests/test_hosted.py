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
from pathlib import Path
from unittest import mock

os.environ["DUSTTRACK_DATA_DIR"] = tempfile.mkdtemp(prefix="dusttrack-tests-hosted-")  # set before the app reads it

from app import collector as collector_module  # noqa: E402
from app import db, hosted  # noqa: E402
from app.collector import wind_points  # noqa: E402
from app.timeutil import hour_key, parse_hour, shift_hours, to_num, utcnow  # noqa: E402

MONDAY = parse_hour("2026-12-09T10:00Z")  # a Monday morning, UTC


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
                ([kind], ["a", "b"], "2026-12-04T10:00Z", "2026-12-09T09:00Z"),  # five days end at the newest hour
            )
            self.assertEqual(len(header["hours"]), 5 * 24)
            self.assertEqual(len(numbers), 5 * 24 * 2)
        header, numbers = read_frame(self.out / "data" / "pm25.bin")
        self.assertEqual(  # in tenths of a unit; the hour before the first reading has none
            [numbers[index] for index in (117 * 2, 118 * 2, 119 * 2, 119 * 2 + 1)], [db.MISSING, 410, 550, 550]
        )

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
            state=state, out=self.out, keep_days=1, history_minutes=20, wind_minutes=15, city_history_minutes=4, wind=False,
            no_collect=True,
        )
        summary = asyncio.run(hosted.run(args))
        self.assertEqual(summary["latest_hour"], shift_hours(cutoff, 5))
        self.assertEqual(self.stored_hours(), [to_num(shift_hours(cutoff, step)) for step in (1, 5)])  # the older reading is gone
        self.assertTrue((self.out / "data" / "pm25.bin.gz").is_file())

    def arguments(self, **overrides) -> argparse.Namespace:
        return argparse.Namespace(
            **{
                "state": Path(os.environ["DUSTTRACK_DATA_DIR"]), "out": self.out, "keep_days": 5,
                "history_minutes": 20, "wind_minutes": 15, "city_history_minutes": 4, "wind": False, "no_collect": False,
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

        with mock.patch.object(collector_module, "AirMatters", Source):
            first = asyncio.run(hosted.run(self.arguments(history_minutes=0)))  # a first sight only remembers the place
            self.assertIsNone(first["latest_hour"])
            self.assertEqual(
                {name: job["state"] for name, job in first["jobs"].items()},
                {"snapshot": "done", "probe": "done", "backfill": "done", "citydaily": "done", "dailyhistory": "done"},
            )
            feed["pm25"] = "55.0"
            second = asyncio.run(hosted.run(self.arguments(history_minutes=0)))
        self.assertEqual(second["look"]["changed"], 1)
        self.assertEqual(second["latest_hour"], hour_key(utcnow() - dt.timedelta(hours=1)))  # the hour the run starts in saw as ending
        self.assertEqual(second["field_points"], 1)
        self.assertTrue((self.out / "data" / "pm25.bin.gz").is_file())

    def test_a_run_that_reads_nothing_of_the_feed_fails_instead_of_passing_quietly(self):
        class Down:
            """A source that answers every rectangle with an error."""

            def __init__(self, http):
                pass

            async def map_data(self, tile, standard, lang="zh-Hans"):
                raise RuntimeError("HTTP 403 Forbidden")

        with mock.patch.object(collector_module, "AirMatters", Down), mock.patch("logging.disable", mock.ANY):
            with self.assertRaises(SystemExit) as stopped:
                asyncio.run(hosted.run(self.arguments(history_minutes=0)))
        self.assertIn("一个点位都没有给", str(stopped.exception))
        self.assertFalse((self.out / "index.html").exists())  # the run ended before any page was written

    def test_a_run_works_out_the_daily_average_of_every_city_and_the_page_gets_it(self):
        """A scheduled run has no loop to leave the averages to: it works them out itself."""
        day = utcnow() - dt.timedelta(days=2)
        hours = [shift_hours(hour_key(day.replace(hour=0, minute=0, second=0, microsecond=0)), step) for step in range(8)]
        with db.connect() as con:
            db.upsert_places(con, [city("x", "甲市"), station("a", "x"), station("b", "x")])
            con.executemany(
                "INSERT INTO readings VALUES (?, ?, ?, ?, ?)",
                [reading("a", hour, 10.0 * (step + 1)) for step, hour in enumerate(hours)] + [reading("b", hour, 35.0) for hour in hours],
            )
            db.record_city_daily_source(con, 20260101, 0, "x", 12.5)  # from before there were readings of our own
        summary = asyncio.run(hosted.run(self.arguments(no_collect=True)))
        self.assertEqual(summary["jobs"]["citydaily"]["state"], "done")
        self.assertNotIn("dailyhistory", summary["jobs"])  # nothing is asked of the sources
        stamp = int(day.strftime("%Y%m%d"))
        bundle = json.loads((self.out / "data" / "city_daily.json").read_text())
        self.assertEqual(gzip.decompress((self.out / "data" / "city_daily.json.gz").read_bytes()), (self.out / "data" / "city_daily.json").read_bytes())
        self.assertEqual(bundle["cities"], [{"id": "x", "name": "甲市", "province": ""}])
        self.assertEqual(bundle["days"], [20260101, stamp])
        self.assertEqual(bundle["data"][str(stamp)], {"x": [40.0, None, None, None]})  # the mean of both stations' eight hours
        self.assertEqual(bundle["data"]["20260101"], {"x": [12.5, None, None, None]})
        with db.connect() as con:
            row = con.execute("SELECT value, points, src FROM city_daily WHERE city_id = 'x' AND day = ? AND series = 0", (stamp,)).fetchone()
        self.assertEqual(tuple(row), (40.0, 16, db.CITY_DAILY_OURS))


if __name__ == "__main__":
    unittest.main()
