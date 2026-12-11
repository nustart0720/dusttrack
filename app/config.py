"""Settings shared by the collector, the API and the export job.

Everything that describes *where* and *how often* lives here, so the same
service can later point at a bigger region or run on a shared server.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DUSTTRACK_DATA_DIR", ROOT / "data")).expanduser()
WEB_DIR = Path(os.environ.get("DUSTTRACK_WEB_DIR", ROOT / "web")).expanduser()
DB_PATH = DATA_DIR / "dusttrack.db"
EXPORT_DIR = DATA_DIR / "exports"


@dataclass(frozen=True)
class Tile:
    name: str
    center_lat: float
    center_lon: float
    span_lat: float
    span_lon: float


# The station source answers one request per rectangle and keeps the answer
# short: big rectangles come back with provinces, cities and districts, small
# ones with single stations. `tools/plan_tiles.py` walks the country once and
# writes the rectangles that together return every district and city.
TILES_FILE = ROOT / "app" / "tiles.json"

# Where single stations are wanted as well: west, south, east, north, and the
# step of the wind grid this region gets (without one: WIND_DETAIL_STEP). Every
# region costs its 16 rectangles on each look and its wind points on each read
# of the wind (the two grids together must stay under the 10,000 calls a day
# the wind source allows for free), so keep it to what is looked at. The order
# is also the order of the wind grid: keep the oldest first, so that a read
# that was cut short goes on from where it stopped.
DETAIL_REGIONS = (
    (113.25, 35.9, 120.25, 43.1, 0.25),  # Beijing, Tianjin, Hebei, Shanxi's north, west of Liaoning
    (118.0, 27.0, 122.8, 31.4, 0.25),    # Zhejiang
    (120.2, 30.5, 122.2, 32.0, 0.25),    # Shanghai
    (116.0, 30.6, 121.9, 35.2, 0.35),    # Jiangsu
    (114.5, 29.2, 119.9, 34.5, 0.35),    # Anhui
    (113.8, 24.6, 118.2, 30.3, 0.35),    # Jiangxi
    (115.5, 23.4, 120.6, 28.3, 0.35),    # Fujian
)
DETAIL_TILE_LAT, DETAIL_TILE_LON = 1.8, 1.75
DETAIL_ROWS, DETAIL_COLS = 4, 4


def wind_step_of(region: tuple) -> float:
    """The step of the wind grid that a detail region is drawn on."""
    return region[4] if len(region) > 4 else WIND_DETAIL_STEP


def detail_tiles() -> list[Tile]:
    tiles = []
    for number, region in enumerate(DETAIL_REGIONS):
        west, south = region[0], region[1]
        for row in range(DETAIL_ROWS):
            for column in range(DETAIL_COLS):
                tiles.append(Tile(
                    f"d{number}{row}{column}",
                    south + DETAIL_TILE_LAT * (row + 0.5),
                    west + DETAIL_TILE_LON * (column + 0.5),
                    DETAIL_TILE_LAT, DETAIL_TILE_LON,
                ))
    return tiles


def load_tiles() -> tuple[Tile, ...]:
    """National rectangles from the plan, then the rectangles of the detail regions."""
    if not TILES_FILE.exists():
        raise SystemExit(f"{TILES_FILE} is missing: run `uv run python tools/plan_tiles.py` once to work out the rectangles.")
    plan = json.loads(TILES_FILE.read_text())
    tiles = [Tile(item["name"], item["center_lat"], item["center_lon"], item["span_lat"], item["span_lon"]) for item in plan["tiles"]]
    return tuple(tiles + detail_tiles())


TILES = load_tiles()

# A place whose answer carries the publisher's update time. It only decides
# when to look; which hour a reading belongs to follows from the clock, see
# the collector.

# Wind: a coarse grid over the whole country and a fine one over the detail
# regions, merged when drawn.
WIND_REGION = (72.5, 15.5, 136.0, 54.5)
WIND_GRID_STEP = 1.0
WIND_DETAIL_STEP = 0.25
WIND_FORECAST_HOURS = 84
WIND_REVISE_HOURS = 6  # newest hours read again every time: later model runs revise them
WIND_KEEP_DAYS = 30

STANDARDS = ("aqi_us", "aqi_cn")
# The series the page shows, one kind of value per place. Their history is read
# in this order, so the layer the page opens with is complete first.
SERIES = ("pm25", "aqi_us", "aqi_cn", "pm10")


def kind_of(key: str) -> tuple[str, str]:
    """How the station source names a series: (kind, standard)."""
    return ("aqi", key) if key.startswith("aqi") else (key, "")


BACKFILL_KINDS = tuple(kind_of(key) for key in SERIES)
# The hourly history of a place does not trail by a fixed amount: its newest
# hour sits still for hours and then jumps. The collector asks one place now
# and then to learn how far it has got; this is only what to assume before that.
HISTORY_LAG_HOURS = 14
HISTORY_PROBE_EVERY_MINUTES = 30
HISTORY_GAIN_HOURS = 6  # a series is read once the history has this many hours more than it ever gave that series
HISTORY_MIN_GAP_HOURS = 1  # and never sooner than this after its last read; a read that gained nothing doubles the wait
HISTORY_PATIENCE = 4  # after this many reads that gained nothing a series is asked again even though the history has not moved on
EMPTY_RETRY_HOURS = 24  # before asking again for a series that had nothing so far
REQUEST_INTERVAL = 0.4  # seconds of rest between requests to the station source
SNAPSHOT_LOG_DAYS = 10  # how long what the real-time feed said is kept, to check it against the history
