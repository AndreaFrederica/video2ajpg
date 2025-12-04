from __future__ import annotations

import io
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import (
    StreamingResponse,
    FileResponse,
)
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="GIF/Video → Android Motion Photo")

# 挂载静态文件
app.mount("/static", StaticFiles(directory="static"), name="static")

BASE_DIR = Path("motion_sessions")
BASE_DIR.mkdir(parents=True, exist_ok=True)

SESSIONS: dict[str, Path] = {}


# ---------- 工具函数：ffmpeg / ffprobe ----------

def run_cmd(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{proc.stderr}")


def get_video_duration_ms(path: Path) -> int:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}:\n{proc.stderr}")
    text = proc.stdout.strip()
    try:
        seconds = float(text)
    except ValueError as exc:
        raise RuntimeError(f"Invalid duration from ffprobe: {text!r}") from exc
    return int(seconds * 1000)


# ---------- Motion Photo 所需的 XMP ----------

XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"


def build_motion_xmp_xml(offset: int, duration_ms: int) -> bytes:
    xml = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description
    xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"
    GCamera:MicroVideo="1"
    GCamera:MicroVideoVersion="1"
    GCamera:MicroVideoOffset="{offset}"
    GCamera:MicroVideoPresentationTimestampUs="0"
    GCamera:MicroVideoDuration="{duration_ms}"/>
 </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>"""
    return xml.encode("utf-8")


def build_xmp_app1_segment(xmp_xml: bytes) -> bytes:
    payload = XMP_HEADER + xmp_xml
    length = len(payload) + 2
    if length > 0xFFFF:
        raise ValueError("XMP segment too long")
    return b"\xFF\xE1" + length.to_bytes(2, "big") + payload


def add_motion_photo_xmp(jpeg_bytes: bytes, duration_ms: int) -> tuple[bytes, int]:
    if not jpeg_bytes.startswith(b"\xFF\xD8"):
        raise ValueError("Input is not a JPEG")

    base_len = len(jpeg_bytes)
    offset = base_len
    last_segment: bytes | None = None

    # offset 写在 XMP 里，会影响自身长度，这里迭代几次直到收敛
    for _ in range(5):
        xmp_xml = build_motion_xmp_xml(offset=offset, duration_ms=duration_ms)
        segment = build_xmp_app1_segment(xmp_xml)
        new_offset = base_len + len(segment)
        if new_offset == offset:
            last_segment = segment
            break
        offset = new_offset
        last_segment = segment

    if last_segment is None:
        xmp_xml = build_motion_xmp_xml(offset=offset, duration_ms=duration_ms)
        last_segment = build_xmp_app1_segment(xmp_xml)
        offset = base_len + len(last_segment)

    new_jpeg = jpeg_bytes[:2] + last_segment + jpeg_bytes[2:]
    return new_jpeg, len(new_jpeg)


# ---------- 从 mp4 + 片段信息生成 Motion Photo ----------

def make_motion_photo_from_mp4(
    video_path: Path,
    cover_time: float | None,
    range_start: float | None,
    range_end: float | None,
    speed: float | None,
) -> bytes:
    """
    video_path: 已经是统一转好的 mp4
    range_start / range_end: 原视频时间轴上的选中范围（秒）
    speed: 时间轴压缩/拉伸倍速，>1 加速，<1 减速
    cover_time: 原视频时间轴上的封面时间点（秒），会 clamp 到选区内
    """
    # 原视频时长
    src_duration_ms = get_video_duration_ms(video_path)
    src_duration_s = src_duration_ms / 1000.0 if src_duration_ms > 0 else 0.0

    # 处理范围
    if range_start is None or range_start < 0:
        range_start = 0.0
    if src_duration_s <= 0:
        src_duration_s = max(src_duration_s, 0.1)

    if range_end is None or range_end <= range_start or range_end > src_duration_s:
        range_end = src_duration_s

    if range_end <= range_start:
        range_end = min(src_duration_s, range_start + 0.1)

    clip_len = max(0.1, range_end - range_start)

    # 处理倍速
    if speed is None or speed <= 0:
        speed = 1.0

    # 截取 + 倍速的视频
    clip_path = video_path.with_suffix(".clip.mp4")
    cover_path = video_path.with_suffix(".cover.jpg")

    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{range_start:.3f}",
        "-to",
        f"{range_end:.3f}",
        "-i",
        str(video_path),
        "-an",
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
    ]
    if abs(speed - 1.0) > 1e-3:
        cmd += ["-filter:v", f"setpts=PTS/{speed:.4f},scale=ceil(iw/2)*2:ceil(ih/2)*2"]
    cmd.append(str(clip_path))
    run_cmd(cmd)

    # clip 的实际时长，用于 XMP
    duration_ms = get_video_duration_ms(clip_path)

    # 处理封面时间：默认用选区中点
    if cover_time is None or cover_time < 0:
        cover_time = (range_start + range_end) / 2.0
    cover_time = max(range_start, min(cover_time, range_end - 0.05))

    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{cover_time:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(cover_path),
        ]
    )

    cover_bytes = cover_path.read_bytes()
    video_bytes = clip_path.read_bytes()

    jpeg_with_xmp, _offset = add_motion_photo_xmp(
        jpeg_bytes=cover_bytes,
        duration_ms=duration_ms,
    )

    return jpeg_with_xmp + video_bytes


# ---------- 前端页面 ----------

@app.get("/")
async def root():
    """重定向到静态页面"""
    return FileResponse("static/index.html")


# ---------- 后端 API ----------

ALLOWED_CONTENT_TYPES: set[str] = {
    "image/gif",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
}


@app.post("/prepare")
async def prepare(file: UploadFile = File(...)):
    """
    1. 接收上传文件（gif 或视频）
    2. 为它创建 session 目录
    3. gif / 非 mp4 视频 → ffmpeg 转 mp4
       mp4 → 直接保存
    4. 返回 session_id + 预览 mp4 url + 时长（秒）
    """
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