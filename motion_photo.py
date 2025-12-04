"""Motion Photo 生成模块

处理动态照片的 XMP 元数据生成和 MP4 + JPEG 合成。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# ---------- 工具函数：ffmpeg / ffprobe ----------


def run_cmd(cmd: list[str]) -> None:
    """执行 ffmpeg 命令"""
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{proc.stderr}")


def get_video_duration_ms(path: Path) -> int:
    """获取视频时长（毫秒）"""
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


def get_audio_sample_rate(path: Path) -> int | None:
    """获取音频采样率，若无音频则返回 None。"""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    text = proc.stdout.strip()
    try:
        sr = int(float(text))
    except ValueError:
        return None
    return sr if sr > 0 else None


def has_audio_stream(path: Path) -> bool:
    """判断文件是否包含音频流。"""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return False
    return bool(proc.stdout.strip())


# ---------- Motion Photo 所需的 XMP ----------

XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"


def build_motion_xmp_xml(*, video_length: int, duration_ms: int, micro_video_offset: int | None = None, thumbnail_length: int | None = None) -> bytes:
    """
    构造兼容 Android 的 GainMap 格式 XMP（基于参考文件格式）

    video_length: MP4 部分长度（字节数）
    duration_ms: 视频时长（毫秒，此参数保留但在 GainMap 格式中不使用）
    micro_video_offset: MicroVideoOffset 值（从文件末尾往前计算）
                       如果为 None，则使用 video_length（向后兼容）
    thumbnail_length: 缩略图JPEG的长度，用于 Item:Length
                     如果为 None，则使用 video_length（向后兼容）
    """
    # 如果没有提供 micro_video_offset，使用 video_length（旧行为）
    if micro_video_offset is None:
        micro_video_offset = video_length
    
    # Item:Length 应该指向 GainMap (缩略图JPEG) 的大小
    if thumbnail_length is None:
        thumbnail_length = video_length

    # 使用 GainMap 格式（与 Android 兼容的格式）
    # 格式参考自可用例子.jpg 和 不开hdr.jpg
    xml = (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="Adobe XMP Core 5.1.0-jc003">\n'
        '  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '    <rdf:Description rdf:about=""\n'
        '        xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"\n'
        '        xmlns:Container="http://ns.google.com/photos/1.0/container/"\n'
        '        xmlns:Item="http://ns.google.com/photos/1.0/container/item/"\n'
        '        xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"\n'
        '      hdrgm:Version="1.0"\n'
        '      GCamera:MicroVideoVersion="1"\n'
        '      GCamera:MicroVideo="1"\n'
        f'      GCamera:MicroVideoOffset="{micro_video_offset}"\n'
        '      GCamera:MicroVideoPresentationTimestampUs="0">\n'
        '      <Container:Directory>\n'
        '        <rdf:Seq>\n'
        '          <rdf:li rdf:parseType="Resource">\n'
        '            <Container:Item\n'
        '              Item:Semantic="Primary"\n'
        '              Item:Mime="image/jpeg"/>\n'
        '          </rdf:li>\n'
        '          <rdf:li rdf:parseType="Resource">\n'
        '            <Container:Item\n'
        '              Item:Semantic="GainMap"\n'
        '              Item:Mime="image/jpeg"\n'
        f'              Item:Length="{thumbnail_length}"/>\n'
        '          </rdf:li>\n'
        '        </rdf:Seq>\n'
        '      </Container:Directory>\n'
        '    </rdf:Description>\n'
        '  </rdf:RDF>\n'
        '</x:xmpmeta>'
    )
    return xml.encode("utf-8")


def build_xmp_app1_segment(xmp_xml: bytes) -> bytes:
    """构造 XMP APP1 JPEG 段"""
    payload = XMP_HEADER + xmp_xml
    length = len(payload) + 2
    if length > 0xFFFF:
        raise ValueError("XMP segment too long")
    return b"\xFF\xE1" + length.to_bytes(2, "big") + payload


def add_motion_photo_xmp(
    jpeg_bytes: bytes,
    *,
    video_length: int,
    duration_ms: int,
    micro_video_offset: int | None = None,
    thumbnail_length: int | None = None,
) -> bytes:
    """
    在 JPEG 里插入 XMP 段（APP1），并写入 GainMap 元数据。
    """
    if not jpeg_bytes.startswith(b"\xFF\xD8"):
        raise ValueError("Input is not a JPEG")

    xmp_xml = build_motion_xmp_xml(
        video_length=video_length,
        duration_ms=duration_ms,
        micro_video_offset=micro_video_offset,
        thumbnail_length=thumbnail_length,
    )
    xmp_segment = build_xmp_app1_segment(xmp_xml)

    # 插入位置：在 SOI(FFD8) 和已有 APP 段之后、扫描数据之前
    insert_pos = 2  # 默认在 SOI 后
    pos = 2
    data = jpeg_bytes

    while pos < len(data) - 1:
        if data[pos] == 0xFF:
            marker = data[pos + 1]
            # SOS 或 EOI：说明后面是图像数据或文件结束，插在这里
            if marker in (0xDA, 0xD9):
                insert_pos = pos
                break
            # APPn 段：跳过（包含 EXIF / JFIF / ICC 等）
            if 0xE0 <= marker <= 0xEF:
                if pos + 3 < len(data):
                    seg_len = (data[pos + 2] << 8) | data[pos + 3]
                    pos += 2 + seg_len
                    insert_pos = pos
                    continue
            pos += 1
        else:
            pos += 1

    return data[:insert_pos] + xmp_segment + data[insert_pos:]


# ---------- 从 mp4 + 片段信息生成 Motion Photo ----------


def make_motion_photo_from_mp4(
    video_path: Path,
    cover_time: float | None,
    range_start: float | None,
    range_end: float | None,
    speed: float | None,
) -> bytes:
    """
    从 MP4 视频生成 Motion Photo 格式文件

    Motion Photo 正确格式：[主 JPEG + XMP] + [MP4 视频] + [缩略图 JPEG + XMP]

    Args:
        video_path: 已经是统一转好的 mp4
        range_start: 原视频时间轴上的选中范围起始（秒）
        range_end: 原视频时间轴上的选中范围结束（秒）
        speed: 时间轴压缩/拉伸倍速，>1 加速，<1 减速
        cover_time: 原视频时间轴上的封面时间点（秒），会 clamp 到选区内

    Returns:
        bytes: 主 JPEG + MP4 视频 + 缩略图 JPEG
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

    # 处理倍速
    if speed is None or speed <= 0:
        speed = 1.0

    clip_duration = max(range_end - range_start, 0.1)

    clip_path = video_path.with_suffix(".clip.mp4")
    cover_path = video_path.with_suffix(".cover.jpg")
    thumbnail_path = video_path.with_suffix(".thumbnail.jpg")

    # filter graph（先 setpts 再 scale）
    filter_graph = "scale=ceil(iw/2)*2:ceil(ih/2)*2"
    if abs(speed - 1.0) > 1e-3:
        filter_graph = f"setpts=PTS/{speed:.4f}," + filter_graph

    # 音频使用 atempo 链式变速（atempo 支持 0.5~2.0，超出范围拆成多段），保持音画同速
    audio_present = has_audio_stream(video_path)
    audio_filter = None
    if audio_present:
        factors: list[float] = []
        remaining = speed

        if remaining <= 0:
            remaining = 1.0

        while remaining > 2.0:
            factors.append(2.0)
            remaining /= 2.0

        while remaining < 0.5:
            factors.append(0.5)
            remaining /= 0.5

        if abs(remaining - 1.0) > 1e-3:
            factors.append(remaining)

        if not factors:
            factors.append(1.0)

        def fmt(v: float) -> str:
            s = f"{v:.4f}".rstrip("0").rstrip(".")
            return s or "1"

        atempo_chain = ",".join(f"atempo={fmt(v)}" for v in factors)
        audio_filter = f"{atempo_chain},aresample=async=1:first_pts=0"

    # 截取选区 + 倍速
    cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{range_start:.3f}",
        "-t",
        f"{clip_duration:.3f}",
        "-i",
        str(video_path),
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
        "-filter:v",
        filter_graph,
    ]

    if audio_filter:
        cmd.extend(
            [
                "-filter:a",
                audio_filter,
                "-c:a",
                "aac",
                "-b:a",
                "128k",
            ]
        )
    else:
        cmd.append("-an")

    cmd.append(str(clip_path))

    run_cmd(cmd)

    # 片段实际时长，用于 XMP（毫秒）
    duration_ms = get_video_duration_ms(clip_path)

    # 封面时间：默认用选区中点
    if cover_time is None or cover_time < 0:
        cover_time = (range_start + range_end) / 2.0
    cover_time = max(range_start, min(cover_time, range_end - 0.05))

    # 抽一帧做主照片（封面）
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

    # 抽一帧做缩略图（可以用不同的时间点）
    thumbnail_time = cover_time  # 也可以选择其他时间点
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{thumbnail_time:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(thumbnail_path),
        ]
    )

    cover_bytes = cover_path.read_bytes()
    video_bytes = clip_path.read_bytes()
    thumbnail_bytes = thumbnail_path.read_bytes()

    video_length = len(video_bytes)

    # 迭代计算 XMP 大小，因为 micro_video_offset 的数字长度会影响 XMP 段大小
    # 需要迭代直到大小稳定
    prev_thumb_size = 0
    thumb_jpeg_size = 0
    micro_video_offset = video_length  # 初始估计值

    for _ in range(5):  # 最多迭代 5 次
        thumbnail_with_xmp = add_motion_photo_xmp(
            thumbnail_bytes,
            video_length=video_length,
            duration_ms=duration_ms,
            micro_video_offset=micro_video_offset,
        )
        thumb_jpeg_size = len(thumbnail_with_xmp)

        # 更新 micro_video_offset
        new_offset = video_length + thumb_jpeg_size

        if thumb_jpeg_size == prev_thumb_size:
            # 大小稳定，退出循环
            break

        prev_thumb_size = thumb_jpeg_size
        micro_video_offset = new_offset

    # 用最终稳定的值生成主 JPEG 的 XMP
    jpeg_with_xmp = add_motion_photo_xmp(
        cover_bytes,
        video_length=video_length,
        duration_ms=duration_ms,
        micro_video_offset=micro_video_offset,
        thumbnail_length=thumb_jpeg_size,
    )

    # 确保缩略图也使用最终的 offset
    thumbnail_with_xmp = add_motion_photo_xmp(
        thumbnail_bytes,
        video_length=video_length,
        duration_ms=duration_ms,
        micro_video_offset=micro_video_offset,
    )

    # Motion Photo 完整格式：主 JPEG + MP4 + 缩略图 JPEG
    return jpeg_with_xmp + video_bytes + thumbnail_with_xmp
