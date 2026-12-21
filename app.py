"""A small, local video downloader powered by yt-dlp."""

from __future__ import annotations

import ipaddress
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlparse

import imageio_ffmpeg
import requests
import yt_dlp
from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
from werkzeug.exceptions import BadRequest
from werkzeug.utils import secure_filename
from werkzeug.wsgi import wrap_file
from yt_dlp.utils import DownloadError


class DownloadCancelled(Exception):
    """Raised by a progress hook to stop a yt-dlp download cleanly."""


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

JOB_TTL_SECONDS = 60 * 60
INFO_CACHE_TTL_SECONDS = 5 * 60
INFO_CACHE_MAX_ENTRIES = 64
DOWNLOAD_STREAM_BUFFER_SIZE = 1024 * 1024
DIRECT_STREAM_TTL_SECONDS = 10 * 60
DOWNLOAD_SLOTS = threading.BoundedSemaphore(1)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
info_jobs: dict[str, dict] = {}
info_jobs_lock = threading.Lock()
INFO_CACHE: dict[str, tuple[float, dict]] = {}
info_cache_lock = threading.Lock()
direct_streams: dict[str, dict] = {}
direct_streams_lock = threading.Lock()

QUALITY_PRESETS = (
    ("2160p", 2160, "4K"),
    ("1080p", 1080, "1080p"),
    ("720p", 720, "720p"),
    ("480p", 480, "480p"),
)


def _remove_job_directory(job: dict) -> None:
    directory = job.get("directory")
    if directory:
        shutil.rmtree(directory, ignore_errors=True)


def _cleanup_expired_jobs() -> None:
    now = time.time()
    with jobs_lock:
        expired = [
            job_id
            for job_id, job in jobs.items()
            if job["status"] not in ("queued", "downloading", "processing")
            and now - job["created_at"] > JOB_TTL_SECONDS
        ]
        for job_id in expired:
            _remove_job_directory(jobs.pop(job_id))
    with info_jobs_lock:
        expired_info_jobs = [
            job_id
            for job_id, job in info_jobs.items()
            if now - job["created_at"] > JOB_TTL_SECONDS
        ]
        for job_id in expired_info_jobs:
            info_jobs.pop(job_id)
    with direct_streams_lock:
        expired_streams = [
            stream_id
            for stream_id, stream in direct_streams.items()
            if now - stream["created_at"] > DIRECT_STREAM_TTL_SECONDS
        ]
        for stream_id in expired_streams:
            stream = direct_streams.pop(stream_id)
            if stream.get("slot_reserved"):
                DOWNLOAD_SLOTS.release()


