#!/usr/bin/env python3
"""Build the boundary files the web map draws, from Aliyun DataV GeoAtlas.

The atlas is in WGS-84, the same system as the station coordinates. The files
are simplified so the map loads fast; rebuild only when the region changes:

    python3 tools/build_geo.py
"""

from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.request
from pathlib import Path

ATLAS = "https://geo.datav.aliyun.com/areas_v3/bound/{}.json"
OUT = Path(__file__).resolve().parent.parent / "web" / "geo"
HEADERS = {"User-Agent": "dusttrack/0.1 (local prototype)"}
SUFFIXES = ("特别行政区", "维吾尔自治区", "壮族自治区", "回族自治区", "自治区", "自治州", "地区", "省", "市", "盟", "县")


def fetch(code: str) -> dict:
    request = urllib.request.Request(ATLAS.format(code), headers=HEADERS)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def short_name(name: str) -> str:
    for suffix in SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


def simplify(points: list, tolerance: float) -> list:
    """Douglas-Peucker, so a boundary keeps its shape with far fewer points."""
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = points[a]
        bx, by = points[b]
        dx, dy = bx - ax, by - ay
        norm = math.hypot(dx, dy)
        best, chosen = -1.0, -1
        for i in range(a + 1, b):
            px, py = points[i]
            if norm == 0:
                distance = math.hypot(px - ax, py - ay)
            else:
                distance = abs(dy * px - dx * py + bx * ay - by * ax) / norm
            if distance > best:
                best, chosen = distance, i
        if best > tolerance:
            keep[chosen] = True
            stack.extend(((a, chosen), (chosen, b)))
    return [point for point, wanted in zip(points, keep) if wanted]


PRECISION = 3  # decimals of a degree: about 10 m, far below what the map shows
TINY = 0.03  # degrees: an island smaller than this is invisible at the scales we draw


def compact(geometry: dict, tolerance: float) -> dict:
    polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
    out = []
    for polygon in polygons:
        flat = [point for ring in polygon for point in ring]
        xs = [point[0] for point in flat]
        ys = [point[1] for point in flat]
        if max(xs) - min(xs) < TINY and max(ys) - min(ys) < TINY:
            continue  # a speck of an island
        rings = []
        for n, ring in enumerate(polygon):
            ring = [(point[0], point[1]) for point in ring]
            area = abs(sum(ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1] for i in range(len(ring) - 1)))
            if n > 0 and area < tolerance * tolerance:
                continue  # a tiny hole or islet
            reduced = simplify(ring, tolerance)
            if len(reduced) < 4:
                if n > 0:
                    continue
                reduced = ring
            rings.append([[round(x, PRECISION), round(y, PRECISION)] for x, y in reduced])
        if rings:
            out.append(rings)
    return {"type": "MultiPolygon", "coordinates": out}


def feature(source: dict, tolerance: float, extra: dict | None = None) -> dict:
    props = source["properties"]

    def point(text):
        value = json.loads(text) if isinstance(text, str) else text
        return [round(value[0], PRECISION), round(value[1], PRECISION)] if value else None

    label = point(props.get("centroid")) or point(props.get("center"))
    return {
        "type": "Feature",
        "properties": {
            "adcode": props["adcode"], "name": props["name"], "short": short_name(props["name"]),
            "label": label, **(extra or {}),
        },
        "geometry": compact(source["geometry"], tolerance),
    }


def write(name: str, features: list) -> None:
    path = OUT / name
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False, separators=(",", ":")))
    points = sum(len(ring) for f in features for polygon in f["geometry"]["coordinates"] for ring in polygon)
    print(f"  {name}: {len(features)} 个区域, {points} 个点, {path.stat().st_size / 1024:.0f} KB")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    china = fetch("100000_full")
    provinces = [f for f in china["features"] if f["properties"].get("level") == "province"]
    write("provinces.json", [feature(f, 0.01) for f in provinces])

    cities, missing = [], []
    for province in provinces:
        code = province["properties"]["adcode"]
        try:
            children = fetch(f"{code}_full")["features"]
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue  # the atlas has no subdivisions for this one
            missing.append(f"{code}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - report and carry on with the rest
            missing.append(f"{code}: {exc}")
            continue
        owner = short_name(province["properties"]["name"])
        cities.extend(
            feature(child, 0.005, {"province": owner})
            for child in children
            if child["properties"]["adcode"] != code
        )
    write("cities.json", cities)
    for line in missing:
        print("  could not fetch", line, file=sys.stderr)
    sys.exit(1 if missing else 0)


if __name__ == "__main__":
    main()
