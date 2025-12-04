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
    HTMLResponse,
    FileResponse,
)

app = FastAPI(title="GIF/Video → Android Motion Photo")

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
    ]
    if abs(speed - 1.0) > 1e-3:
        cmd += ["-filter:v", f"setpts=PTS/{speed:.4f}"]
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

@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>GIF / 视频 → 安卓 Motion Photo</title>
  <style>
    body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; padding: 20px; max-width: 900px; margin: 0 auto; }
    h1 { font-size: 1.5rem; margin-bottom: 1rem; }
    .section { margin-bottom: 1.5rem; }
    video { max-width: 100%; border-radius: 8px; background: #000; }
    input[type="file"] { margin-top: 0.5rem; }
    button { padding: 0.5rem 1rem; border-radius: 6px; border: none; cursor: pointer; font-size: 0.95rem; }
    button.primary { background: #2563eb; color: white; }
    button.primary:disabled { background: #9ca3af; cursor: default; }
    .slider-row { display: flex; align-items: center; gap: 0.5rem; margin-top: 0.5rem; }
    input[type="range"] { flex: 1; }
    .status { margin-top: 0.5rem; font-size: 0.9rem; color: #4b5563; min-height: 1.2rem; }
    label.inline { margin-right: 1rem; }
    input[type="number"] { width: 80px; }
  </style>
</head>
<body>
  <h1>GIF / 视频 → 安卓 Motion Photo</h1>

  <div class="section">
    <label>选择 GIF 或视频文件：</label><br />
    <input id="fileInput" type="file" accept="image/gif,video/*" />
    <div class="status" id="fileStatus"></div>
  </div>

  <div class="section">
    <div>预览：</div>
    <video id="previewVideo" controls></video>
    <div class="status" id="videoStatus"></div>
  </div>

  <div class="section">
    <div>选择视频片段（推荐长度约 5 秒）：</div>
    <div class="slider-row">
      <span>起点：</span>
      <input id="startSlider" type="range" min="0" max="0" step="0.01" value="0" />
      <span id="startLabel">0.00 s</span>
    </div>
    <div class="slider-row">
      <span>终点：</span>
      <input id="endSlider" type="range" min="0" max="0" step="0.01" value="0" />
      <span id="endLabel">0.00 s</span>
    </div>
    <div class="status" id="rangeStatus"></div>
  </div>

  <div class="section">
    <div>封面时间（在上面的选区内）：</div>
    <div class="slider-row">
      <span>封面：</span>
      <input id="timeSlider" type="range" min="0" max="0" step="0.01" value="0" />
      <span id="timeLabel">0.00 s</span>
    </div>
    <div class="status" id="coverStatus"></div>
  </div>

  <div class="section">
    <div>时间轴压缩 / 拉伸：</div>
    <div>
      <label class="inline">
        目标长度（秒）：
        <input id="targetLength" type="number" step="0.1" min="0.5" value="5" />
      </label>
      <label class="inline">
        <input id="autoSpeed" type="checkbox" checked />
        自动按目标长度计算倍速
      </label>
    </div>
    <div class="slider-row">
      <span>倍速：</span>
      <input id="speedInput" type="number" step="0.1" min="0.25" max="8" value="1" />
      <span id="speedLabel">1.0x</span>
    </div>
    <div class="status" id="speedStatus"></div>
  </div>

  <div class="section">
    <button id="convertBtn" class="primary" disabled>使用当前设置生成 Motion Photo</button>
    <div class="status" id="convertStatus"></div>
  </div>

  <script>
    const fileInput = document.getElementById("fileInput");
    const fileStatus = document.getElementById("fileStatus");
    const video = document.getElementById("previewVideo");
    const videoStatus = document.getElementById("videoStatus");

    const startSlider = document.getElementById("startSlider");
    const endSlider = document.getElementById("endSlider");
    const startLabel = document.getElementById("startLabel");
    const endLabel = document.getElementById("endLabel");
    const rangeStatus = document.getElementById("rangeStatus");

    const timeSlider = document.getElementById("timeSlider");
    const timeLabel = document.getElementById("timeLabel");
    const coverStatus = document.getElementById("coverStatus");

    const targetLengthInput = document.getElementById("targetLength");
    const autoSpeed = document.getElementById("autoSpeed");
    const speedInput = document.getElementById("speedInput");
    const speedLabel = document.getElementById("speedLabel");
    const speedStatus = document.getElementById("speedStatus");

    const convertBtn = document.getElementById("convertBtn");
    const convertStatus = document.getElementById("convertStatus");

    let sessionId = null;
    let currentFileName = null;
    let previewReady = false;
    let videoDuration = 0;

    function resetUI() {
      sessionId = null;
      previewReady = false;
      video.removeAttribute("src");
      video.load();
      videoStatus.textContent = "";
      convertStatus.textContent = "";
      fileStatus.textContent = "";
      startSlider.min = endSlider.min = 0;
      startSlider.max = endSlider.max = 0;
      startSlider.value = endSlider.value = 0;
      startLabel.textContent = "0.00 s";
      endLabel.textContent = "0.00 s";
      rangeStatus.textContent = "";
      timeSlider.min = 0;
      timeSlider.max = 0;
      timeSlider.value = 0;
      timeLabel.textContent = "0.00 s";
      coverStatus.textContent = "";
      speedInput.value = 1;
      speedLabel.textContent = "1.0x";
      speedStatus.textContent = "";
      convertBtn.disabled = true;
    }

    function updateSpeedUI(len) {
      if (len <= 0) {
        speedStatus.textContent = "片段长度为 0，请调整范围。";
        return;
      }
      let speed = parseFloat(speedInput.value || "1");
      if (!isFinite(speed) || speed <= 0) speed = 1;

      if (autoSpeed.checked) {
        const target = parseFloat(targetLengthInput.value || "5");
        if (isFinite(target) && target > 0) {
          speed = len / target;
          if (speed < 0.25) speed = 0.25;
          if (speed > 8) speed = 8;
          speedInput.value = speed.toFixed(2);
        }
      }

      speedLabel.textContent = speed.toFixed(2) + "x";
      const finalLen = len / speed;
      speedStatus.textContent =
        `原始片段长度约 ${len.toFixed(2)} s，经 ${speed.toFixed(2)}x 倍速后约为 ${finalLen.toFixed(2)} s。`;
    }

    function updateRangeUI() {
      let start = parseFloat(startSlider.value || "0");
      let end = parseFloat(endSlider.value || "0");

      if (!isFinite(start)) start = 0;
      if (!isFinite(end)) end = 0;

      if (start < 0) start = 0;
      if (end < 0) end = 0;
      if (start > videoDuration) start = videoDuration;
      if (end > videoDuration) end = videoDuration;

      // 保证 start <= end
      if (start > end) {
        // 默认把 start 推回 end
        start = end;
        startSlider.value = start.toFixed(2);
      }

      startLabel.textContent = start.toFixed(2) + " s";
      endLabel.textContent = end.toFixed(2) + " s";

      const len = Math.max(0, end - start);
      rangeStatus.textContent =
        `当前选中范围：${start.toFixed(2)} s ~ ${end.toFixed(2)} s（长度 ${len.toFixed(2)} s）`;

      // 封面 slider 限制在这个范围内
      timeSlider.min = start.toFixed(2);
      timeSlider.max = end.toFixed(2);

      let cover = parseFloat(timeSlider.value || "0");
      if (!isFinite(cover) || cover < start || cover > end) {
        cover = start + len / 2;
        timeSlider.value = cover.toFixed(2);
      }
      timeLabel.textContent = cover.toFixed(2) + " s";
      coverStatus.textContent = `封面将在 ${cover.toFixed(2)} s 处抓取。`;

      updateSpeedUI(len);
    }

    fileInput.addEventListener("change", async () => {
      const file = fileInput.files[0];
      resetUI();

      if (!file) {
        fileStatus.textContent = "未选择文件";
        return;
      }

      currentFileName = file.name;
      fileStatus.textContent =
        `已选择: ${file.name} (${(file.size / 1024 / 1024).toFixed(2)} MB)，正在上传/转码…`;

      const formData = new FormData();
      formData.append("file", file);

      try {
        const resp = await fetch("/prepare", {
          method: "POST",
          body: formData,
        });

        if (!resp.ok) {
          const detail = await resp.json().catch(() => ({}));
          fileStatus.textContent =
            "上传/转码失败：" + (detail.detail || resp.statusText);
          return;
        }

        const data = await resp.json();
        sessionId = data.session_id;
        const previewUrl = data.preview_url;
        const duration = data.duration;
        videoDuration = duration;

        fileStatus.textContent = `已选择: ${file.name}，后端已转成 mp4。`;
        video.src = previewUrl;
        video.load();

        video.addEventListener(
          "loadedmetadata",
          () => {
            const d = video.duration && isFinite(video.duration)
              ? video.duration
              : duration;

            videoDuration = d;
            videoStatus.textContent = `视频总时长约 ${d.toFixed(2)} s。`;

            startSlider.min = endSlider.min = 0;
            startSlider.max = endSlider.max = d.toFixed(2);

            const recommended = 5;
            let start = 0;
            let end = Math.min(recommended, d);
            if (d > recommended) {
              start = (d - recommended) / 2;
              end = start + recommended;
            }
            startSlider.value = start.toFixed(2);
            endSlider.value = end.toFixed(2);

            timeSlider.value = ((start + end) / 2).toFixed(2);
            timeSlider.min = start.toFixed(2);
            timeSlider.max = end.toFixed(2);
            timeLabel.textContent = timeSlider.value + " s";

            previewReady = true;
            convertBtn.disabled = false;

            updateRangeUI();
          },
          { once: true }
        );
      } catch (err) {
        console.error(err);
        fileStatus.textContent = "发生错误：" + err;
      }
    });

    startSlider.addEventListener("input", () => {
      if (!previewReady) return;
      updateRangeUI();
      const t = parseFloat(startSlider.value || "0");
      if (isFinite(t)) video.currentTime = t;
    });

    endSlider.addEventListener("input", () => {
      if (!previewReady) return;
      updateRangeUI();
      const t = parseFloat(endSlider.value || "0");
      if (isFinite(t)) video.currentTime = t;
    });

    timeSlider.addEventListener("input", () => {
      if (!previewReady) return;
      const t = parseFloat(timeSlider.value || "0");
      if (!isFinite(t)) return;
      timeLabel.textContent = t.toFixed(2) + " s";
      coverStatus.textContent = `封面将在 ${t.toFixed(2)} s 处抓取。`;
      video.currentTime = t;
    });

    targetLengthInput.addEventListener("input", () => {
      if (!previewReady) return;
      updateRangeUI();
    });

    autoSpeed.addEventListener("change", () => {
      if (!previewReady) return;
      updateRangeUI();
    });

    speedInput.addEventListener("input", () => {
      if (!previewReady) return;
      // 手动改倍速时，关闭自动模式
      autoSpeed.checked = false;
      const start = parseFloat(startSlider.value || "0");
      const end = parseFloat(endSlider.value || "0");
      const len = Math.max(0, end - start);
      updateSpeedUI(len);
    });

    convertBtn.addEventListener("click", async () => {
      if (!sessionId) {
        convertStatus.textContent = "请先上传文件。";
        return;
      }
      if (!previewReady) {
        convertStatus.textContent = "视频尚未准备好。";
        return;
      }

      convertBtn.disabled = true;
      convertStatus.textContent = "正在生成 Motion Photo…";

      try {
        const coverTime = parseFloat(timeSlider.value || "0") || 0;
        const rangeStart = parseFloat(startSlider.value || "0") || 0;
        const rangeEnd = parseFloat(endSlider.value || "0") || 0;
        let speed = parseFloat(speedInput.value || "1");
        if (!isFinite(speed) || speed <= 0) speed = 1;

        const formData = new FormData();
        formData.append("session_id", sessionId);
        formData.append("cover_time", coverTime.toString());
        formData.append("range_start", rangeStart.toString());
        formData.append("range_end", rangeEnd.toString());
        formData.append("speed", speed.toString());

        const resp = await fetch("/convert", {
          method: "POST",
          body: formData,
        });

        if (!resp.ok) {
          const detail = await resp.json().catch(() => ({}));
          convertStatus.textContent =
            "转换失败：" + (detail.detail || resp.statusText);
          convertBtn.disabled = false;
          return;
        }

        const blob = await resp.blob();
        const downloadUrl = URL.createObjectURL(blob);
        const a = document.createElement("a");
        const baseName = (currentFileName || "motion_photo").replace(/\\.[^/.]+$/, "");
        a.href = downloadUrl;
        a.download = baseName + "_motion.jpg";
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(downloadUrl);

        convertStatus.textContent = "转换成功，文件已下载。";
      } catch (err) {
        console.error(err);
        convertStatus.textContent = "发生错误：" + err;
      } finally {
        convertBtn.disabled = false;
      }
    });
  </script>
</body>
</html>
    """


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
