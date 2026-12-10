#!/usr/bin/env python3
"""Work out the rectangles the collector asks the station source for.

The source answers one request per rectangle and keeps its answer short: a big
rectangle comes back with only provinces and cities, a small one with districts
and single stations. This walks a quadtree over China, compares each rectangle
with its four quarters and keeps the rectangle whenever the quarters would not
add a district or city. Dense areas end up with small rectangles, empty ones
with none.

The result is written to app/tiles.json. Run it once, and again only when the
region changes or the source changes what it returns:

    uv run python tools/plan_tiles.py [--min-leaf 2]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "app" / "tiles.json"
PROVINCES = ROOT / "web" / "geo" / "provinces.json"

sys.path.insert(0, str(ROOT))  # to read the app's own source client and place types
from app import db  # noqa: E402
from app.sources.air_matters import AirMatters  # noqa: E402

ROOT_SIZE = 16.0  # degrees; every level below is half of the one above
KEYS = ("china/", "taiwan/", "hong-kong/", "macau/")  # what counts as national
COARSE = ("province", "city", "district")  # what a rectangle has to keep complete
INTERVAL = 0.4  # seconds of rest between probe requests


class Tile:
    def __init__(self, lat: float, lon: float, size: float) -> None:
        self.lat, self.lon, self.size = lat, lon, size
        self.children: list[Tile] = []
        self.rows: list[dict] | None = None

    @property
    def key(self):
        return (round(self.lat, 4), round(self.lon, 4), round(self.size, 4))

    def split(self) -> list["Tile"]:
        half = self.size / 2
        return [Tile(self.lat + a * half, self.lon + b * half, half) for a in (0, 1) for b in (0, 1)]

    def as_dict(self) -> dict:
        return {
            "name": f"{self.lat:g}:{self.lon:g}",
            "center_lat": self.lat + self.size / 2,
            "center_lon": self.lon + self.size / 2,
            "span_lat": self.size,
            "span_lon": self.size,
        }

    def __repr__(self) -> str:
        return f"Tile({self.lat:g},{self.lon:g},{self.size:g})"


def ring(points) -> tuple[float, float, float, float]:
    lats = [p[1] for p in points]
    lons = [p[0] for p in points]
    return min(lons), min(lats), max(lons), max(lats)


def china_boxes() -> list[tuple[float, float, float, float]]:
    """West, south, east, north of every province, from the boundary file."""
    data = json.loads(PROVINCES.read_text())
    boxes = []
    for feature in data["features"]:
        geometry = feature["geometry"]
        polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
        points = [p for polygon in polygons for p in polygon[0]]
        boxes.append(ring(points))
    return boxes


def overlaps(tile: Tile, boxes, margin: float = 0.5) -> bool:
    for west, south, east, north in boxes:
        if tile.lon < east + margin and tile.lon + tile.size > west - margin and tile.lat < north + margin and tile.lat + tile.size > south - margin:
            return True
    return False


def national(rows: list[dict]) -> dict[str, dict]:
    return {
        row["place"]["place_id"]: row
        for row in rows
        if (row["place"].get("url_key") or "").startswith(KEYS)
    }


def coarse_ids(rows) -> set[str]:
    return {pid for pid, row in national(rows).items() if db.level_of(row["place"].get("type")) in COARSE}


class Planner:
    def __init__(self, http: httpx.AsyncClient, boxes) -> None:
        self.air = AirMatters(http, min_interval=INTERVAL)
        self.boxes = boxes
        self.requests = 0
        self.leaves: list[Tile] = []

    async def fetch(self, tile: Tile) -> list[dict]:
        if tile.rows is None:
            tile.rows = await self.air.map_data(SimpleNamespace(**tile.as_dict()), "aqi_us")
            self.requests += 1
        return tile.rows

    async def walk(self, tile: Tile, min_leaf: float) -> bool:
        """Plan a rectangle. False when neither it nor its quarters hold a national place."""
        rows = await self.fetch(tile)
        tile.children = [child for child in tile.split() if overlaps(child, self.boxes)] if tile.size / 2 >= min_leaf else []
        if not tile.children:
            if not national(rows):
                return False
            self.leaves.append(tile)
            return True
        for child in tile.children:
            await self.fetch(child)
        union: dict[str, dict] = {}
        for child in tile.children:
            union.update(national(child.rows))
        if coarse_ids(rows) >= coarse_ids([row for row in union.values()]):
            # the quarters would add no district or city: the rectangle is enough
            if not national(rows):
                return False
            self.leaves.append(tile)
            return True
        kept = [child for child in tile.children if await self.walk(child, min_leaf)]
        if not kept:
            return False
        return True


async def main() -> None:
    parser = argparse.ArgumentParser(description="Plan the rectangles for national collection.")
    parser.add_argument("--min-leaf", type=float, default=2.0, help="smallest rectangle, in degrees (default 2)")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    boxes = china_boxes()
    west, south, east, north = (
        min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes),
    )
    async with httpx.AsyncClient(timeout=40) as http:
        planner = Planner(http, boxes)
        started = time.time()
        roots = []
        lat = floor_to(south, ROOT_SIZE)
        while lat < north:
            lon = floor_to(west, ROOT_SIZE)
            while lon < east:
                tile = Tile(lat, lon, ROOT_SIZE)
                if overlaps(tile, boxes):
                    roots.append(tile)
                lon += ROOT_SIZE
            lat += ROOT_SIZE
        for root in roots:
            await planner.walk(root, args.min_leaf)
        places: dict[str, dict] = {}
        for leaf in planner.leaves:
            places.update(national(leaf.rows))
        # stations of the planned rectangles are also what the collector will see
        parents = {(row["place"].get("parent") or {}).get("place_id") for row in places.values()}
        field = [pid for pid in places if pid not in parents]
        levels: dict[str, int] = {}
        for row in places.values():
            level = db.level_of(row["place"].get("type"))
            levels[level] = levels.get(level, 0) + 1
        sizes: dict[str, int] = {}
        for leaf in planner.leaves:
            sizes[str(leaf.size)] = sizes.get(str(leaf.size), 0) + 1
        tiles = sorted(planner.leaves, key=lambda t: (t.lat, t.lon))
        payload = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "min_leaf": args.min_leaf,
            "requests_per_look": 2 * len(tiles),
            "places": len(places),
            "field_points": len(field),
            "levels": levels,
            "rectangles_by_size": sizes,
            "tiles": [tile.as_dict() for tile in tiles],
        }
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
        print(
            f"{planner.requests} probe requests in {time.time() - started:.0f} s; {len(tiles)} rectangles "
            f"({sizes}); {len(places)} national places, {len(field)} of them field points; "
            f"levels {levels}; a full look costs {2 * len(tiles)} requests. Written to {args.out}."
        )


def floor_to(value: float, step: float) -> float:
    return int(value // step) * step


if __name__ == "__main__":
    asyncio.run(main())
