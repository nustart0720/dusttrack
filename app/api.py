"""JSON and binary API for the web UI.

Hours are asked for by range: ``start`` and ``end`` are hours such as
``2026-12-09T14:00Z``, both included. The series and the wind come back as
binary frames, because a month of the whole country is millions of numbers: a
line of JSON says what follows, then for each series one 16-bit value per
place per hour, in tenths of the unit.
"""

from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, HTTPException, Request, Response

from . import db
from .config import DETAIL_REGIONS, HISTORY_LAG_HOURS, SERIES
from .collector import wind_points
from .export import router as export_router
from .timeutil import hour_key, iso, parse_hour, shift_hours, to_key, utcnow

router = APIRouter(prefix="/api")
router.include_router(export_router)

MAX_DAYS = 31  # a month of hours is as much as one request should carry


def _hour(value: str | None, name: str) -> str | None:
    if value is None:
        return None
    try:
        return hour_key(parse_hour(value))
    except ValueError:
        raise HTTPException(400, f"{name} 不是一个整点时间（例如 2026-12-09T14:00Z）：{value}")


def _window(start: str | None, end: str | None, days: float) -> tuple[str, str]:
    """The hours to return. Without ``start`` the range ends at ``end`` and is
    ``days`` long; ``end`` defaults to the newest hour that has a reading."""
    with db.connect() as con:
        last = db.latest_hour(con)
    if last is None:
        raise HTTPException(404, "还没有任何读数")
    end_key = _hour(end, "end") or last
    span = round(max(1, min(days, MAX_DAYS)) * 24)
    start_key = _hour(start, "start") or shift_hours(end_key, -(span - 1))
    if (parse_hour(end_key) - parse_hour(start_key)).total_seconds() > (MAX_DAYS * 24 - 1) * 3600:
        start_key = shift_hours(end_key, -(MAX_DAYS * 24 - 1))
    return start_key, end_key


def pack(header: dict, blocks) -> bytes:
    """One frame as the page reads it: a line of JSON that says what follows,
    then for each block its 16-bit numbers."""
    line = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(line) % 2:
        line = line[:-1] + b" \n"  # the numbers start at an even byte, so the page can read them where they are
    return line + b"".join(block.tobytes() for block in blocks)


def _frames(header: dict, blocks) -> Response:
    return Response(pack(header, blocks), media_type="application/octet-stream")


def stored_status(con, now: dt.datetime) -> dict:
    """What the database says about the data, whichever way it was collected."""
    ids = db.field_point_ids(con)
    through = db.get_setting(con, "wind_through")
    reach = db.get_setting(con, "history_reach")
    target = to_key(int(reach)) if reach else hour_key(now - dt.timedelta(hours=HISTORY_LAG_HOURS))
    return {
        "latest_hour": db.latest_hour(con),
        "places": con.execute("SELECT COUNT(*) FROM places").fetchone()[0],
        "field_points": len(ids),
        # How far the history has got, and how many series are waiting for a read of it.
        "history": db.progress_summary(con, target),
        "wind_through": to_key(int(through)) if through else None,
        # Hours of this week without any reading: the collector was not running,
        # or the history that fills them in is still on its way.
        "missing_hours": len(db.missing_hours(con, hour_key(now - dt.timedelta(days=7)), hour_key(now))),
    }


@router.get("/status")
def status(request: Request):
    collector = request.app.state.collector
    now = utcnow()
    with db.connect() as con:
        info = stored_status(con, now)
    return {"now": iso(now), "collector": collector.status, **info}


def places_payload() -> dict:
    """The points the map draws and interpolates: the finest one of each area."""
    with db.connect() as con:
        ids = db.field_point_ids(con)
        rows = {
            row["place_id"]: row
            for row in con.execute("SELECT place_id, name, level, lat, lon, parent_name, last_seen FROM places")
        }
        districts = [
            {"name": name, "lat": lat, "lon": lon}
            for name, lat, lon in con.execute(
                """SELECT name, ROUND(lat, 3), ROUND(lon, 3) FROM places WHERE level = 'district'
                   GROUP BY name, ROUND(lat, 2), ROUND(lon, 2) ORDER BY name"""
            )
        ]
    return {
        "wind_detail": DETAIL_REGIONS,
        "places": [
            {key: rows[place_id][key] for key in ("place_id", "name", "level", "lat", "lon", "parent_name", "last_seen")}
            for place_id in ids
        ],
        "districts": districts,
    }


@router.get("/places")
def places():
    return places_payload()


@router.get("/series")
def series(start: str | None = None, end: str | None = None, days: float = 7, kinds: str = "pm25"):
    """Values per place per hour. ``kinds`` is a comma-separated list of
    ``pm25``, ``aqi_us``, ``aqi_cn``, ``pm10``."""
    keys = [key for key in kinds.split(",") if key in db.SERIES_INDEX][:len(SERIES)] or ["pm25"]
    start_key, end_key = _window(start, end, days)
    with db.connect() as con:
        ids = db.field_point_ids(con)
        hours, data = db.frames(con, start_key, end_key, ids, keys)
    return _frames(
        {
            "start": start_key, "end": end_key, "hours": hours, "ids": ids, "kinds": keys,
            "missing": db.MISSING, "scale": db.SCALE,
        },
        [data[key] for key in keys],
    )


@router.get("/city_daily")
def city_daily(days: int = db.CITY_BUNDLE_DAYS):
    """每个城市每天的实测均值（我们小时数据的平均 + 来源方的日均历史），全部为实测值。"""
    with db.connect() as con:
        return db.city_daily_bundle(con, max(1, min(days, db.CITY_BUNDLE_DAYS)))


@router.get("/wind")
def wind(start: str | None = None, end: str | None = None, days: float = 7):
    """East and north wind in centimetres per second, at 10 m and at 100 m, on
    the coarse grid over the whole country followed by the fine one over the
    detail regions. Four blocks, one per component, each hour by point."""
    start_key, end_key = _window(start, end, days)
    coarse, fine = wind_points()
    with db.connect() as con:
        hours, data = db.wind_frames(con, start_key, end_key, coarse + fine)
    return _frames(
        {
            "start": start_key, "end": end_key, "hours": hours,
            "coarse": len(coarse), "fine": len(fine),
            "lat": [lat for lat, _ in coarse + fine], "lon": [lon for _, lon in coarse + fine],
        },
        [data[name] for name in ("u10", "v10", "u100", "v100")],
    )


# These start work on the event loop, so they have to be async themselves:
# a plain def would run in a worker thread without a running loop.
@router.post("/collect/snapshot")
async def collect_snapshot(request: Request):
    """Read every rectangle now, whatever the schedule says."""
    collector = request.app.state.collector
    return {"started": collector.spawn("snapshot", collector.look())}


@router.post("/collect/backfill")
async def collect_backfill(request: Request, full: bool = False):
    """Read the history of what is due now; with ``full``, of every series once
    more, to check the real-time rows against it."""
    collector = request.app.state.collector
    if full:
        collector.verify_all = True
        return {"queued": True}
    return {"started": collector.spawn("backfill", collector.backfill())}


@router.post("/collect/wind")
async def collect_wind(request: Request):
    collector = request.app.state.collector
    return {"started": collector.spawn("wind", collector.refresh_wind(full=True))}