def _validated_url(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Paste a video link to get started.")

    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("That link doesn’t look right. Paste a complete http or https video URL.")
    if parsed.username or parsed.password:
        raise ValueError("Links containing a username or password aren’t supported.")

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise ValueError("For safety, links to this computer or a local network aren’t supported.")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("For safety, links to this computer or a local network aren’t supported.")
    return url


def _friendly_error(error: Exception) -> tuple[str, int]:
    message = str(error).lower()
    if any(
        term in message
        for term in (
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "javascript challenge",
            "challenge solving failed",
            "unable to extract player response",
        )
    ):
        return (
            "YouTube blocked this Render request with a bot check (HTTP 429). Refresh the YouTube cookies "
            "secret in Render using a recent Netscape-format export from a browser signed in to YouTube, "
            "then redeploy. If it still fails, YouTube may be blocking Render’s server IP.",
            422,
        )
    if any(term in message for term in ("private video", "sign in", "login required", "age-restricted")):
        return (
            "This video is private or restricted. Check that it’s public and try another video if needed.",
            422,
        )
    if "requested format is not available" in message:
        return (
            "The selected quality isn’t available for this video. Try a lower quality or choose another video.",
            422,
        )
    if any(
        term in message
        for term in (
            "no video formats found",
            "no formats found",
            "no downloadable audio or video streams",
        )
    ):
        return (
            "The video details loaded, but no downloadable audio or video streams were returned. "
            "This can happen when YouTube temporarily limits the server or the video is restricted. "
            "Try again later or use another public video.",
            422,
        )
    if any(term in message for term in ("unsupported url", "unsupported site", "no suitable extractor")):
        return "This video site or link isn’t supported. Check the URL or try a supported video site.", 422
    if any(term in message for term in ("http error 429", "too many requests", "rate limit")):
        return "The video site is temporarily limiting requests. Wait a few minutes, then try again.", 429
    if any(term in message for term in ("not available in your country", "geo restricted", "geographic restriction")):
        return "This video is restricted in the server’s region and can’t be downloaded from here.", 422
    if any(term in message for term in ("timed out", "timeout", "temporary failure in name resolution")):
        return "The video site took too long to respond. Check your connection and try again shortly.", 504
    if any(term in message for term in ("http error 403", "forbidden")):
        return "The video site blocked this request. Check that the video is public and try again later.", 422
    if any(term in message for term in ("video unavailable", "has been removed", "not available")):
        return "This video is unavailable or has been removed. Check the link or try another video.", 422
    if any(term in message for term in ("ffmpeg", "postprocessing")):
        return "The video was downloaded, but FFmpeg couldn’t convert or combine it. Try another format or contact support.", 503
    if isinstance(error, DownloadError):
        return (
            "The download failed. Check that the video opens and is public, then retry or choose another quality.",
            422,
        )
    return "The app couldn’t reach the video site. Check your connection and try again shortly.", 502


def _format_size(byte_count: int | float | None) -> str | None:
    if not byte_count or byte_count <= 0:
        return None
    size = float(byte_count)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return None


def _platform_name(info: dict) -> str:
    name = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    if "youtube" in name:
        return "YouTube"
    if "instagram" in name:
        return "Instagram"
    if "pinterest" in name:
        return "Pinterest"
    if "snapchat" in name:
        return "Snapchat"
    return str(info.get("extractor") or "Video").removesuffix("IE") or "Video"


def _quality_options(info: dict) -> list[dict]:
    formats = info.get("formats") or []
    video_formats = [
        item
        for item in formats
        if item.get("vcodec") not in (None, "none")
        and isinstance(item.get("height"), (int, float))
    ]
    audio_formats = [
        item
        for item in formats
        if item.get("acodec") not in (None, "none") and item.get("vcodec") == "none"
    ]
    has_video = any(item.get("vcodec") not in (None, "none") for item in formats)
    has_audio = any(item.get("acodec") not in (None, "none") for item in formats)
    video_formats_without_dimensions = has_video and not video_formats
    options = []
    for key, height, label in QUALITY_PRESETS:
        matching = [item for item in video_formats if item["height"] <= height]
        selected = max(
            matching or video_formats,
            key=lambda item: (item.get("height") or 0, item.get("tbr") or 0),
            default=None,
        )
        quality_available = any(item["height"] >= height for item in video_formats)
        byte_count = None
        if selected:
            byte_count = selected.get("filesize") or selected.get("filesize_approx")
            if selected.get("acodec") == "none" and audio_formats:
                audio = max(audio_formats, key=lambda item: item.get("tbr") or 0)
                audio_size = audio.get("filesize") or audio.get("filesize_approx")
                if byte_count and audio_size:
                    byte_count += audio_size
        options.append(
            {
                "id": key,
                "label": label,
                "format": "MP4",
                "size": _format_size(byte_count) or "Size varies",
                "available": quality_available or video_formats_without_dimensions,
            }
        )
    options.append(
        {
            "id": "mp3",
            "label": "Audio only",
            "format": "MP3 · 192 kbps",
            "size": "Audio",
            "available": has_audio,
        }
    )
    return options


def _add_cookiefile_option(options: dict) -> None:
    source_path = "/etc/secrets/cookies.txt"
    writable_path = "/tmp/cookies.txt"
    if os.path.exists(source_path):
        if not os.path.exists(writable_path):
            shutil.copyfile(source_path, writable_path)
        options["cookiefile"] = writable_path


def _add_youtube_js_runtime_options(options: dict) -> None:
    node_path = shutil.which("node")
    if node_path:
        options["js_runtimes"] = {"node": {"path": node_path}}
        options["remote_components"] = ["ejs:github"]


def _is_no_formats_error(error: Exception) -> bool:
    message = str(error).lower()
    return any(
        phrase in message
        for phrase in (
            "requested format is not available",
            "no video formats found",
            "no formats found",
        )
    )


def _is_retryable_youtube_error(error: Exception) -> bool:
    return _is_no_formats_error(error)


def _extract_info_with_options(url: str, options: dict) -> dict:
    with yt_dlp.YoutubeDL(options) as extractor:
        return extractor.extract_info(url, download=False)


def _get_cached_video_info(url: str) -> dict | None:
    now = time.monotonic()
    with info_cache_lock:
        expired = [
            cached_url
            for cached_url, (cached_at, _info) in INFO_CACHE.items()
            if now - cached_at >= INFO_CACHE_TTL_SECONDS
        ]
        for cached_url in expired:
            INFO_CACHE.pop(cached_url, None)

        cached = INFO_CACHE.get(url)
        return deepcopy(cached[1]) if cached else None


def _cache_video_info(url: str, info: dict) -> None:
    if not any(option["available"] for option in _quality_options(info)):
        return

    now = time.monotonic()
    with info_cache_lock:
        if url not in INFO_CACHE and len(INFO_CACHE) >= INFO_CACHE_MAX_ENTRIES:
            oldest_url = min(INFO_CACHE, key=lambda key: INFO_CACHE[key][0])
            INFO_CACHE.pop(oldest_url, None)
        INFO_CACHE[url] = (now, deepcopy(info))


def _select_direct_mp4(info: dict, max_height: int) -> dict | None:
    if _platform_name(info) != "YouTube":
        return None

    candidates = [
        item
        for item in info.get("formats") or []
        if item.get("ext") == "mp4"
        and item.get("vcodec") not in (None, "none")
        and item.get("acodec") not in (None, "none")
        and isinstance(item.get("height"), (int, float))
        and item["height"] <= max_height
        and isinstance(item.get("url"), str)
        and item["url"].startswith("https://")
        and _is_google_video_url(item["url"])
    ]
    return max(
        candidates,
        key=lambda item: (item.get("height") or 0, item.get("tbr") or 0),
        default=None,
    )


def _is_google_video_url(url: str) -> bool:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        hostname == "googlevideo.com" or hostname.endswith(".googlevideo.com")
    )


