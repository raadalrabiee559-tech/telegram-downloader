# -*- coding: utf-8 -*-
"""Unit & integration tests for the hardened telegram-downloader bot."""
import base64
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import HTTPServer
from unittest import mock

# Ensure project root is importable
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Stub optional runtime dependencies when running tests in lightweight environments
if "telebot" not in sys.modules:
    telebot_mod = types.ModuleType("telebot")
    telebot_mod.apihelper = mock.MagicMock()
    telebot_mod.types = mock.MagicMock()
    telebot_mod.TeleBot = mock.MagicMock()
    sys.modules["telebot"] = telebot_mod

if "yt_dlp" not in sys.modules:
    yt_dlp_mod = types.ModuleType("yt_dlp")
    yt_dlp_mod.YoutubeDL = mock.MagicMock()
    yt_dlp_mod.version = types.SimpleNamespace(__version__="2025.1.15-stub")
    sys.modules["yt_dlp"] = yt_dlp_mod

import bot  # noqa: E402


class TestSSRFAndURLValidation(unittest.TestCase):
    def test_blocks_private_loopback_metadata_and_non_http(self):
        blocked = [
            "http://127.0.0.1/admin",
            "http://127.0.0.1:8080/health",
            "http://[::1]/secret",
            "http://localhost:8080/metrics",
            "http://localhost.localdomain/test",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/router",
            "http://172.16.0.5/private",
            "http://service.internal/api",
            "http://printer.local/status",
            "file:///etc/passwd",
            "ftp://example.com/video.mp4",
            "http://user:pass@example.com/video",
            "https://intranet/video",
        ]
        for url in blocked:
            with self.subTest(url=url):
                self.assertFalse(bot.is_safe_public_url(url, resolve_dns=False))

    def test_allows_public_http_and_https_urls(self):
        allowed = [
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.tiktok.com/@user/video/123456789",
            "http://1.1.1.1/video.mp4",
            "https://vimeo.com/123456",
        ]
        for url in allowed:
            with self.subTest(url=url):
                self.assertTrue(bot.is_safe_public_url(url, resolve_dns=False))

    def test_dns_resolution_rejects_private_ip_targets(self):
        fake_addrinfo = [(2, 1, 6, "", ("10.20.30.40", 443))]
        with mock.patch("bot.socket.getaddrinfo", return_value=fake_addrinfo):
            self.assertFalse(bot.is_safe_public_url("https://rebind.example.com/vid", resolve_dns=True))

    def test_dns_resolution_allows_global_ip_targets(self):
        fake_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("bot.socket.getaddrinfo", return_value=fake_addrinfo):
            self.assertTrue(bot.is_safe_public_url("https://example.com/vid", resolve_dns=True))

    def test_extract_all_media_urls_filters_and_prefers_media_domains(self):
        text = (
            "شاهد هذا http://127.0.0.1/secret و "
            "https://www.tiktok.com/download و "
            "https://tiktoklite.example.com/app و "
            "https://other.example.com/?ref=youtube.com و "
            "https://www.youtube.com/watch?v=abc123! "
            "https://www.youtube.com/watch?v=abc123"
        )
        urls = bot.extract_all_media_urls(text, resolve_dns=False)
        self.assertEqual(urls, ["https://www.youtube.com/watch?v=abc123"])

    def test_extract_all_media_urls_fallback_and_www_prefix(self):
        text = "جرب www.example.org/watch/42، أو http://169.254.169.254/latest"
        urls = bot.extract_all_media_urls(text, resolve_dns=False)
        self.assertEqual(urls, ["https://www.example.org/watch/42"])


class TestDownloadOptionsAndErrorClassifier(unittest.TestCase):
    def test_build_download_opts_quality_caps_and_guards(self):
        for choice, expected_token in [
            ("1080", "height<=1080"),
            ("720", "height<=720"),
            ("480", "height<=480"),
        ]:
            opts = bot.build_download_opts("https://www.youtube.com/watch?v=abc", choice, "pref_1")
            self.assertIn(expected_token, opts["format"])
            self.assertEqual(opts["merge_output_format"], "mp4")
            self.assertEqual(opts["max_filesize"], bot.MAX_DOWNLOAD_BYTES)
            self.assertIs(opts["match_filter"], bot._reject_live_filter)

    def test_build_download_opts_mp3_postprocessor(self):
        opts = bot.build_download_opts("https://www.youtube.com/watch?v=abc", "mp3", "pref_mp3")
        self.assertEqual(opts["format"], "bestaudio/best")
        self.assertEqual(opts["postprocessors"][0]["key"], "FFmpegExtractAudio")
        self.assertEqual(opts["postprocessors"][0]["preferredcodec"], "mp3")

    def test_live_stream_filter_rejects_live_only(self):
        self.assertIsNotNone(bot._reject_live_filter({"is_live": True}, incomplete=False))
        self.assertIsNone(bot._reject_live_filter({"is_live": False}, incomplete=False))

    def test_classify_yt_error_arabic_messages(self):
        self.assertIn("غير مدعوم" if False else "مدعوم", bot.classify_yt_error(Exception("Unsupported URL: https://x")))
        self.assertIn("خاص", bot.classify_yt_error(Exception("Sign in to confirm your age / private video")))
        self.assertIn("يتجاوز الحد", bot.classify_yt_error(Exception("File is larger than max-filesize")))
        self.assertIn("البث المباشر", bot.classify_yt_error(Exception("is_live rejected")))
        self.assertIn("جغرافياً", bot.classify_yt_error(Exception("Video is not available in your country (geo)")))


