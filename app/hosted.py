"""One run of the collector where nothing keeps running: a scheduled job.

    uv run python -m app.hosted --state state --out site
    uv run python -m app.hosted --state state --out site --wind
    uv run python -m app.hosted --state state --out site --no-collect

The state is the database in ``--state``. A run that starts before the look
of its hour is due reads the history that is waiting until then; then it
looks, and again at what it could not read, and reads more history (with
``--wind`` it reads the wind instead); works out the daily average of every
city from the readings there are; keeps
only the last ``--keep-days`` days; and writes into ``--out`` all the page
needs as plain files: the page itself and its data. A static site serves
those, and nothing runs behind the page. With ``--no-collect`` nothing is
asked of the sources: that is how a new state is seeded from a database that
was collected somewhere else.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import json
import os
import shutil
import sys
from pathlib import Path

FIRST_KIND = "aqi_us"  # the page opens with this one
FIRST_HOUR_SHARE = 0.03  # an hour counts as having data from where this share of the places has a reading
GOOGLE_TAG_ID = "GTM-KT69XVDT"  # the site's Google tag (Google Analytics); it is public, every visitor's browser reads it


def data_start(hours: list[str], blocks: dict, ids: list[str]) -> int:
    """Where the data of a window really begins: the first hour of it that has
    readings for ``FIRST_HOUR_SHARE`` of the places, looked at in the kind the
    page opens with (a stray reading does not count, and the page starts
    playing where this says). The hours before may be empty for good, when they
    are older than the publisher's history: a timeline that starts before its
    data has a dead stretch on the left, and its playback does not start at the
    beginning."""
    from . import db  # imported here, as everywhere in this module: the data folder is set by main()
    count = len(ids)
    needed = count * FIRST_HOUR_SHARE
    for kind in [FIRST_KIND] + [other for other in blocks if other != FIRST_KIND]:
        block = blocks[kind]
        for hour in range(len(hours)):
            row = block[hour * count:(hour + 1) * count]
            if sum(value != db.MISSING for value in row) >= needed:
                return hour
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", required=True, type=Path, help="the folder of the database")
    parser.add_argument("--out", required=True, type=Path, help="the folder the page and its data are written to")
    parser.add_argument("--keep-days", type=int, default=5)
    parser.add_argument("--early-minutes", type=float, default=20, help="how long a run that is early may read history before the look of its hour is due")
    parser.add_argument("--history-minutes", type=float, default=20, help="how long to read history that is waiting, after the look")
    parser.add_argument("--wind-minutes", type=float, default=15, help="how long the wind may take, waiting for the source's allowance included")
    parser.add_argument("--city-history-minutes", type=float, default=15, help="how long a run may read of the cities' daily history, until all of it is in")
    parser.add_argument("--wind", action="store_true", help="read only the wind")
    parser.add_argument("--no-collect", action="store_true", help="ask nothing of the sources: only keep the last days and write the files")
    args = parser.parse_args()
    # The app reads the folder from the environment when it is imported, so it goes there first.
    os.environ["DUSTTRACK_DATA_DIR"] = str(args.state)
    summary = asyncio.run(run(args))
    print(json.dumps(summary, ensure_ascii=False, indent=1))


async def until_the_look(collector, early_minutes: float) -> None:
    """A run that starts before the look of its hour is due reads the history
    that is waiting until then, for at most ``early_minutes`` minutes; the
    rest of the time it waits. Runs come one after the other and the one
    before usually ends a few minutes after its look, so this is where a large
    part of the history is read. A run that starts late in the minute of the
    look, with too little of it left for a look to get through, waits for the
    next hour's: from about :54 the first places show the reading of the hour
    that is ending, which belongs to no hour a look could name."""
    from .collector import LOOK_CLEARANCE, LOOK_LEAST, look_ends, next_look
    from .timeutil import utcnow

    now = utcnow()
    due = next_look(now)
    if now >= look_ends(now) - LOOK_LEAST:
        due = next_look(now + dt.timedelta(hours=1))
    if now >= due:
        return
    until = min(due - LOOK_CLEARANCE, now + dt.timedelta(minutes=early_minutes))
    if until > now:
        await collector.run_now("early", collector.backfill(deadline=until, name="early"))
    while utcnow() < due:
        await asyncio.sleep(min(30, (due - utcnow()).total_seconds()))


async def run(args) -> dict:
    import httpx

    from . import db
    from .collector import LOOK_LAG, LOOK_THIN_SHARE, Collector, look_ends
    from .timeutil import hour_key, utcnow

    db.init()
    report: dict = {}  # what the run asked of the sources and how that went
    if not args.no_collect:
        async with httpx.AsyncClient() as http:
            collector = Collector(http)
            if args.wind:
                await collector.run_now("wind", collector.refresh_wind(deadline=utcnow() + dt.timedelta(minutes=args.wind_minutes)))
            else:
                await until_the_look(collector, args.early_minutes)
                label = hour_key(utcnow() - LOOK_LAG)
                with db.connect() as con:
                    stored, known = db.last_look(con, label), len(db.field_point_ids(con))
                if stored and stored[1] and stored[0] >= LOOK_THIN_SHARE * known:
                    # 这一个小时已经看过，而且看得全（上一轮看完之后没能收场，这一轮紧跟着来）：再看一遍，
                    # 已经发布下一小时的站点会被记到这一小时名下，所以不再看。
                    collector.finished("snapshot", "这个小时已经看过，看得全")
                    collector.status["last_look"] = {"state": "skipped", "data_hour": label, "fetched_at": None}
                else:
                    await collector.run_now("snapshot", collector.look_again(deadline=look_ends(utcnow())))
                    look, job = collector.status["last_look"], collector.status["jobs"]["snapshot"]
                    if job["state"] == "error":
                        raise SystemExit(f"看实时读数时出错：{job['message']}")
                    if not look["places"]:
                        # Nothing was read. Going on would put the page of the hour before online
                        # again under a green tick; a failed run is what gets seen.
                        raise SystemExit(f"来源方一个点位都没有给：{look['failed_rectangles']} 个矩形没有读到，见上面的日志")
                    if not collector.resting():  # otherwise the source is in trouble, and is left alone until the next run
                        await collector.run_now("probe", collector.probe_history())  # one place tells how far the history has got
                        await collector.run_now("backfill", collector.backfill(deadline=utcnow() + dt.timedelta(minutes=args.history_minutes)))
                    print("last look:", json.dumps(look, ensure_ascii=False))
            for name, job in collector.status["jobs"].items():
                print(f"{name}: {job['state']}, {job['done']} of {job['total']}, {job['message']}")
            report = {"look": collector.status.get("last_look"), "jobs": collector.status["jobs"]}

    # 城市日均。这里没有常驻的循环，所以每轮自己算：日均值由库里的小时读数重算（纯本地），
    # 来源方的日均历史只读到这一轮的时间用完，下一轮从记下的地方接着。
    async with httpx.AsyncClient() as http:
        collector = Collector(http)
        await collector.run_now("citydaily", collector.recompute_city_daily())
        if not args.no_collect:
            await collector.run_now(
                "dailyhistory", collector.backfill_city_daily_history(deadline=utcnow() + dt.timedelta(minutes=args.city_history_minutes))
            )
        for name, job in collector.status["jobs"].items():
            print(f"{name}: {job['state']}, {job['done']} of {job['total']}, {job['message']}")
        jobs = report.setdefault("jobs", {})
        jobs.update(collector.status["jobs"])

    now = utcnow()
    with db.connect() as con:
        db.prune(con, hour_key(now - dt.timedelta(days=args.keep_days)))
    with db.connect() as con:  # the pages the dropped rows leave are given back before the file is kept
        con.execute("VACUUM")
    with db.connect() as con:
        return write_site(con, args.out, args.keep_days, now) | report


def write_frames(path: Path, header: dict, blocks) -> None:
    """A frame as the page reads it, plain and gzipped. A static site does not
    compress this kind of file itself, and these are four times smaller gzipped;
    the page unpacks the gzipped one where the browser can, and falls back on
    the plain one where it cannot."""
    from .api import pack

    frame = pack(header, blocks)
    path.write_bytes(frame)
    path.with_name(path.name + ".gz").write_bytes(gzip.compress(frame, compresslevel=9, mtime=0))


def page_with_google_tag(page: str) -> str:
    """The page as it goes online: the site's Google tag at the top of
    ``<head>``, where Google asks for it, once. Only the hosted page carries
    it: the page the local service shows is one person's tool and has no reason
    to tell Google about itself."""
    if "googletagmanager.com" in page:
        raise ValueError("页面上已经有 Google 代码了：每个网页只能添加一个")
    tag = (
        "  <!-- Google 代码（Google Analytics）：访问统计，会写 cookie；设置页里有一行说明 -->\n"
        f'  <script async src="https://www.googletagmanager.com/gtm.js?id={GOOGLE_TAG_ID}"></script>\n'
        "  <script>\n"
        "    window.dataLayer = window.dataLayer || [];\n"
        "    function gtag(){dataLayer.push(arguments);}\n"
        "    gtag('js', new Date());\n"
        "  </script>\n"
    )
    charset = '<meta charset="utf-8">\n'  # the charset comes first; the tag follows it
    start = page.index(charset) + len(charset) if charset in page else page.index("<head>\n") + len("<head>\n")
    return page[:start] + tag + page[start:]


def write_site(con, out: Path, days: int, now: dt.datetime) -> dict:
    """The page and its data as plain files in ``out``; returns what the status
    file says."""
    from . import db
    from .api import places_payload, stored_status
    from .collector import wind_points
    from .config import SERIES, WEB_DIR
    from .timeutil import iso, shift_hours, to_key

    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(WEB_DIR, out)
    (out / ".nojekyll").touch()  # the files are served as they are
    data = out / "data"
    data.mkdir()
    places = places_payload()
    ids = [place["place_id"] for place in places["places"]]
    info = stored_status(con, now)
    latest = info["latest_hour"]
    has_wind = db.wind_ready(con)
    through = db.get_setting(con, "wind_through")
    summary = {
        "now": iso(now), "days": days, "latest_hour": latest, "field_points": len(ids),
        "history": info["history"], "wind": has_wind,
        "wind_through": to_key(int(through)) if through else None,
    }
    (data / "places.json").write_bytes(json.dumps(places, ensure_ascii=False, separators=(",", ":")).encode())
    (data / "status.json").write_bytes(
        json.dumps(summary | {"collector": {"jobs": {}}}, ensure_ascii=False, separators=(",", ":")).encode()
    )
    if latest:  # a state that has not collected anything yet gets a page that says so
        first = shift_hours(latest, -(days * 24 - 1))
        hours, blocks = db.frames(con, first, latest, ids, list(SERIES))
        # 时间轴从有数据的那一小时开始，不是从“几天前”开始：开头可能是空的（更早的小时已经无从读起），
        # 留着它，进度条左边一段是死的，播放也不从头上开始。
        start = data_start(hours, blocks, ids)
        hours, first = hours[start:], hours[start]
        count = len(ids)
        blocks = {kind: block[start * count:] for kind, block in blocks.items()}
        for kind in SERIES:  # one file per kind, so that the page reads the others only when they are asked for
            write_frames(
                data / f"{kind}.bin",
                {"start": first, "end": latest, "hours": hours, "ids": ids, "kinds": [kind], "missing": db.MISSING, "scale": db.SCALE},
                [blocks[kind]],
            )
        if has_wind:
            coarse, fine = wind_points()
            hours, blocks = db.wind_frames(con, first, latest, coarse + fine)
            write_frames(
                data / "wind.bin",
                {
                    "start": first, "end": latest, "hours": hours, "coarse": len(coarse), "fine": len(fine),
                    "lat": [lat for lat, _ in coarse + fine], "lon": [lon for _, lon in coarse + fine],
                },
                [blocks[name] for name in ("u10", "v10", "u100", "v100")],
            )
    # 城市日均排名的数据包（面板打开时才读取；gz 优先，普通文件兜底）
    with db.connect() as con:
        bundle = json.dumps(db.city_daily_bundle(con), ensure_ascii=False, separators=(",", ":")).encode()
    (data / "city_daily.json").write_bytes(bundle)
    (data / "city_daily.json.gz").write_bytes(gzip.compress(bundle, compresslevel=9, mtime=0))

    # What tells the page that it is on its own, and what there is for it.
    settings = {"days": days, "wind": has_wind, "first": FIRST_KIND}  # 打开先看美标 AQI
    (out / "static" / "hosted.js").write_text("window.DUSTTRACK_HOSTED = " + json.dumps(settings) + ";\n")
    stamp = now.strftime("%Y%m%dT%H%M")  # 每轮都变：浏览器和cdn不会再拿上一轮的旧脚本
    index = out / "index.html"
    page = page_with_google_tag(index.read_text())
    for name in ("app.js", "style.css"):
        page = page.replace(f"static/{name}", f"static/{name}?v={stamp}")
    index.write_text(page)
    source = (out / "static" / "app.js").read_text()
    for module in ("color.js", "field.js", "mapview.js", "wind.js", "export.js", "record.js"):
        source = source.replace(f"./{module}", f"./{module}?v={stamp}")
    (out / "static" / "app.js").write_text(source)
    return summary


if __name__ == "__main__":
    sys.exit(main())
