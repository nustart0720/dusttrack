"""How the wind reads keep to the allowance of their source, without any network:

    uv run python -m unittest discover -s tests
"""

from __future__ import annotations

import time
import unittest
from unittest import mock

import httpx

from app.sources import open_meteo

HOUR = open_meteo.hour_key("2026-12-09T10:00")



def answer_of_one_object() -> httpx.Response:
    """A good answer for one point, as an object instead of a list of them."""
    return httpx.Response(200, headers=_allowance("599.0", 40.0), json={
        "latitude": 42.8, "longitude": 120.3, "hourly": {
            "time": [HOUR], "wind_speed_10m": [3.0], "wind_direction_10m": [90.0],
            "wind_speed_100m": [6.0], "wind_direction_100m": [180.0],
        },
    })


class Client:
    """Answers in order, one per request."""

    def __init__(self, answers: list) -> None:
        self.answers = answers
        self.requests: list[dict] = []

    async def get(self, url, params) -> httpx.Response:
        self.requests.append(params)
        answer = self.answers.pop(0)
        return answer() if callable(answer) else answer


def answer(count: int, left: str = "500.0", again: float = 40.0) -> httpx.Response:
    """A good answer for ``count`` points with one hour of wind for each."""
    return httpx.Response(200, headers=_allowance(left, again), json=[
        {"hourly": {
            "time": ["2026-12-09T10:00"], "wind_speed_10m": [3.0], "wind_direction_10m": [90.0],
            "wind_speed_100m": [5.0], "wind_direction_100m": [95.0],
        }}
        for _ in range(count)
    ])


def _allowance(left: str, again: float) -> dict:
    return {
        "x-ratelimit-limit": "600.0", "x-ratelimit-remaining": left,
        "x-ratelimit-reset": str(int(time.time() + again)), "x-ratelimit-window": "60",
    }


def points(count: int) -> list[tuple[float, float]]:
    return [(30.0 + n * 0.1, 110.0) for n in range(count)]


class WindReads(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.waits: list[float] = []

        async def no_sleep(seconds: float) -> None:
            self.waits.append(seconds)

        patcher = mock.patch("asyncio.sleep", no_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def read(self, client: Client, count: int, **when) -> list[tuple]:
        return await open_meteo.fetch_grid(client, points(count), **when)

    async def test_a_request_carries_a_hundred_points_and_takes_an_even_share_of_a_minute(self) -> None:
        client = Client([answer(100), answer(100), answer(50)])
        rows = await self.read(client, 250, past_hours=6, forecast_hours=84)
        self.assertEqual([len(request["latitude"].split(",")) for request in client.requests], [100, 100, 50])
        self.assertEqual(client.requests[0]["past_hours"], 6)
        self.assertEqual((len(rows), rows[0]), (250, (HOUR, 30.0, 110.0, 3.0, 90.0, 5.0, 95.0)))
        # 600 calls a minute: the first two requests wait 10.5 seconds each, the last one is not followed by another.
        self.assertEqual([round(wait, 1) for wait in self.waits], [10.5, 10.5])

    async def test_a_window_that_has_too_little_left_for_the_next_request_is_waited_for(self) -> None:
        client = Client([answer(100, left="30.0", again=40.0), answer(100)])
        await self.read(client, 200)
        self.assertEqual(len(self.waits), 1)
        self.assertTrue(39.5 <= self.waits[0] <= 43, self.waits)  # until the window starts again, and a second

    async def test_a_refused_request_is_tried_again_when_the_allowance_starts_again(self) -> None:
        refused = httpx.Response(429, headers=_allowance("0.0", 100.0) | {"retry-after": "117"}, json={"error": True, "reason": "Hourly API request limit exceeded"})
        client = Client([refused, answer(100)])
        rows = await self.read(client, 100)
        self.assertEqual(len(rows), 100)
        self.assertEqual(len(client.requests), 2)
        self.assertTrue(117 <= self.waits[0] <= 120, self.waits)

    async def test_a_refusal_that_lasts_longer_than_a_day_is_an_error(self) -> None:
        refused = httpx.Response(429, headers=_allowance("0.0", 0.0) | {"retry-after": "100000"}, json={"error": True, "reason": "Daily API request limit exceeded"})
        with self.assertRaisesRegex(RuntimeError, "429: Daily API request limit exceeded"):
            await self.read(Client([refused]), 100)
        self.assertEqual(self.waits, [])

    async def test_an_answer_that_is_not_a_list_of_places_is_an_error(self) -> None:
        broken = httpx.Response(200, headers=_allowance("500.0", 40.0), json={"error": True, "reason": "Cannot initialize InstanceOf from …"})
        with self.assertRaisesRegex(RuntimeError, "Open-Meteo 200: Cannot initialize"):
            await self.read(Client([broken]), 100)

    async def test_an_answer_of_one_location_comes_as_an_object_and_is_taken_as_one(self) -> None:
        """The last chunk of the national grid can hold a single point, and then
        Open-Meteo answers with one object instead of a list of them."""
        heard = []
        await self.read(Client([answer_of_one_object()]), 1, on_rows=heard.append)
        self.assertEqual(len(heard[0]), 1)
        self.assertEqual(heard[0][0][:4], (HOUR, 30.0, 110.0, 3.0))  # the same shape as any other read

    async def test_what_was_read_is_handed_over_as_it_comes(self) -> None:
        client = Client([answer(100), answer(50)])
        heard = []
        progress = []
        await self.read(client, 150, on_rows=heard.append, on_progress=lambda done, total: progress.append((done, total)))
        self.assertEqual([len(rows) for rows in heard], [100, 50])
        self.assertEqual(progress, [(1, 2), (2, 2)])


if __name__ == "__main__":
    unittest.main()
