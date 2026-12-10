"""Hourly wind on a regular grid of points, from Open-Meteo.

The free API is for non-commercial use; a commercial deployment should read the
NOAA GFS grids instead (US public domain).

It counts one call per point of a request, however many variables and hours the
request carries, and allows 600 calls a minute, 5,000 an hour and 10,000 a
day. Every answer says in its headers how many calls are left in the window
that is closest to its limit, and when that window starts again. The reads here
take no more than an even share of a minute, and wait for a window to start
again instead of being refused.
"""

from __future__ import annotations

import asyncio
import math
import time

import httpx

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HOURLY = "wind_speed_10m,wind_direction_10m,wind_speed_100m,wind_direction_100m"
CHUNK = 100  # points per request
CALLS_PER_MINUTE = 600
SECOND_PER_CALL = 60 / CALLS_PER_MINUTE * 1.05  # a little more than an even share of a minute
ATTEMPTS = 40  # a refused request is tried again once the window has started again
REQUEST_SECONDS = 20  # what one request is given to answer, when the read has to be over by a moment
LONGEST_WAIT = 26 * 3600  # seconds; a day's allowance starts again before that


def hour_key(stamp: str) -> str:
    """``2026-12-06T00:00`` -> ``2026-12-06T00:00Z``; the API is asked for UTC."""
    return stamp[:13] + ":00Z"


def _allowance(resp: httpx.Response) -> tuple[float, float]:
    """Calls left in the window that is closest to its limit, and seconds until
    that window starts again. Unknown when the headers are not there."""
    try:
        return float(resp.headers["x-ratelimit-remaining"]), float(resp.headers["x-ratelimit-reset"]) - time.time()
    except (KeyError, ValueError):
        return math.inf, 0.0


class OutOfTime(RuntimeError):
    """The time this read had is over before the grid was read. What came so
    far is stored; a later read goes on from there."""


def _left(deadline: float | None) -> float | None:
    return None if deadline is None else deadline - time.monotonic()


async def _get(client: httpx.AsyncClient, params: dict, on_wait, deadline: float | None = None) -> tuple[list, float, float]:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            resp = await client.get(FORECAST_URL, params=params)
        except httpx.TransportError as exc:
            if attempt == ATTEMPTS:
                raise RuntimeError(f"Open-Meteo did not answer: {exc}") from exc
            await asyncio.sleep(5 * attempt)
            continue
        left, again = _allowance(resp)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code == 429:
            # The allowance of an hour or a day is used up: wait until it starts again.
            try:
                again = max(again, float(resp.headers["retry-after"]))
            except (KeyError, ValueError):
                pass
            reason = body.get("reason") if isinstance(body, dict) else ""
            if _left(deadline) is not None and again + 2.0 > _left(deadline):
                raise OutOfTime(f"Open-Meteo 429: {reason or 'request limit exceeded'}")  # it would not start again before this read is over
            if attempt < ATTEMPTS and 0 <= again <= LONGEST_WAIT:
                on_wait(again + 2.0)
                await asyncio.sleep(again + 2.0)
                continue
            raise RuntimeError(f"Open-Meteo 429: {reason or 'request limit exceeded'}")
        if resp.status_code >= 400 or not isinstance(body, list):
            # One location comes back as an object, several as a list of them.
            if resp.status_code == 200 and isinstance(body, dict) and "hourly" in body:
                return [body], left, again
            reason = body.get("reason") if isinstance(body, dict) else str(body or resp.text)[:200]
            raise RuntimeError(f"Open-Meteo {resp.status_code}: {reason}")
        return body, left, again
    raise RuntimeError("Open-Meteo still refused the request after a whole day of waiting for its allowance")


def _where(chunk) -> dict:
    return {
        "latitude": ",".join(f"{lat:.2f}" for lat, _ in chunk),
        "longitude": ",".join(f"{lon:.2f}" for _, lon in chunk),
    }


def _rows(chunk, body: list) -> list[tuple]:
    rows = []
    for (lat, lon), location in zip(chunk, body):
        hourly = location["hourly"]
        for n, stamp in enumerate(hourly["time"]):
            s10, d10 = hourly["wind_speed_10m"][n], hourly["wind_direction_10m"][n]
            s100, d100 = hourly["wind_speed_100m"][n], hourly["wind_direction_100m"][n]
            if s10 is None or d10 is None:
                continue
            rows.append((hour_key(stamp), lat, lon, s10, d10, s100, d100))
    return rows


async def fetch_grid(
    client: httpx.AsyncClient, points, past_days: int | None = None, past_hours: int | None = None,
    forecast_days: int | None = None, forecast_hours: int | None = None, on_progress=None, on_wait=lambda seconds: None,
    on_rows=None, done: int = 0, deadline: float | None = None,
) -> list[tuple]:
    """Rows of (data_hour, lat, lon, speed10, dir10, speed100, dir100) for every point.

    Days or hours say how far back and ahead to read, from the current hour.
    Hours are what the collector asks for once it has read before: only what
    is new since then, plus a forecast. ``on_progress`` hears how many requests
    are done of how many, ``on_wait`` how long the next one waits, and
    ``on_rows`` gets the rows of each request as they come. ``done`` points at
    the start were read already by an earlier attempt that was cut short.
    ``deadline`` is a moment on the monotonic clock by which the read has to
    be over: when the next request could not finish before it, the read stops
    with ``OutOfTime`` and keeps what it has.
    """
    when = {"hourly": HOURLY, "wind_speed_unit": "ms", "timezone": "UTC"}
    if past_days is not None:
        when["past_days"] = past_days
    if past_hours is not None:
        when["past_hours"] = past_hours
    if forecast_days is not None:
        when["forecast_days"] = forecast_days
    if forecast_hours is not None:
        when["forecast_hours"] = forecast_hours
    done -= done % CHUNK
    rows: list[tuple] = []
    requests = math.ceil((len(points) - done) / CHUNK)
    for number, start in enumerate(range(done, len(points), CHUNK), 1):
        chunk = points[start:start + CHUNK]
        if _left(deadline) is not None and _left(deadline) < REQUEST_SECONDS:
            raise OutOfTime("the time for this read is over")
        body, left, again = await _get(client, when | _where(chunk), on_wait, deadline)
        arrived = _rows(chunk, body)
        rows.extend(arrived)
        if on_rows:
            on_rows(arrived)
        if on_progress:
            on_progress(number, requests)
        left_to_read = len(points) - start - CHUNK
        if left_to_read > 0:
            # An even share of a minute; longer when the window that is running
            # out has too little left for the next request.
            wait = SECOND_PER_CALL * len(chunk)
            if left < min(CHUNK, left_to_read) and 0 <= again <= LONGEST_WAIT:
                wait = max(wait, again + 1.0)
            if _left(deadline) is not None and wait + REQUEST_SECONDS > _left(deadline):
                raise OutOfTime("the time for this read is over")  # the next request would not fit
            on_wait(wait)
            await asyncio.sleep(wait)
    return rows
