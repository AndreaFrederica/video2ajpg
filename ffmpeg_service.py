from __future__ import annotations

import io
import os
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from fastapi import (
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel

from motion_photo import get_video_duration_ms, make_motion_photo_from_mp4, run_cmd


@dataclass
class SessionInfo:
    video_path: Path
    created_at: float
    duration_ms: int


app = FastAPI(title="FFmpeg Backend Service")

# CORS：允许独立前端调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------- 配置 / 常量 --------
BASE_DIR = Path("motion_sessions")
BASE_DIR.mkdir(parents=True, exist_ok=True)

SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "86400"))  # 默认 24 小时
AUTH_TOKEN = os.getenv("FFMPEG_SERVICE_TOKEN")

ALLOWED_CONTENT_TYPES: set[str] = {
    "image/gif",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
}

SESSIONS: dict[str, SessionInfo] = {}


# -------- 辅助函数 --------
def verify_token(authorization: Optional[str]) -> None:
    """简单的 Bearer Token 校验，可选启用。"""
    if not AUTH_TOKEN:
        return

    if not authorization:
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        scheme, token = authorization.split(" ", 1)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Invalid Authorization header") from exc

    if scheme.lower() != "bearer" or token != AUTH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")


def purge_expired_sessions() -> None:
    """移除过期的 session 并清理文件。"""
    now = time.time()
    expired_ids: list[str] = []

    for sid, info in SESSIONS.items():
        if now - info.created_at > SESSION_TTL_SECONDS:
            expired_ids.append(sid)

    for sid in expired_ids:
        session_dir = SESSIONS[sid].video_path.parent
        shutil.rmtree(session_dir, ignore_errors=True)
        SESSIONS.pop(sid, None)


def get_session(session_id: str) -> SessionInfo:
    purge_expired_sessions()
    info = SESSIONS.get(session_id)
    if not info:
        raise HTTPException(status_code=404, detail="Session not found or expired")
    if not info.video_path.exists():
        SESSIONS.pop(session_id, None)
        raise HTTPException(status_code=404, detail="Session not found or expired")
    return info


def build_preview_url(request: Request, session_id: str) -> str:
    return str(request.url_for("preview_video", session_id=session_id))

# 允许跨源加载媒体资源，防止 COEP 阻断；同时兜底加上 ACAO，避免个别情况下中间件未写入
COMMON_PREVIEW_HEADERS = {
    "Cross-Origin-Resource-Policy": "cross-origin",
    "Access-Control-Allow-Origin": "*",
}


def clamp_frame_time(ts: float, duration_s: float) -> float:
    """避免取到视频尾点导致 ffmpeg 读不到帧。"""
    if duration_s <= 0:
        return 0.0
    if ts < 0:
        return 0.0
    tail = max(duration_s - 1e-3, 0.0)
    return min(ts, tail)


# -------- 请求模型 --------
class ThumbnailRequest(BaseModel):
    session_id: str
    timestamp: float


class CleanupRequest(BaseModel):
    session_id: str


# -------- API 端点 --------
@app.head("/health")
async def health_check(authorization: Optional[str] = Header(None)) -> Response:
    verify_token(authorization)
    return Response(status_code=200)


@app.post("/prepare")
async def prepare(
    request: Request,
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
):
    verify_token(authorization)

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

    SESSIONS[session_id] = SessionInfo(
        video_path=video_path,
        created_at=time.time(),
        duration_ms=duration_ms,
    )

    return {
        "session_id": session_id,
        "preview_url": build_preview_url(request, session_id),
        "duration": duration_s,
    }


@app.get("/preview/{session_id}.mp4", name="preview_video")
async def preview_video(session_id: str, authorization: Optional[str] = Header(None)):
    verify_token(authorization)
    info = get_session(session_id)
    return FileResponse(
        info.video_path,
        media_type="video/mp4",
        headers=COMMON_PREVIEW_HEADERS,
    )


@app.head("/preview/{session_id}.mp4")
async def preview_head(session_id: str, authorization: Optional[str] = Header(None)):
    verify_token(authorization)
    info = get_session(session_id)
    # 返回与 GET 相同的头，便于前端 HEAD 探测
    return Response(
        status_code=200,
        headers={
            "Content-Type": "video/mp4",
            "Content-Length": str(info.video_path.stat().st_size),
            **COMMON_PREVIEW_HEADERS,
        },
    )


@app.post("/convert")
async def convert(
    session_id: str = Form(...),
    range_start: float = Form(...),
    range_end: float = Form(...),
    cover_time: float = Form(...),
    speed: float = Form(...),
    authorization: Optional[str] = Header(None),
):
    verify_token(authorization)
    info = get_session(session_id)
    duration_s = info.duration_ms / 1000.0 if info.duration_ms > 0 else 0.0

    if not (0 <= range_start < range_end <= max(duration_s, 0.1)):
        raise HTTPException(status_code=400, detail="Invalid time range")
    if cover_time < range_start or cover_time > range_end:
        raise HTTPException(status_code=400, detail="Cover time out of range")
    if speed <= 0:
        raise HTTPException(status_code=400, detail="Speed must be greater than 0")

    try:
        motion_bytes = make_motion_photo_from_mp4(
            info.video_path,
            cover_time=cover_time,
            range_start=range_start,
            range_end=range_end,
            speed=speed,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Unexpected error: {exc}") from exc

    output_name = f"{session_id}_motion.jpg"
    return StreamingResponse(
        io.BytesIO(motion_bytes),
        media_type="image/jpeg",
        headers={
            "Content-Disposition": f'attachment; filename="{output_name}"',
            **COMMON_PREVIEW_HEADERS,
        },
    )


@app.post("/thumbnail")
async def thumbnail(
    payload: ThumbnailRequest,
    authorization: Optional[str] = Header(None),
):
    verify_token(authorization)
    info = get_session(payload.session_id)
    duration_s = info.duration_ms / 1000.0 if info.duration_ms > 0 else 0.0

    if payload.timestamp < 0:
        raise HTTPException(status_code=422, detail="Timestamp out of range")

    ts = clamp_frame_time(payload.timestamp, duration_s)

    thumb_path = info.video_path.parent / "thumbnail_tmp.jpg"
    try:
        run_cmd(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(info.video_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(thumb_path),
            ]
        )
        data = thumb_path.read_bytes()
    finally:
        thumb_path.unlink(missing_ok=True)

    return Response(
        content=data,
        media_type="image/jpeg",
        headers=COMMON_PREVIEW_HEADERS,
    )


@app.post("/cleanup")
async def cleanup(
    payload: CleanupRequest,
    authorization: Optional[str] = Header(None),
):
    verify_token(authorization)
    info = SESSIONS.pop(payload.session_id, None)
    if not info:
        raise HTTPException(status_code=404, detail="Session not found")

    session_dir = info.video_path.parent
    shutil.rmtree(session_dir, ignore_errors=True)
    return {"message": "清理成功"}