def _probe_direct_stream(format_info: dict) -> bool:
    url = format_info.get("url")
    if not isinstance(url, str) or not _is_google_video_url(url):
        return False
    headers = dict(format_info.get("http_headers") or {})
    headers["Range"] = "bytes=0-0"
    try:
        upstream = requests.get(
            url,
            headers=headers,
            stream=True,
            timeout=(3, 8),
            allow_redirects=False,
        )
    except requests.RequestException as error:
        app.logger.warning("Direct stream preflight failed (%s)", type(error).__name__)
        return False
    try:
        return upstream.status_code in (200, 206)
    finally:
        upstream.close()


def _register_direct_stream(
    url: str,
    quality: str,
    fast: bool,
    info: dict,
    format_info: dict,
) -> tuple[str, str] | None:
    if not DOWNLOAD_SLOTS.acquire(blocking=False):
        return None

    title = str(info.get("title") or "video")
    filename = secure_filename(f"{title}.mp4") or "video.mp4"
    stream_id = secrets.token_urlsafe(24)
    with direct_streams_lock:
        direct_streams[stream_id] = {
            "created_at": time.time(),
            "url": format_info["url"],
            "http_headers": dict(format_info.get("http_headers") or {}),
            "filename": filename,
            "quality": quality,
            "fast": fast,
            "source_url": url,
            "slot_reserved": True,
        }
    return stream_id, filename


def _get_ffmpeg_path() -> str:
    return shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


def _extract_video_info(url: str) -> dict:
    cached_info = _get_cached_video_info(url)
    if cached_info is not None:
        return cached_info

    options = {
        "quiet": True,
        "noplaylist": True,
        "skip_download": True,
        "extract_flat": False,
    }
    _add_youtube_js_runtime_options(options)
    _add_cookiefile_option(options)
    if "cookiefile" not in options:
        info = _extract_info_with_options(url, options)
        _cache_video_info(url, info)
        return info

    fallback_options = options.copy()
    fallback_options.pop("cookiefile")
    try:
        info = _extract_info_with_options(url, options)
    except DownloadError as error:
        if not _is_retryable_youtube_error(error):
            raise
        app.logger.warning("YouTube lookup failed with cookies; retrying metadata lookup without cookies")
        info = _extract_info_with_options(url, fallback_options)
        _cache_video_info(url, info)
        return info

    if any(option["available"] for option in _quality_options(info)):
        _cache_video_info(url, info)
        return info

    app.logger.warning("No playable YouTube formats with cookies; retrying metadata lookup without cookies")
    info = _extract_info_with_options(url, fallback_options)
    _cache_video_info(url, info)
    return info


