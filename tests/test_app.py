import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_dlp.utils import DownloadError

import app


class StillframeApiTests(unittest.TestCase):
    def setUp(self):
        app.app.config.update(TESTING=True)
        self.client = app.app.test_client()
        with app.info_cache_lock:
            app.INFO_CACHE.clear()
        with app.direct_streams_lock:
            app.direct_streams.clear()

    def wait_for_info_result(self, job_id):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/info/{job_id}")
            if response.status_code != 202:
                return response
            time.sleep(0.01)
        self.fail("Video info lookup did not finish in time")

    def test_homepage_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"A moment", response.data)

    def test_info_requires_a_complete_public_web_url(self):
        missing = self.client.post("/api/info", json={})
        local = self.client.post("/api/info", json={"url": "http://127.0.0.1/video"})
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(local.status_code, 400)
        self.assertIn("Paste a video link", missing.get_json()["error"])
        self.assertIn("local network", local.get_json()["error"])

    def test_download_errors_explain_common_causes_and_next_steps(self):
        cases = (
            (
                DownloadError("Requested format is not available"),
                "selected quality isn’t available",
                422,
            ),
            (
                DownloadError("No downloadable audio or video streams were returned"),
                "no downloadable audio or video streams",
                422,
            ),
            (
                DownloadError("Sign in to confirm you're not a bot"),
                "Refresh the YouTube cookies secret in Render",
                422,
            ),
            (
                DownloadError("HTTP Error 429: Too Many Requests"),
                "Wait a few minutes",
                429,
            ),
            (
                TimeoutError("Connection timed out"),
                "took too long to respond",
                504,
            ),
            (
                RuntimeError("FFmpeg postprocessing failed"),
                "couldn’t convert or combine",
                503,
            ),
        )

        for error, expected_message, expected_status in cases:
            with self.subTest(error=error):
                message, status = app._friendly_error(error)
                self.assertIn(expected_message, message)
                self.assertEqual(status, expected_status)

    @patch("app._extract_video_info")
    def test_info_returns_platform_and_quality_choices(self, extract_info):
        extract_info.return_value = {
            "title": "A test film",
            "uploader": "Test Studio",
            "duration": 12,
            "thumbnail": "https://example.com/cover.jpg",
            "extractor_key": "Youtube",
            "formats": [
                {"height": 720, "vcodec": "avc1", "acodec": "none", "tbr": 1500, "filesize": 1000},
                {"height": 480, "vcodec": "avc1", "acodec": "mp4a", "tbr": 900, "filesize": 700},
                {"vcodec": "none", "acodec": "mp4a", "tbr": 128, "filesize": 100},
            ],
        }

        started = self.client.post("/api/info", json={"url": "https://youtu.be/example"})
        self.assertEqual(started.status_code, 202)
        response = self.wait_for_info_result(started.get_json()["id"])
        data = response.get_json()["info"]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["platform"], "YouTube")
        self.assertEqual(data["title"], "A test film")
        qualities = {option["id"]: option for option in data["options"]}
        self.assertFalse(qualities["2160p"]["available"])
        self.assertTrue(qualities["720p"]["available"])
        self.assertTrue(qualities["480p"]["available"])
        self.assertEqual(qualities["mp3"]["format"], "MP3 · 192 kbps")

    def test_extract_video_info_caches_results_for_five_minutes(self):
        extractor_calls = []

        class FakeExtractor:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                extractor_calls.append(_url)
                return {
                    "title": "Cached video",
                    "formats": [
                        {"height": 720, "vcodec": "avc1", "acodec": "mp4a"},
                    ],
                }

        with (
            patch("app.os.path.exists", return_value=False),
            patch("app.shutil.which", return_value=None),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
            patch("app.time.monotonic", return_value=100),
        ):
            first = app._extract_video_info("https://youtu.be/cache-test")
            second = app._extract_video_info("https://youtu.be/cache-test")

        self.assertEqual(len(extractor_calls), 1)
        self.assertEqual(first["title"], second["title"])

        with (
            patch("app.os.path.exists", return_value=False),
            patch("app.shutil.which", return_value=None),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
            patch("app.time.monotonic", return_value=401),
        ):
            app._extract_video_info("https://youtu.be/cache-test")

        self.assertEqual(len(extractor_calls), 2)

    def test_info_returns_immediately_while_extraction_runs_in_background(self):
        extraction_started = threading.Event()
        finish_extraction = threading.Event()

        def slow_extract(_url):
            extraction_started.set()
            finish_extraction.wait(timeout=2)
            return {
                "title": "A test film",
                "formats": [
                    {"format_id": "sb0", "vcodec": "none", "acodec": "none"},
                ],
            }

        try:
            with patch("app._extract_video_info", side_effect=slow_extract):
                started = self.client.post("/api/info", json={"url": "https://youtu.be/example"})
                self.assertEqual(started.status_code, 202)
                self.assertTrue(extraction_started.wait(timeout=1))
                status = self.client.get(f"/api/info/{started.get_json()['id']}")
                self.assertEqual(status.status_code, 202)
                self.assertEqual(status.get_json()["status"], "processing")
                finish_extraction.set()
                completed = self.wait_for_info_result(started.get_json()["id"])

            self.assertEqual(completed.get_json()["status"], "error")
            self.assertIn("no downloadable audio or video streams", completed.get_json()["error"])
        finally:
            finish_extraction.set()

    def test_quality_options_supports_combined_audio_video_formats(self):
        qualities = {
            option["id"]: option
            for option in app._quality_options(
                {
                    "formats": [
                        {"height": 720, "vcodec": "avc1", "acodec": "mp4a"},
                    ]
                }
            )
        }

        self.assertFalse(qualities["1080p"]["available"])
        self.assertTrue(qualities["720p"]["available"])
        self.assertTrue(qualities["480p"]["available"])
        self.assertTrue(qualities["mp3"]["available"])

    def test_quality_options_estimate_size_for_each_resolution(self):
        qualities = {
            option["id"]: option
            for option in app._quality_options(
                {
                    "formats": [
                        {"height": 480, "vcodec": "avc1", "acodec": "none", "filesize": 1_000_000},
                        {"height": 720, "vcodec": "avc1", "acodec": "none", "filesize": 2_000_000},
                        {"height": 1080, "vcodec": "avc1", "acodec": "none", "filesize": 4_000_000},
                        {"height": 2160, "vcodec": "avc1", "acodec": "none", "filesize": 8_000_000},
                        {"vcodec": "none", "acodec": "mp4a", "filesize": 500_000},
                    ]
                }
            )
        }

        self.assertEqual(qualities["480p"]["size"], "1.4 MB")
        self.assertEqual(qualities["720p"]["size"], "2.4 MB")
        self.assertEqual(qualities["1080p"]["size"], "4.3 MB")
        self.assertEqual(qualities["2160p"]["size"], "8.1 MB")

    def test_quality_options_does_not_treat_storyboards_as_audio_or_video(self):
        qualities = {
            option["id"]: option
            for option in app._quality_options(
                {"formats": [{"vcodec": "none", "acodec": "none"}]}
            )
        }

        self.assertFalse(qualities["720p"]["available"])
        self.assertFalse(qualities["mp3"]["available"])

    def test_direct_mp4_selection_requires_a_combined_youtube_format(self):
        info = {
            "extractor_key": "Youtube",
            "formats": [
                {
                    "format_id": "video-only",
                    "url": "https://rr1.googlevideo.com/video-only",
                    "ext": "mp4",
                    "height": 720,
                    "vcodec": "avc1",
                    "acodec": "none",
                },
                {
                    "format_id": "combined-480",
                    "url": "https://rr1.googlevideo.com/combined-480",
                    "ext": "mp4",
                    "height": 480,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
                {
                    "format_id": "combined-720",
                    "url": "https://rr1.googlevideo.com/combined-720",
                    "ext": "mp4",
                    "height": 720,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
            ],
        }

        self.assertEqual(app._select_direct_mp4(info, 480)["format_id"], "combined-480")
        self.assertEqual(app._select_direct_mp4(info, 720)["format_id"], "combined-720")
        self.assertEqual(app._select_direct_mp4(info, 1080)["format_id"], "combined-720")

    def test_download_api_returns_direct_stream_when_combined_mp4_is_available(self):
        info = {
            "extractor_key": "Youtube",
            "title": "Direct video",
            "formats": [
                {
                    "url": "https://rr1.googlevideo.com/video",
                    "ext": "mp4",
                    "height": 480,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
            ],
        }

        with (
            patch("app._get_cached_video_info", return_value=info),
            patch("app._probe_direct_stream", return_value=True),
            patch(
                "app._register_direct_stream",
                return_value=("direct-token", "direct-video.mp4"),
            ) as register,
            patch("app._get_ffmpeg_path") as get_ffmpeg,
        ):
            response = self.client.post(
                "/api/download",
                json={"url": "https://youtu.be/example", "quality": "480p"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["mode"], "direct")
        self.assertEqual(response.get_json()["url"], "/api/direct-download/direct-token")
        register.assert_called_once()
        get_ffmpeg.assert_not_called()

    def test_download_falls_back_to_background_when_direct_probe_fails(self):
        info = {
            "extractor_key": "Youtube",
            "title": "Fallback video",
            "formats": [
                {
                    "url": "https://rr1.googlevideo.com/video",
                    "ext": "mp4",
                    "height": 480,
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                },
            ],
        }

        class FakeThread:
            def __init__(self, **_kwargs):
                pass

            def start(self):
                pass

        response = None
        job_id = None
        with (
            patch("app._get_cached_video_info", return_value=info),
            patch("app._probe_direct_stream", return_value=False),
            patch("app._get_ffmpeg_path", return_value="test-ffmpeg"),
            patch("app.DOWNLOAD_SLOTS.acquire", return_value=True),
            patch("app.DOWNLOAD_SLOTS.release"),
            patch("app.threading.Thread", FakeThread),
        ):
            response = self.client.post(
                "/api/download",
                json={"url": "https://youtu.be/example", "quality": "480p"},
            )

        self.assertEqual(response.status_code, 202)
        self.assertNotIn("mode", response.get_json())
        job_id = response.get_json()["id"]
        with app.jobs_lock:
            job = app.jobs.pop(job_id)
        app._remove_job_directory(job)

    def test_direct_download_proxies_upstream_chunks_and_releases_slot(self):
        stream_id = "direct-stream-test"

        class FakeUpstream:
            status_code = 206
            headers = {
                "Content-Type": "video/mp4",
                "Content-Length": "5",
                "Content-Range": "bytes 0-4/10",
                "Accept-Ranges": "bytes",
            }

            def iter_content(self, chunk_size):
                self.chunk_size = chunk_size
                return iter([b"video"])

            def close(self):
                self.closed = True

        upstream = FakeUpstream()
        self.assertTrue(app.DOWNLOAD_SLOTS.acquire(blocking=False))
        with app.direct_streams_lock:
            app.direct_streams[stream_id] = {
                "created_at": time.time(),
                "url": "https://rr1.googlevideo.com/video",
                "http_headers": {"User-Agent": "test"},
                "filename": "video.mp4",
                "slot_reserved": True,
            }

        try:
            with patch("app.requests.get", return_value=upstream) as get_upstream:
                response = self.client.get(f"/api/direct-download/{stream_id}")

            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, b"video")
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertEqual(upstream.chunk_size, app.DOWNLOAD_STREAM_BUFFER_SIZE)
            self.assertTrue(upstream.closed)
            self.assertEqual(get_upstream.call_args.kwargs["allow_redirects"], False)
            self.assertTrue(app.DOWNLOAD_SLOTS.acquire(blocking=False))
            app.DOWNLOAD_SLOTS.release()
        finally:
            if app.DOWNLOAD_SLOTS.acquire(blocking=False):
                app.DOWNLOAD_SLOTS.release()

    def test_direct_download_falls_back_when_upstream_request_fails(self):
        stream_id = "direct-stream-fallback-test"
        stream = {
            "created_at": time.time(),
            "url": "https://rr1.googlevideo.com/video",
            "http_headers": {},
            "filename": "video.mp4",
            "quality": "480p",
            "fast": False,
            "source_url": "https://youtu.be/example",
            "slot_reserved": True,
        }
        self.assertTrue(app.DOWNLOAD_SLOTS.acquire(blocking=False))
        with app.direct_streams_lock:
            app.direct_streams[stream_id] = stream

        try:
            with (
                patch("app.requests.get", side_effect=app.requests.ConnectionError("network down")),
                patch("app._fallback_direct_stream", return_value=app.Response("fallback")) as fallback,
            ):
                response = self.client.get(f"/api/direct-download/{stream_id}")

            self.assertEqual(response.get_data(as_text=True), "fallback")
            fallback.assert_called_once_with(stream)
        finally:
            app.DOWNLOAD_SLOTS.release()

    def test_info_uses_render_cookie_file_when_available(self):
        options_seen = {}

        class FakeExtractor:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                return {
                    "formats": [
                        {"height": 720, "vcodec": "avc1", "acodec": "mp4a"},
                    ]
                }

        with (
            patch("app.os.path.exists", side_effect=lambda path: path == "/etc/secrets/cookies.txt"),
            patch("app.shutil.copyfile") as copyfile,
            patch("app.shutil.which", return_value="/usr/bin/node"),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
        ):
            app._extract_video_info("https://youtu.be/example")

        copyfile.assert_called_once_with("/etc/secrets/cookies.txt", "/tmp/cookies.txt")
        self.assertEqual(options_seen["cookiefile"], "/tmp/cookies.txt")
        self.assertNotIn("ignore_no_formats_error", options_seen)
        self.assertNotIn("no_warnings", options_seen)
        self.assertFalse(options_seen["extract_flat"])
        self.assertEqual(options_seen["js_runtimes"], {"node": {"path": "/usr/bin/node"}})
        self.assertEqual(options_seen["remote_components"], ["ejs:github"])

    def test_info_does_not_copy_cookie_again_when_tmp_copy_exists(self):
        options_seen = {}

        class FakeExtractor:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                return {
                    "formats": [
                        {"height": 720, "vcodec": "avc1", "acodec": "mp4a"},
                    ]
                }

        with (
            patch("app.os.path.exists", return_value=True),
            patch("app.shutil.copyfile") as copyfile,
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
        ):
            app._extract_video_info("https://youtu.be/example")

        copyfile.assert_not_called()
        self.assertEqual(options_seen["cookiefile"], "/tmp/cookies.txt")

    def test_info_retries_without_cookies_when_cookie_session_has_no_streams(self):
        extractor_options = []

        class FakeExtractor:
            def __init__(self, options):
                self.options = options.copy()
                extractor_options.append(self.options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                if "cookiefile" in self.options:
                    return {"formats": [{"vcodec": "none", "acodec": "none"}]}
                return {
                    "formats": [
                        {"height": 720, "vcodec": "avc1", "acodec": "mp4a"},
                    ]
                }

        with (
            patch("app.os.path.exists", side_effect=lambda path: path == "/etc/secrets/cookies.txt"),
            patch("app.shutil.copyfile"),
            patch("app.shutil.which", return_value=None),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
        ):
            info = app._extract_video_info("https://youtu.be/example")

        self.assertEqual(len(extractor_options), 2)
        self.assertEqual(extractor_options[0]["cookiefile"], "/tmp/cookies.txt")
        self.assertNotIn("cookiefile", extractor_options[1])
        self.assertTrue(app._quality_options(info)[2]["available"])

    def test_info_does_not_retry_without_cookies_after_youtube_bot_check(self):
        extractor_options = []

        class FakeExtractor:
            def __init__(self, options):
                self.options = options.copy()
                extractor_options.append(self.options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download=False):
                raise DownloadError("Sign in to confirm you're not a bot")

        with (
            patch("app.os.path.exists", side_effect=lambda path: path == "/etc/secrets/cookies.txt"),
            patch("app.shutil.copyfile"),
            patch("app.shutil.which", return_value=None),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
        ):
            with self.assertRaises(DownloadError):
                app._extract_video_info("https://youtu.be/example")

        self.assertEqual(len(extractor_options), 1)
        self.assertIn("cookiefile", extractor_options[0])

    def test_info_works_without_render_cookie_file(self):
        options_seen = {}

        class FakeExtractor:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def extract_info(self, _url, download):
                return {}

        with (
            patch("app.os.path.exists", return_value=False),
            patch("app.shutil.which", return_value=None),
            patch("app.yt_dlp.YoutubeDL", FakeExtractor),
        ):
            app._extract_video_info("https://youtu.be/example")

        self.assertNotIn("cookiefile", options_seen)
        self.assertNotIn("js_runtimes", options_seen)
        self.assertNotIn("remote_components", options_seen)

    def test_get_ffmpeg_path_prefers_system_ffmpeg(self):
        with (
            patch("app.shutil.which", return_value="system-ffmpeg"),
            patch("app.imageio_ffmpeg.get_ffmpeg_exe") as get_bundled_ffmpeg,
        ):
            self.assertEqual(app._get_ffmpeg_path(), "system-ffmpeg")

        get_bundled_ffmpeg.assert_not_called()

    def test_get_ffmpeg_path_falls_back_to_imageio_ffmpeg(self):
        with (
            patch("app.shutil.which", return_value=None),
            patch("app.imageio_ffmpeg.get_ffmpeg_exe", return_value="bundled-ffmpeg"),
        ):
            self.assertEqual(app._get_ffmpeg_path(), "bundled-ffmpeg")

    @patch("app._extract_video_info", side_effect=DownloadError("Unsupported URL"))
    def test_unsupported_site_has_a_friendly_error(self, _extract_info):
        started = self.client.post("/api/info", json={"url": "https://example.org/video"})
        self.assertEqual(started.status_code, 202)
        response = self.wait_for_info_result(started.get_json()["id"])
        self.assertEqual(response.get_json()["status"], "error")
        self.assertIn("isn’t supported", response.get_json()["error"])

    def test_cancel_endpoint_signals_an_active_job(self):
        job_id = "cancel-test"
        cancel_event = threading.Event()
        with app.jobs_lock:
            app.jobs[job_id] = {"status": "downloading", "cancel_event": cancel_event}
        try:
            response = self.client.post(f"/api/download/{job_id}/cancel")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.get_json()["status"], "cancelling")
            self.assertTrue(cancel_event.is_set())
        finally:
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_cancelled_worker_stops_and_removes_partial_files(self):
        job_id = "cancel-worker-test"
        directory = tempfile.mkdtemp(prefix="stillframe-cancel-test-")
        cancel_event = threading.Event()
        cancel_event.set()
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "cancelling",
                "directory": directory,
                "cancel_event": cancel_event,
            }

        class FakeDownloader:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                self.options["progress_hooks"][0]({"status": "downloading"})

        try:
            with patch("app.yt_dlp.YoutubeDL", FakeDownloader), patch("app.DOWNLOAD_SLOTS.release"):
                app._run_download(job_id, "https://example.org/video", "480p")

            with app.jobs_lock:
                self.assertEqual(app.jobs[job_id]["status"], "cancelled")
            self.assertFalse(Path(directory).exists())
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_fast_download_caps_resolution_and_enables_parallel_fragments(self):
        job_id = "fast-download-test"
        directory = tempfile.mkdtemp(prefix="stillframe-fast-test-")
        options_seen = {}
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "queued",
                "directory": directory,
                "cancel_event": threading.Event(),
            }

        class FakeDownloader:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                (Path(directory) / "fast.mp4").write_bytes(b"video")

        try:
            with (
                patch("app.os.path.exists", side_effect=lambda path: path == "/etc/secrets/cookies.txt"),
                patch("app.shutil.copyfile"),
                patch("app.shutil.which", return_value="/usr/bin/node"),
                patch("app.yt_dlp.YoutubeDL", FakeDownloader),
                patch("app.DOWNLOAD_SLOTS.release"),
            ):
                app._run_download(
                    job_id,
                    "https://example.org/video",
                    "2160p",
                    fast=True,
                    ffmpeg_path="test-ffmpeg",
                )

            self.assertEqual(options_seen["cookiefile"], "/tmp/cookies.txt")
            self.assertEqual(options_seen["ffmpeg_location"], "test-ffmpeg")
            self.assertEqual(
                options_seen["format"],
                "best[height<=480][ext=mp4]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
            )
            self.assertEqual(options_seen["js_runtimes"], {"node": {"path": "/usr/bin/node"}})
            self.assertEqual(options_seen["remote_components"], ["ejs:github"])
            self.assertEqual(options_seen["buffersize"], 1024 * 256)
            self.assertEqual(options_seen["http_chunk_size"], 10485760)
            self.assertEqual(options_seen["concurrent_fragment_downloads"], 16)
            self.assertEqual(options_seen["retries"], 3)
            with app.jobs_lock:
                self.assertEqual(app.jobs[job_id]["status"], "completed")
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_high_resolution_download_keeps_adaptive_stream_format_first(self):
        job_id = "high-resolution-format-test"
        directory = tempfile.mkdtemp(prefix="stillframe-high-resolution-test-")
        options_seen = {}
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "queued",
                "directory": directory,
                "cancel_event": threading.Event(),
            }

        class FakeDownloader:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                (Path(directory) / "video.mp4").write_bytes(b"video")

        try:
            with patch("app.yt_dlp.YoutubeDL", FakeDownloader), patch("app.DOWNLOAD_SLOTS.release"):
                app._run_download(
                    job_id,
                    "https://example.org/video",
                    "1080p",
                    ffmpeg_path="test-ffmpeg",
                )

            self.assertEqual(
                options_seen["format"],
                "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            )
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_mp3_download_extracts_audio(self):
        job_id = "mp3-download-test"
        directory = tempfile.mkdtemp(prefix="stillframe-mp3-test-")
        options_seen = {}
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "queued",
                "directory": directory,
                "cancel_event": threading.Event(),
            }

        class FakeDownloader:
            def __init__(self, options):
                options_seen.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                (Path(directory) / "song.mp3").write_bytes(b"audio")

        try:
            with patch("app.yt_dlp.YoutubeDL", FakeDownloader), patch("app.DOWNLOAD_SLOTS.release"):
                app._run_download(job_id, "https://example.org/video", "mp3")

            self.assertEqual(options_seen["format"], "bestaudio/best")
            self.assertEqual(
                options_seen["postprocessors"],
                [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
            )
            with app.jobs_lock:
                self.assertEqual(app.jobs[job_id]["status"], "completed")
                self.assertEqual(app.jobs[job_id]["filename"], "song.mp3")
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_download_retries_without_cookies_after_format_selection_error(self):
        job_id = "cookie-format-fallback-test"
        directory = tempfile.mkdtemp(prefix="stillframe-cookie-fallback-test-")
        cookie_options = []
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "queued",
                "directory": directory,
                "cancel_event": threading.Event(),
            }

        class FakeDownloader:
            def __init__(self, options):
                self.options = options.copy()
                cookie_options.append("cookiefile" in self.options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                if "cookiefile" in self.options:
                    raise DownloadError("Requested format is not available")
                (Path(directory) / "video.mp4").write_bytes(b"video")

        try:
            with (
                patch("app.os.path.exists", side_effect=lambda path: path == "/etc/secrets/cookies.txt"),
                patch("app.shutil.copyfile"),
                patch("app.shutil.which", return_value=None),
                patch("app.yt_dlp.YoutubeDL", FakeDownloader),
                patch("app.DOWNLOAD_SLOTS.release"),
            ):
                app._run_download(
                    job_id,
                    "https://youtu.be/example",
                    "480p",
                    ffmpeg_path="test-ffmpeg",
                )

            self.assertEqual(cookie_options, [True, False])
            with app.jobs_lock:
                self.assertEqual(app.jobs[job_id]["status"], "completed")
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_fast_download_rejects_mp3(self):
        response = self.client.post(
            "/api/download",
            json={"url": "https://youtu.be/example", "quality": "mp3", "fast": True},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("MP4 video only", response.get_json()["error"])

    def test_download_reports_missing_ffmpeg_when_no_path_is_available(self):
        with patch("app._get_ffmpeg_path", return_value=None):
            response = self.client.post(
                "/api/download",
                json={"url": "https://youtu.be/example", "quality": "480p"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("FFmpeg is required", response.get_json()["error"])

    def test_progress_does_not_drop_when_a_second_stream_starts(self):
        job_id = "monotonic-progress-test"
        directory = tempfile.mkdtemp(prefix="stillframe-progress-test-")
        progress_values = []
        options_seen = {}
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "queued",
                "directory": directory,
                "cancel_event": threading.Event(),
            }

        class FakeDownloader:
            def __init__(self, options):
                options_seen.update(options)
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                hook = self.options["progress_hooks"][0]
                hook({"status": "downloading", "filename": "video", "downloaded_bytes": 100, "total_bytes": 100})
                hook({"status": "finished", "filename": "video"})
                hook({"status": "downloading", "filename": "audio", "downloaded_bytes": 0, "total_bytes": 100})
                hook({"status": "downloading", "filename": "audio", "downloaded_bytes": 100, "total_bytes": 100})
                (Path(directory) / "combined.mp4").write_bytes(b"video")

        update_progress = app._update_progress

        def record_progress(current_job_id, **values):
            if values.get("status") == "downloading" and values.get("progress") is not None:
                progress_values.append(values["progress"])
            update_progress(current_job_id, **values)

        try:
            with (
                patch("app.yt_dlp.YoutubeDL", FakeDownloader),
                patch("app._update_progress", side_effect=record_progress),
                patch("app.DOWNLOAD_SLOTS.release"),
            ):
                app._run_download(job_id, "https://example.org/video", "480p")

            self.assertGreaterEqual(len(progress_values), 3)
            self.assertEqual(progress_values, sorted(progress_values))
            self.assertEqual(
                options_seen["format"],
                "best[height<=480][ext=mp4]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
            )
            self.assertEqual(options_seen["concurrent_fragment_downloads"], 16)
            self.assertEqual(options_seen["retries"], 3)
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_cancellation_wins_if_ytdlp_fails_before_reporting_progress(self):
        job_id = "cancel-before-progress-test"
        directory = tempfile.mkdtemp(prefix="stillframe-cancel-test-")
        cancel_event = threading.Event()
        cancel_event.set()
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "cancelling",
                "directory": directory,
                "cancel_event": cancel_event,
            }

        class FakeDownloader:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def download(self, _urls):
                raise DownloadError("Requested format is not available")

        try:
            with patch("app.yt_dlp.YoutubeDL", FakeDownloader), patch("app.DOWNLOAD_SLOTS.release"):
                app._run_download(job_id, "https://example.org/video", "480p")

            with app.jobs_lock:
                self.assertEqual(app.jobs[job_id]["status"], "cancelled")
            self.assertFalse(Path(directory).exists())
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)

    def test_completed_file_is_removed_when_response_closes(self):
        job_id = "download-cleanup-test"
        directory = tempfile.mkdtemp(prefix="stillframe-file-test-")
        filepath = Path(directory) / "finished.mp4"
        filepath.write_bytes(b"video")
        with app.jobs_lock:
            app.jobs[job_id] = {
                "status": "completed",
                "created_at": time.time(),
                "directory": directory,
                "filepath": str(filepath),
                "filename": filepath.name,
            }

        try:
            with (
                patch("app._remove_job_directory", wraps=app._remove_job_directory) as cleanup,
                patch("app.wrap_file", wraps=app.wrap_file) as wrap_stream,
            ):
                response = self.client.get(f"/api/download/{job_id}/file")
                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertIn(filepath.name, response.headers["Content-Disposition"])
                self.assertEqual(
                    wrap_stream.call_args.kwargs["buffer_size"],
                    app.DOWNLOAD_STREAM_BUFFER_SIZE,
                )
                response.close()
                cleanup.assert_called_once()
            self.assertFalse(Path(directory).exists())
        finally:
            shutil.rmtree(directory, ignore_errors=True)
            with app.jobs_lock:
                app.jobs.pop(job_id, None)


if __name__ == "__main__":
    unittest.main()
