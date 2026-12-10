"""Turn frames rendered by the browser into a GIF or MP4 with ffmpeg.

The browser draws every frame exactly as the on-screen map looks, sends the
JPEGs here in batches, and this process encodes them. That keeps one renderer
for the live view and the export.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .config import EXPORT_DIR

router = APIRouter(prefix="/export", tags=["export"])  # mounted by the API router under /api

JOB_TTL_SECONDS = 60 * 60
FRAMES_PER_REQUEST = 30

_jobs: dict[str, dict] = {}


class ExportRequest(BaseModel):
    format: str = Field("mp4", pattern="^(mp4|gif)$")
    fps: int = Field(12, ge=1, le=60)
    width: int = Field(1280, ge=320, le=3840)
    height: int = Field(720, ge=180, le=2160)


def _sweep() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    for job_id, job in list(_jobs.items()):
        if job["touched"] < cutoff:
            shutil.rmtree(job["dir"], ignore_errors=True)
            _jobs.pop(job_id, None)


def _job(job_id: str) -> dict:
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "导出任务不存在或已过期")
    job["touched"] = time.time()
    return job


@router.post("/start")
def start(request: ExportRequest):
    _sweep()
    if shutil.which("ffmpeg") is None:
        raise HTTPException(503, "这台机器上没有 ffmpeg，无法导出")
    job_id = uuid.uuid4().hex[:12]
    job_dir = EXPORT_DIR / job_id
    (job_dir / "frames").mkdir(parents=True)
    opts = {
        "format": request.format, "fps": request.fps,
        # H.264 needs even dimensions.
        "width": request.width - request.width % 2,
        "height": request.height - request.height % 2,
    }
    _jobs[job_id] = {"dir": job_dir, "touched": time.time(), "received": 0, "opts": opts, "output": None}
    return {"job": job_id, "frames_per_request": FRAMES_PER_REQUEST, **opts}


@router.post("/{job_id}/frames")
async def frames(job_id: str, start: int = Form(...), files: list[UploadFile] = File(...)):
    job = _job(job_id)
    if start != job["received"]:
        raise HTTPException(409, f"帧不连续：已有 {job['received']} 帧，这批从第 {start} 帧开始")
    for offset, upload in enumerate(files):
        target = job["dir"] / "frames" / f"{start + offset:05d}.jpg"
        target.write_bytes(await upload.read())
    job["received"] = start + len(files)
    return {"received": job["received"]}


@router.post("/{job_id}/finish")
async def finish(job_id: str):
    job = _job(job_id)
    if job["received"] < 2:
        raise HTTPException(400, "至少需要 2 帧才能导出")
    if job["output"] is None:
        output = job["dir"] / f"dusttrack.{job['opts']['format']}"
        await _encode(job["dir"] / "frames", job["opts"], output)
        job["output"] = output
    return {
        "url": f"/api/export/{job_id}/file",
        "frames": job["received"],
        "bytes": job["output"].stat().st_size,
        "format": job["opts"]["format"],
    }


@router.get("/{job_id}/file")
def file(job_id: str):
    job = _job(job_id)
    if job["output"] is None:
        raise HTTPException(409, "视频还没生成")
    suffix = job["output"].suffix
    media = "video/mp4" if suffix == ".mp4" else "image/gif"
    return FileResponse(job["output"], media_type=media, filename=f"dusttrack-{job_id[:6]}{suffix}")


@router.delete("/{job_id}")
def discard(job_id: str):
    job = _jobs.pop(job_id, None)
    if job:
        shutil.rmtree(job["dir"], ignore_errors=True)
    return {"removed": job is not None}


async def _encode(frames_dir: Path, opts: dict, output: Path) -> None:
    pattern = str(frames_dir / "%05d.jpg")
    common = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(opts["fps"]), "-i", pattern]
    if opts["format"] == "mp4":
        args = common + [
            "-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output),
        ]
    else:
        palette = "split[a][b];[a]palettegen=max_colors=192[p];[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle"
        args = common + ["-filter_complex", palette, "-loop", "0", str(output)]
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise HTTPException(500, "ffmpeg 失败：" + stderr.decode(errors="replace")[-400:])