def _download_with_options(url: str, options: dict) -> None:
    with yt_dlp.YoutubeDL(options) as downloader:
        downloader.download([url])


def _download_with_cookie_fallback(url: str, options: dict, directory: str) -> None:
    try:
        _download_with_options(url, options)
    except DownloadError as error:
        if "cookiefile" not in options or not _is_retryable_youtube_error(error):
            raise

        app.logger.warning("YouTube download failed with cookies; retrying without cookies")
        for partial_file in Path(directory).iterdir():
            if partial_file.is_file():
                partial_file.unlink()

        fallback_options = options.copy()
        fallback_options.pop("cookiefile")
        _download_with_options(url, fallback_options)


def _serialize_video_info(info: dict) -> dict:
    options = _quality_options(info)
    if not any(option["available"] for option in options):
        raise DownloadError("No downloadable audio or video streams were returned")

    return {
        "title": info.get("title") or "Untitled video",
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown creator",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "platform": _platform_name(info),
        "options": options,
    }


def _run_info_lookup(job_id: str, url: str) -> None:
    try:
        info = _serialize_video_info(_extract_video_info(url))
    except Exception as error:
        message, _status = _friendly_error(error)
        if isinstance(error, DownloadError):
            app.logger.info("Video info could not be fetched: %s", error)
        else:
            app.logger.exception("Video info lookup failed")
        with info_jobs_lock:
            job = info_jobs.get(job_id)
            if job:
                job.update(status="error", error=message)
    else:
        with info_jobs_lock:
            job = info_jobs.get(job_id)
            if job:
                job.update(status="completed", info=info)
    finally:
        DOWNLOAD_SLOTS.release()


def _update_progress(job_id: str, **values: object) -> None:
    with jobs_lock:
        job = jobs.get(job_id)
        if job:
            job.update(values)