class TestTTLCacheAndRateLimit(unittest.TestCase):
    def test_ttl_cache_eviction_and_expiration(self):
        cache = bot.TTLCache(max_size=2, ttl_sec=0.15)
        cache.set("a", {"v": 1})
        cache.set("b", {"v": 2})
        cache.set("c", {"v": 3})  # evicts "a"
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.get("b"), {"v": 2})
        self.assertEqual(cache.get("c"), {"v": 3})
        time.sleep(0.2)
        self.assertIsNone(cache.get("b"))
        self.assertEqual(len(cache), 0)

    def test_rate_limit_blocks_rapid_requests_and_exempts_admins(self):
        with mock.patch.object(bot, "ADMIN_IDS", {999}), mock.patch.object(bot, "USER_COOLDOWN_SEC", 0.5):
            bot.USER_LAST_REQ.clear()
            self.assertTrue(bot.check_rate_limit(101))
            self.assertFalse(bot.check_rate_limit(101))
            # Admins bypass cooldown
            self.assertTrue(bot.check_rate_limit(999))
            self.assertTrue(bot.check_rate_limit(999))


class TestSQLiteWALCache(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tg_bot_db_")
        self.db_path = os.path.join(self.tmpdir, "test_cache.db")
        bot.init_db(self.db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_save_get_and_multithreaded_writes(self):
        errors = []

        def worker(idx: int):
            try:
                for j in range(10):
                    url = f"https://example.com/v/{idx}_{j}"
                    bot.save_to_cache(url, "720", f"fid_{idx}_{j}", f"Title {idx}-{j}", "video", path=self.db_path)
                    row = bot.get_cached_file(url, "720", path=self.db_path)
                    if row != (f"fid_{idx}_{j}", f"Title {idx}-{j}", "video"):
                        errors.append(f"Mismatch for {url}: {row}")
            except Exception as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])


class TestCookiesCleanupAndHealth(unittest.TestCase):
    def test_resolve_cookie_file_from_b64_env(self):
        sample = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tTEST\t1\n"
        encoded = base64.b64encode(sample).decode("ascii")
        with mock.patch.dict(os.environ, {"COOKIES_B64": encoded}, clear=False):
            path = bot.resolve_cookie_file()
            self.assertIsNotNone(path)
            self.assertTrue(os.path.exists(path))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), sample)
            mode = os.stat(path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            os.remove(path)

    def test_cleanup_prefix_files_removes_all_artifacts(self):
        tmpdir = tempfile.mkdtemp(prefix="tg_bot_clean_")
        try:
            with mock.patch.object(bot, "DOWNLOAD_DIR", tmpdir):
                prefix = "chat1_req9_12345"
                targets = [
                    f"{prefix}.mp4",
                    f"{prefix}.mp4.part",
                    f"{prefix}.f140.m4a",
                    f"part_001_{prefix}.mp4",
                    f"part_002_{prefix}.mp4",
                ]
                unrelated = "other_video.mp4"
                for name in targets + [unrelated]:
                    with open(os.path.join(tmpdir, name), "wb") as fh:
                        fh.write(b"data")

                removed = bot.cleanup_prefix_files(prefix)
                self.assertEqual(removed, len(targets))
                self.assertEqual(os.listdir(tmpdir), [unrelated])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_health_handler_returns_privacy_safe_json(self):
        server = HTTPServer(("127.0.0.1", 0), bot.HealthHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.object(bot, "BOT_READY", True):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                conn.close()
            self.assertEqual(resp.status, 200)
            payload = json.loads(body)
            self.assertEqual(payload, {"status": "ok", "bot_ready": True})
        finally:
            server.shutdown()
            server.server_close()


class TestFFmpegProbeAndSmartSplitting(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_probe_and_split_media_into_safe_chunks(self):
        tmpdir = tempfile.mkdtemp(prefix="tg_bot_ffmpeg_")
        try:
            sample_mp4 = os.path.join(tmpdir, "sample_12s.mp4")
            # Generate a 12-second synthetic test video with keyframes every 1s
            res = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24:duration=12",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                    "-c:v", "libx264", "-g", "24", "-b:v", "300k",
                    "-c:a", "aac", "-b:a", "64k",
                    sample_mp4,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, f"ffmpeg failed: {res.stderr}")

            w, h, dur = bot.probe_media_meta(sample_mp4)
            self.assertEqual((w, h), (320, 240))
            self.assertIsNotNone(dur)
            self.assertGreaterEqual(dur, 11)

            total_size = os.path.getsize(sample_mp4)
            # Force splitting into chunks smaller than ~45% of total size
            max_bytes = max(32 * 1024, int(total_size * 0.45))

            with mock.patch.object(bot, "DOWNLOAD_DIR", tmpdir):
                chunks = bot.split_media_into_safe_chunks(
                    sample_mp4, total_duration=float(dur), file_prefix="split_test", max_bytes=max_bytes
                )
                self.assertGreaterEqual(len(chunks), 2)
                for chunk_path, chunk_dur in chunks:
                    self.assertTrue(os.path.exists(chunk_path))
                    self.assertGreater(chunk_dur, 0)
                    self.assertLessEqual(os.path.getsize(chunk_path), max_bytes)

                removed = bot.cleanup_prefix_files("split_test")
                self.assertEqual(removed, len(chunks))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
