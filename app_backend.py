from __future__ import annotations

import io
import shutil
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles

from motion_photo import make_motion_photo_from_mp4, get_video_duration_ms, run_cmd

app = FastAPI(title="GIF/Video → Android Motion Photo")

# CORS 配置，便于独立前端调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 静态文件（前端页面）
app.mount("/static", StaticFiles(directory="static"), name="static")

BASE_DIR = Path("motion_sessions")
BASE_DIR.mkdir(parents=True, exist_ok=True)

SESSIONS: dict[str, Path] = {}

# ---------- 后端 API ----------

ALLOWED_CONTENT_TYPES: set[str] = {
    "image/gif",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
}


@app.get("/")
async def root():
    return FileResponse("static/index.html")


@app.post("/prepare")
async def prepare(file: UploadFile = File(...)):
    if file.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported content type: {file.content_type!r}",
        )

    session_id = uuid.uuid4().hex
    session_dir = BASE_DIR / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    raw_path = session_dir / "input.bin"
    with raw_path.open("wb") as f:
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            f.write(chunk)

    video_path = session_dir / "source.mp4"

    try:
        if file.content_type == "video/mp4":
            shutil.copy(raw_path, video_path)
        else:
            run_cmd(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(raw_path),
                    "-movflags",
                    "+faststart",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    "libx264",
                    "-profile:v",
                    "baseline",
                    "-level",
                    "3.1",
                    "-r",
                    "30",
                    "-vf",
                    "scale=ceil(iw/2)*2:ceil(ih/2)*2",
                    str(video_path),
                ]
            )

        duration_ms = get_video_duration_ms(video_path)
        duration_s = duration_ms / 1000.0
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(session_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Prepare failed: {exc}") from exc

    SESSIONS[session_id] = video_path

    return {
        "session_id": session_id,
        "preview_url": f"/preview/{session_id}.mp4",
        "duration": duration_s,
    }


@app.get("/preview/{session_id}.mp4")
def preview_video(session_id: str):
    video_path = SESSIONS.get(session_id)
    if not video_path or not video_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    return FileResponse(video_path, media_type="video/mp4")


@app.post("/convert")
async def convert_endpoint(
    session_id: str = Form(...),
    cover_time: float = Form(-1.0),
    range_start: float = Form(-1.0),
    range_end: float = Form(-1.0),
    speed: float = Form(1.0),
    target: Literal["motion_photo"] = "motion_photo",
):
    video_path = SESSIONS.get(session_id)
    if not video_path or not video_path.exists():
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        ct = float(cover_time) if cover_time is not None else -1.0
        rs = float(range_start) if range_start is not None else -1.0
        re = float(range_end) if range_end is not None else -1.0
        sp = float(speed) if speed is not None else 1.0

        ct = ct if ct >= 0.0 else -1.0
        rs = rs if rs >= 0.0 else -1.0
        re = re if re >= 0.0 else -1.0
        sp = sp if sp > 0.0 else 1.0

        motion_bytes = make_motion_photo_from_mp4(
            video_path,
            cover_time=ct,
            range_start=rs,
            range_end=re,
            speed=sp,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Unexpected error: {exc}") from exc

    output_name = f"{session_id}_motion.jpg"

    return StreamingResponse(
        io.BytesIO(motion_bytes),
        media_type="image/jpeg",
        headers={"Content-Disposition": f'attachment; filename="{output_name}"'},
    )
