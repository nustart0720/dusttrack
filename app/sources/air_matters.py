"""Access to the endpoints behind air-quality.com, the website of 在意空气.

These are the calls the site's own pages make. They need no key, but they are
undocumented, so everything is kept behind this one module and throttled. When
the project gets a token for the official API, only this file has to change.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

import httpx

from ..config import REQUEST_INTERVAL
from ..timeutil import parse_source_time

log = logging.getLogger("dusttrack.air_matters")

BASE_URL = "https://air-quality.com/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)

__all__ = ["AirMatters", "parse_source_time"]


class AirMatters:
    def __init__(self, client: httpx.AsyncClient, min_interval: float = REQUEST_INTERVAL) -> None:
        self._client = client
        self._min_interval = min_interval
        self._lock = asyncio.Lock()
        self._finished = 0.0

    async def _post(self, path: str, data: dict) -> dict:
        # One request at a time, with a rest after each one.
        async with self._lock:
            last_error: Exception | None = None
            for attempt in range(1, 4):
                pause = self._min_interval - (time.monotonic() - self._finished)
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    resp = await self._client.post(
                        BASE_URL + path,
                        data=data,
                        headers={"User-Agent": USER_AGENT, "X-Requested-With": "XMLHttpRequest"},
                    )
                    resp.raise_for_status()
                    return resp.json()
                except (httpx.HTTPError, ValueError) as exc:
                    last_error = exc
                    log.warning("air-quality.com %s failed (attempt %d): %s", path, attempt, exc)
                    if attempt < 3:
                        await asyncio.sleep(3.0 * attempt)
                finally:
                    self._finished = time.monotonic()
            raise RuntimeError(f"air-quality.com {path} failed three times: {last_error}") from last_error

    async def map_data(self, tile, standard: str, lang: str = "zh-Hans") -> list[dict]:
        """Latest readings of every place inside a rectangle."""
        body = await self._post("data/get_map_data", {
            "center_lat": tile.center_lat, "center_lon": tile.center_lon,
            "span_lat": tile.span_lat, "span_lon": tile.span_lon,
            "standard": standard, "lang": lang,
        })
        if not body.get("success"):
            raise RuntimeError(f"map data for tile {tile.name} was refused: {body}")
        return body["data"]["map"]

    async def reference_time(self, lat: float, lon: float, standard: str = "aqi_us") -> dt.datetime | None:
        """The publisher's update time of the latest reading near a point."""
        body = await self._post("data/get_nearby_data", {
            "lat": lat, "lon": lon, "standard": standard, "lang": "zh-Hans",
        })
        for item in (body.get("data") or {}).get("nearby") or []:
            stamp = parse_source_time((item.get("latest") or {}).get("update_time"))
            if stamp:
                return stamp
        return None

    async def history(self, place_id: str, kind: str, standard: str, interval: str = "hourly") -> list[dict]:
        """Hourly values of one place and one kind, about the last three days."""
        body = await self._post("data/get_history_data", {
            "place_id": place_id, "kind": kind, "standard": standard,
            "interval": interval, "lang": "zh-Hans",
        })
        points = []
        for block in ((body.get("data") or {}).get("history") or []):
            for point in block.get("data") or []:
                if point.get("value") not in (None, ""):
                    points.append(point)
        return points