def _run_download(
    job_id: str,
    url: str,
    quality: str,
    fast: bool = False,
    ffmpeg_path: str | None = None,
) -> None:
    job = jobs[job_id]
    ffmpeg_path = ffmpeg_path or _get_ffmpeg_path()
    directory = job["directory"]
    output_template = str(Path(directory) / "%(title).180B [%(id)s].%(ext)s")
    stream_totals: dict[str, tuple[int, int]] = {}
    reported_percent = 0
    cancel_event = job["cancel_event"]

    def progress_hook(data: dict) -> None:
        nonlocal reported_percent
        if cancel_event.is_set():
            raise DownloadCancelled()
        if data.get("status") == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes") or 0
            stream_key = str(data.get("filename") or data.get("url") or "stream")
            if total:
                stream_totals[stream_key] = (downloaded, int(total))
                total_downloaded = sum(values[0] for values in stream_totals.values())
                total_expected = sum(values[1] for values in stream_totals.values())
                percent = min(99, round(total_downloaded * 100 / total_expected)) if total_expected else None
                if percent is not None:
                    reported_percent = max(reported_percent, percent)
                    percent = reported_percent
            else:
                percent = None
                total_expected = None
            _update_progress(
                job_id,
                status="downloading",
                progress=percent,
                downloaded_bytes=sum(values[0] for values in stream_totals.values()) if stream_totals else downloaded,
                total_bytes=sum(values[1] for values in stream_totals.values()) if stream_totals else total,
                speed=data.get("speed"),
                eta=data.get("eta"),
            )
        elif data.get("status") == "finished":
            _update_progress(job_id, status="downloading")

    def postprocessor_hook(data: dict) -> None:
        if cancel_event.is_set():
            raise DownloadCancelled()
        if data.get("status") == "started":
            _update_progress(job_id, status="processing", progress=99)

    ydl_options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "outtmpl": output_template,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "continuedl": True,
        "overwrites": True,
        "ffmpeg_location": ffmpeg_path,
        "buffersize": 1024 * 256,
        "http_chunk_size": 10485760,
        "concurrent_fragment_downloads": 16,
        "retries": 3,
    }
    _add_youtube_js_runtime_options(ydl_options)
    _add_cookiefile_option(ydl_options)
    if fast:
        ydl_options.update(
            {
                "format": (
                    "best[height<=480][ext=mp4]/"
                    "bestvideo[height<=480]+bestaudio/best[height<=480]/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    elif quality == "mp3":
        ydl_options.update(
            {
                "format": "bestaudio/best",
                "postprocessors": [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ],
            }
        )
    else:
        max_height = int(quality.removesuffix("p"))
        if max_height <= 720:
            ydl_options["format"] = (
                f"best[height<={max_height}][ext=mp4]/"
                f"bestvideo[height<={max_height}]+bestaudio/"
                f"best[height<={max_height}]/best"
            )
        else:
            ydl_options["format"] = (
                f"bestvideo[height<={max_height}]+bestaudio/"
                f"best[height<={max_height}]/best"
            )
        ydl_options["merge_output_format"] = "mp4"

    try:
        _download_with_cookie_fallback(url, ydl_options, directory)
        if cancel_event.is_set():
            raise DownloadCancelled()
        files = [path for path in Path(directory).iterdir() if path.is_file()]
        if not files:
            raise DownloadError("yt-dlp did not produce an output file")
        output_file = max(files, key=lambda path: path.stat().st_mtime)
        _update_progress(
            job_id,
            status="completed",
            progress=100,
            filepath=str(output_file),
            filename=output_file.name,
            error=None,
        )
    except DownloadCancelled:
        _remove_job_directory(job)
        _update_progress(
            job_id,
            status="cancelled",
            progress=0,
            filepath=None,
            filename=None,
            error=None,
        )
    except Exception as error:
        if cancel_event.is_set():
            _remove_job_directory(job)
            _update_progress(
                job_id,
                status="cancelled",
                progress=0,
                filepath=None,
                filename=None,
                error=None,
            )
        else:
            message, _ = _friendly_error(error)
            if isinstance(error, DownloadError):
                app.logger.info("Download job %s failed: %s", job_id, error)
            else:
                app.logger.exception("Download job %s failed", job_id)
            _update_progress(job_id, status="error", error=message)
    finally:
        DOWNLOAD_SLOTS.release()


@app.get("/")
def home():
    _cleanup_expired_jobs()
    return render_template("index.html")


@app.post("/api/info")
def video_info():
    _cleanup_expired_jobs()
    if not request.is_json:
        return jsonify(error="Send the video link as JSON."), 400
    try:
        payload = request.get_json()
    except BadRequest:
        return jsonify(error="The request wasn’t valid JSON."), 400
    try:
        url = _validated_url(payload.get("url") if isinstance(payload, dict) else None)
    except ValueError as error:
        return jsonify(error=str(error)), 400

    if not DOWNLOAD_SLOTS.acquire(blocking=False):
        return jsonify(error="Another video lookup or download is already running. Try again shortly."), 429

    job_id = secrets.token_urlsafe(18)
    with info_jobs_lock:
        info_jobs[job_id] = {"status": "processing", "created_at": time.time()}
    try:
        thread = threading.Thread(
            target=_run_info_lookup,
            args=(job_id, url),
            name=f"info-{job_id[:8]}",
            daemon=True,
        )
        thread.start()
    except RuntimeError:
        DOWNLOAD_SLOTS.release()
        with info_jobs_lock:
            info_jobs.pop(job_id, None)
        app.logger.exception("Could not start video info lookup")
        return jsonify(error="The video lookup couldn’t be started. Please try again."), 500
    return jsonify(id=job_id), 202


@app.get("/api/info/<job_id>")
def video_info_status(job_id: str):
    _cleanup_expired_jobs()
    with info_jobs_lock:
        job = info_jobs.get(job_id)
        if not job:
            return jsonify(error="This video lookup has expired. Please try again."), 404
        if job["status"] == "completed":
            return jsonify(status="completed", info=job["info"])
        if job["status"] == "error":
            return jsonify(status="error", error=job["error"])
        return jsonify(status="processing"), 202


@app.post("/api/download")
def start_download():
    _cleanup_expired_jobs()
    if not request.is_json:
        return jsonify(error="Send the video link and quality as JSON."), 400
    try:
        payload = request.get_json()
    except BadRequest:
        return jsonify(error="The request wasn’t valid JSON."), 400
    if not isinstance(payload, dict):
        return jsonify(error="Choose a video quality before downloading."), 400
    try:
        url = _validated_url(payload.get("url"))
    except ValueError as error:
        return jsonify(error=str(error)), 400

    quality = payload.get("quality")
    if quality not in {preset[0] for preset in QUALITY_PRESETS} | {"mp3"}:
        return jsonify(error="Choose one of the available quality options."), 400
    fast = payload.get("fast") is True
    if fast and quality == "mp3":
        return jsonify(error="Fast download is available for MP4 video only."), 400

    if quality in {"480p", "720p"} or fast:
        max_height = 480 if fast else int(quality.removesuffix("p"))
        cached_info = _get_cached_video_info(url)
        if cached_info:
            format_info = _select_direct_mp4(cached_info, max_height)
            if format_info and _probe_direct_stream(format_info):
                registered_stream = _register_direct_stream(
                    url,
                    quality,
                    fast,
                    cached_info,
                    format_info,
                )
                if registered_stream:
                    stream_id, filename = registered_stream
                    return jsonify(
                        mode="direct",
                        url=f"/api/direct-download/{stream_id}",
                        filename=filename,
                    )

    ffmpeg_path = _get_ffmpeg_path()
    if not ffmpeg_path:
        return jsonify(error="FFmpeg is required. Install it, then restart the app."), 503
    if not DOWNLOAD_SLOTS.acquire(blocking=False):
        return jsonify(error="Another video lookup or download is already running. Try again shortly."), 429

    job_id = secrets.token_urlsafe(18)
    try:
        directory = tempfile.mkdtemp(prefix="stillframe-download-")
    except OSError:
        DOWNLOAD_SLOTS.release()
        app.logger.exception("Could not create temporary download folder")
        return jsonify(error="The download couldn’t be prepared. Check available disk space and try again."), 500
    job = {
        "status": "queued",
        "progress": 0,
        "created_at": time.time(),
        "directory": directory,
        "cancel_event": threading.Event(),
        "filepath": None,
        "filename": None,
        "error": None,
    }
    with jobs_lock:
        jobs[job_id] = job
    try:
        thread = threading.Thread(
            target=_run_download,
            args=(job_id, url, quality, fast, ffmpeg_path),
            name=f"download-{job_id[:8]}",
            daemon=True,
        )
        thread.start()
    except RuntimeError:
        DOWNLOAD_SLOTS.release()
        with jobs_lock:
            jobs.pop(job_id, None)
        _remove_job_directory(job)
        app.logger.exception("Could not start download worker")
        return jsonify(error="The download couldn’t be started. Please try again."), 500
    return jsonify(id=job_id), 202


def _fallback_direct_stream(stream: dict):
    ffmpeg_path = _get_ffmpeg_path()
    if not ffmpeg_path:
        DOWNLOAD_SLOTS.release()
        return jsonify(error="FFmpeg is required for the fallback download."), 503

    try:
        directory = tempfile.mkdtemp(prefix="stillframe-download-")
    except OSError:
        DOWNLOAD_SLOTS.release()
        app.logger.exception("Could not create fallback download folder")
        return jsonify(error="The direct stream failed and a fallback download couldn’t be prepared."), 500

    job_id = secrets.token_urlsafe(18)
    job = {
        "status": "queued",
        "progress": 0,
        "created_at": time.time(),
        "directory": directory,
        "cancel_event": threading.Event(),
        "filepath": None,
        "filename": None,
        "error": None,
    }
    with jobs_lock:
        jobs[job_id] = job

    _run_download(
        job_id,
        stream["source_url"],
        stream["quality"],
        stream["fast"],
        ffmpeg_path,
    )
    with jobs_lock:
        completed = jobs.get(job_id, {}).get("status") == "completed"
        error = jobs.get(job_id, {}).get("error")
    if not completed:
        _remove_job_directory(job)
        return jsonify(error=error or "The fallback download could not be completed."), 502
    return download_file(job_id)


@app.get("/api/direct-download/<stream_id>")
def direct_download(stream_id: str):
    _cleanup_expired_jobs()
    with direct_streams_lock:
        stream = direct_streams.pop(stream_id, None)
    if not stream:
        return jsonify(error="This direct download expired. Please start it again."), 404

    headers = dict(stream["http_headers"])
    headers["Accept-Encoding"] = "identity"
    range_header = request.headers.get("Range")
    if range_header:
        headers["Range"] = range_header
    try:
        upstream = requests.get(
            stream["url"],
            headers=headers,
            stream=True,
            timeout=(10, 60),
            allow_redirects=False,
        )
    except requests.RequestException as error:
        app.logger.warning("Direct stream failed before response (%s); using yt-dlp fallback", type(error).__name__)
        return _fallback_direct_stream(stream)

    if upstream.status_code not in (200, 206):
        app.logger.warning(
            "Direct stream returned HTTP %s; using yt-dlp fallback",
            upstream.status_code,
        )
        upstream.close()
        return _fallback_direct_stream(stream)

    chunks = upstream.iter_content(chunk_size=DOWNLOAD_STREAM_BUFFER_SIZE)
    try:
        first_chunk = next(chunks, None)
    except requests.RequestException as error:
        app.logger.warning("Direct stream stalled before first chunk (%s); using yt-dlp fallback", type(error).__name__)
        upstream.close()
        return _fallback_direct_stream(stream)

    response_headers = {
        "Content-Disposition": f'attachment; filename="{stream["filename"]}"',
        "Accept-Ranges": upstream.headers.get("Accept-Ranges", "bytes"),
        "X-Content-Type-Options": "nosniff",
    }
    for header in ("Content-Length", "Content-Range"):
        if header in upstream.headers:
            response_headers[header] = upstream.headers[header]

    stream_closed = False

    def close_stream():
        nonlocal stream_closed
        if not stream_closed:
            stream_closed = True
            upstream.close()
            DOWNLOAD_SLOTS.release()

    def proxy_chunks():
        try:
            if first_chunk:
                yield first_chunk
            yield from chunks
        except requests.RequestException as error:
            app.logger.warning("Direct stream ended early (%s)", type(error).__name__)
        finally:
            close_stream()

    response = Response(
        stream_with_context(proxy_chunks()),
        status=upstream.status_code,
        headers=response_headers,
        content_type=upstream.headers.get("Content-Type", "video/mp4"),
        direct_passthrough=True,
    )
    response.call_on_close(close_stream)
    return response


@app.post("/api/download/<job_id>/cancel")
def cancel_download(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify(error="This download has expired. Start it again to continue."), 404
        if job["status"] not in ("queued", "downloading", "processing", "cancelling"):
            return jsonify(error="This download is no longer active."), 409
        job["cancel_event"].set()
        job["status"] = "cancelling"
    return jsonify(status="cancelling"), 202


@app.get("/api/download/<job_id>")
def download_status(job_id: str):
    _cleanup_expired_jobs()
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify(error="This download has expired. Start it again to continue."), 404
        return jsonify(
            status=job["status"],
            progress=job["progress"],
            downloaded_bytes=job.get("downloaded_bytes"),
            total_bytes=job.get("total_bytes"),
            speed=job.get("speed"),
            eta=job.get("eta"),
            filename=job.get("filename"),
            error=job.get("error"),
        )


@app.get("/api/download/<job_id>/file")
def download_file(job_id: str):
    _cleanup_expired_jobs()
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify(error="This download has expired. Start it again to continue."), 404
        if job["status"] != "completed" or not job.get("filepath"):
            return jsonify(error="This file isn’t ready yet."), 409
        filepath = Path(job["filepath"])
        if not filepath.is_file():
            return jsonify(error="The temporary file is no longer available. Start the download again."), 404
        filename = secure_filename(job.get("filename") or filepath.name) or "video"

    response = send_file(filepath, as_attachment=True, download_name=filename, conditional=False)
    original_iterator = response.response
    close_original = getattr(original_iterator, "close", None)
    if close_original:
        close_original()
    file_iterator = wrap_file(
        request.environ,
        filepath.open("rb"),
        buffer_size=DOWNLOAD_STREAM_BUFFER_SIZE,
    )

    def cleanup_stream():
        try:
            yield from file_iterator
        finally:
            try:
                close = getattr(file_iterator, "close", None)
                if close:
                    close()
            finally:
                _remove_job_directory(job)

    response.response = cleanup_stream()
    response.call_on_close(lambda: _remove_job_directory(job))
    return response


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
