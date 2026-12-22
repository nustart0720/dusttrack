#!/usr/bin/env python3
"""Check what the real-time feed said against the history that arrived later.

The collector files a real-time reading under the hour before the clock hour
in which it was read. This shows whether that was right. For every reading
that both the feed and the history have, it counts how often the feed's value
equals the history's value of the same hour and of the neighbouring hours; the
offset with the most agreement is the hour the feed's readings really belong
to. It is counted for every filed hour on its own, so one night's late release
cannot hide behind the rest.

Run on 2026-12-22, before the history's hours were set right, the best offset
was +1 hour for every single hour (70 per cent against 16 at 0): the real-time
readings were right, and the publisher's history names an hour by its end, one
later than the hour it is about. The collector takes that hour off a history
now, and the best offset is 0 (90 per cent). If it ever is +1 again for most
hours, the history is being kept under the hour it is named by once more.

History trails by about half a day, so the newest hours have nothing to
compare against yet. ``--fetch N`` reads the history of N places now, without
storing it, to compare hours the collector has not read yet:

    uv run python tools/audit_hours.py
    uv run python tools/audit_hours.py --fetch 40
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # to read the app's own source client
from app.collector import history_hour  # noqa: E402
from app.sources.air_matters import AirMatters  # noqa: E402
from app.timeutil import to_key, to_num  # noqa: E402

SERIES = {0: ("pm25", ""), 3: ("pm10", "")}  # concentrations as the publisher reports them, not an index rounded from them
TOLERANCE = 1  # in tenths of a unit
OFFSETS = range(-3, 4)


def load(db_path: Path) -> tuple[dict, list, list]:
    """The history the collector has read, what the feed said, and the points to read if asked to."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        history: dict = {}
        for pid, series, hour, value in con.execute(
            "SELECT place_id, series, hour, value FROM readings WHERE source = 1 AND series IN (0, 3)"
        ):
            history.setdefault((pid, series), {})[hour] = value
        feed = con.execute("SELECT place_id, series, hour, value FROM snapshot_log WHERE series IN (0, 3)").fetchall()
        ids = [row[0] for row in con.execute("SELECT place_id FROM places ORDER BY place_id")]
    finally:
        con.close()
    return history, feed, ids


async def fetch(history: dict, feed: list, ids: list, count: int) -> int:
    """Read the history of ``count`` places that have feed readings nothing has been compared with yet."""
    waiting = Counter(pid for pid, series, hour, value in feed if hour not in history.get((pid, series), {}))
    chosen = [pid for pid in ids if waiting[pid]][:count]
    if not chosen:
        return 0
    async with httpx.AsyncClient(timeout=30) as http:
        air = AirMatters(http)
        for pid in chosen:
            for series, (kind, standard) in SERIES.items():
                try:
                    points = await air.history(pid, kind, standard or "aqi_us")
                except Exception as exc:  # noqa: BLE001 - a place that cannot be read is skipped
                    print(f"  {pid} {kind}: {exc}")
                    continue
                for point in points:
                    hour = history_hour(point.get("time"))  # named by its end by the publisher, as the collector keeps it
                    try:
                        value = round(float(point.get("value")) * 10)
                    except (TypeError, ValueError):
                        continue
                    if hour is not None:
                        history.setdefault((pid, series), {})[to_num(hour)] = value
    return len(chosen)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check the real-time readings against the history.")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "dusttrack.db", help="database to read")
    parser.add_argument("--fetch", type=int, default=0, metavar="N", help="read the history of N places first, without storing it")
    args = parser.parse_args()

    history, feed, ids = load(args.db)
    if args.fetch:
        read = asyncio.run(fetch(history, feed, ids, args.fetch))
        print(f"读了 {read} 个点位的历史（只用于对照，没有入库）。")

    compared: Counter = Counter()
    same: Counter = Counter()
    by_hour: dict[int, tuple[Counter, Counter]] = {}
    entries = 0  # feed readings that have history to compare with
    for pid, series, hour, value in feed:
        series_values = history.get((pid, series))
        if not series_values:
            continue
        hour_compared, hour_same = by_hour.setdefault(hour, (Counter(), Counter()))
        matched = False
        for offset in OFFSETS:
            other = series_values.get(hour + offset)
            if other is None:
                continue
            matched = True
            compared[offset] += 1
            hour_compared[offset] += 1
            if abs(other - value) <= TOLERANCE:
                same[offset] += 1
                hour_same[offset] += 1
        entries += matched

    if not compared:
        print("还没有可以对照的读数：实时读数所在小时的历史尚未到达。等历史补齐后再运行，或加 --fetch N 现在读几个点位的历史。")
        return

    def best(counted: Counter, agreed: Counter) -> tuple[int, float] | None:
        rates = {offset: agreed[offset] / counted[offset] for offset in OFFSETS if counted[offset]}
        return max(rates.items(), key=lambda item: item[1]) if rates else None

    print("\n每个归档小时单独看：实时读数与历史值一致的比例。偏移 0 的比例高，说明归档的小时是对的。")
    wrong = 0
    for hour in sorted(by_hour):
        hour_compared, hour_same = by_hour[hour]
        top = best(hour_compared, hour_same)
        cells = "  ".join(
            f"{offset:+d} 小时 {hour_same[offset] / hour_compared[offset]:5.1%}" for offset in (-1, 0, 1) if hour_compared[offset]
        )
        if top is None:
            print(f"  {to_key(hour)}  没有可对照的值")
            continue
        if top[0] != 0:
            wrong += 1
        print(f"  {to_key(hour)}  {cells}   最一致的是 {top[0]:+d} 小时")

    print(f"\n合计：{entries} 组读数，{len(by_hour)} 个小时")
    for offset in OFFSETS:
        if compared[offset]:
            print(f"  历史标签 {offset:+d} 小时: 一致 {same[offset]} / {compared[offset]}，{100 * same[offset] / compared[offset]:.1f}%")

    overall = best(compared, same)
    if overall and overall[0] == 0:
        print(f"\n实时读数与同一小时标签的历史值最一致（{overall[1]:.1%}）：按时钟归档的小时是对的。")
        if wrong:
            print(f"有 {wrong} 个小时单独看时更像别的偏移，见上表。")
    elif overall:
        print(
            f"\n实时读数更像历史标签 {overall[0]:+d} 小时的值（{overall[1]:.1%}，同一小时只有 "
            f"{same[0] / compared[0]:.1%}）：读数归档的小时需要相应调整。"
        )


if __name__ == "__main__":
    main()
