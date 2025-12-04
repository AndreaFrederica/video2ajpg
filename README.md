# video2ajpg / FFmpeg Motion Photo Backend

一个基于 FastAPI + FFmpeg 的后端服务，用于把 GIF/视频转码为 mp4 预览，并生成 Android Motion Photo（JPEG + MP4 + 缩略图）输出。前端可通过跨域接口调用。

## 运行（uv 管理）
- 安装依赖：`uv sync`
- 启动服务：`uv run uvicorn ffmpeg_service:app --host 0.0.0.0 --port 8000`
- 需要本机可用的 `ffmpeg`/`ffprobe`。

## 环境变量
- `FFMPEG_SERVICE_TOKEN`（可选）：设置后启用 Bearer Token 鉴权。
- `SESSION_TTL_SECONDS`（可选）：Session 保留时间，默认 86400 秒。

## 主要接口
- `HEAD /health`：健康检查
- `POST /prepare`：上传并转码为 mp4，返回 `session_id` 和预览 URL
- `GET/HEAD /preview/{session_id}.mp4`：获取或探测预览视频
- `POST /convert`：生成 Motion Photo（JPEG 二进制）
- `POST /thumbnail`：按时间点生成缩略图（JPEG 二进制）
- `POST /cleanup`：清理指定 session

所有接口均允许跨域访问；如启用 token，请在请求头加 `Authorization: Bearer <token>`。

## 授权
本项目采用 Mozilla Public License 2.0（MPL-2.0），署名：Andrea Frederica。详见 `LICENSE` 文件。
