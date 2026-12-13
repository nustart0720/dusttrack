"""Local service: web UI, JSON API and the hourly collector in one process.

Run it with ``./run.sh`` and open http://127.0.0.1:8765.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import api, db
from .collector import Collector
from .config import WEB_DIR

log = logging.getLogger("dusttrack")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    app.state.http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
    app.state.collector = Collector(app.state.http)
    if os.environ.get("DUSTTRACK_VIEW_ONLY") == "1":  # 只浏览既有档案，不采集
        logging.getLogger("dusttrack").info("view-only: the collector is not started")
    else:
        app.state.collector.start()
    try:
        yield
    finally:
        await app.state.collector.stop()
        await app.state.http.aclose()


app = FastAPI(title="DustTrack", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(GZipMiddleware, minimum_size=2000)


@app.middleware("http")
async def always_recheck_static(request: Request, call_next):
    # The page's own files change often while it is being developed; make the
    # browser confirm with the server instead of keeping an old copy.
    response = await call_next(request)
    if request.url.path.startswith(("/static/", "/geo/")) or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache"
    return response


app.include_router(api.router)
(WEB_DIR / "static").mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
app.mount("/geo", StaticFiles(directory=WEB_DIR / "geo"), name="geo")


@app.get("/")
def index():
    return FileResponse(WEB_DIR / "index.html")
