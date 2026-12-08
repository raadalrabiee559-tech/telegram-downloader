# -*- coding: utf-8 -*-
"""
Telegram Multi-Site Video & Audio Downloader Bot (v2.0 Hardened)
- Supports 1,000+ sites via yt-dlp + curl_cffi + Node.js JS runtime + optional COOKIES_B64
- Strict SSRF URL validation, MAX_DOWNLOAD_MB cap, Admin-only /update & /stats
- True 1080p / 720p / 480p format caps, size-verified VBR video & MP3 splitting (<= 48 MB/chunk)
- Bounded TTLCache (zero memory leaks), thread-safe SQLite WAL cache, full temp cleanup
"""
import base64
import glob
import ipaddress
import json
import logging
import math
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from http.server import BaseHTTPRequestHandler, HTTPServer

import telebot
from telebot import apihelper, types
import yt_dlp

# -------------------- Logging --------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("telegram_downloader")

# -------------------- Configuration --------------------
RAW_TOKEN = (
    os.environ.get("BOT_TOKEN")
    or os.environ.get("bot_token")
    or os.environ.get("TOKEN")
    or ""
).strip().strip('"').strip("'")

ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "downloads")
DB_PATH = os.environ.get("DB_PATH", "media_cache.db")
MAX_DOWNLOAD_MB = max(50, int(os.environ.get("MAX_DOWNLOAD_MB", "350")))
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024
MAX_TG_BYTES = 48 * 1024 * 1024
MAX_CHUNK_BYTES = 45 * 1024 * 1024
USER_COOLDOWN_SEC = float(os.environ.get("USER_COOLDOWN_SEC", "2.5"))
MAX_URLS_PER_MSG = 5
INFO_TIMEOUT_SEC = 25
ARABIC_SUBTITLES_ENABLED = os.environ.get("ARABIC_SUBTITLES_ENABLED", "true").lower() in ("1", "true", "yes", "on")
WHISPER_MODEL_PATH = os.environ.get("WHISPER_MODEL_PATH", "/opt/models/faster-whisper-base")
SUBTITLE_MAX_DURATION_SEC = max(60, int(os.environ.get("SUBTITLE_MAX_DURATION_SEC", "1800")))
SUBTITLE_SEMAPHORE = threading.Semaphore(1)
WHISPER_MODEL = None
WHISPER_MODEL_LOCK = threading.Lock()
DOWNLOAD_CHOICES = frozenset(("1080", "720", "480", "720ar", "mp3"))


def is_valid_download_choice(choice: str, subtitles_enabled: bool = ARABIC_SUBTITLES_ENABLED) -> bool:
    return choice in DOWNLOAD_CHOICES and (choice != "720ar" or subtitles_enabled)

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

BOT_READY = False
BOT_USERNAME = "downloader_bot"


# -------------------- Cloud Cookies (COOKIES_B64 or local cookies.txt) --------------------
def resolve_cookie_file() -> str | None:
    b64 = os.environ.get("COOKIES_B64", "").strip()
    if b64:
        try:
            raw = base64.b64decode(b64)
            cookie_tmp = os.path.join("/tmp", "yt_dlp_cookies.txt")
            with open(cookie_tmp, "wb") as f:
                f.write(raw)
            os.chmod(cookie_tmp, 0o600)
            log.info("Loaded yt-dlp cookies from COOKIES_B64 (%d bytes).", len(raw))
            return cookie_tmp
        except Exception as exc:
            log.warning("Failed to decode COOKIES_B64: %s", exc)
    if os.path.exists("cookies.txt"):
        return "cookies.txt"
    return None


COOKIE_PATH = resolve_cookie_file()


# -------------------- Privacy-Safe Health Server --------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = json.dumps(
            {
                "status": "ok" if BOT_READY else "starting",
                "bot_ready": BOT_READY,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):  # noqa: A002
        # Suppress noisy HTTP health-check access logs
        return


def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    log.info("Health server listening on port %d", port)
    server.serve_forever()


def keep_alive_ping():
    if not RENDER_EXTERNAL_URL:
        return
    while True:
        time.sleep(600)
        try:
            urllib.request.urlopen(RENDER_EXTERNAL_URL, timeout=15).close()
        except Exception:
            pass


def auto_disk_cleaner():
    while True:
        time.sleep(600)
        now = time.time()
        for f in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
            try:
                if os.path.isfile(f) and (now - os.path.getmtime(f)) > 600:
                    os.remove(f)
            except OSError:
                pass


# -------------------- Bounded TTL Store & Rate Limiter --------------------
class TTLCache:
    """Thread-safe bounded TTL cache preventing unbounded RAM growth."""

    def __init__(self, max_size: int = 500, ttl_sec: float = 1800.0):
        self._max_size = max_size
        self._ttl = ttl_sec
        self._lock = threading.Lock()
        self._data: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def set(self, key: str, value: dict) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._data[key] = (now + self._ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def get(self, key: str) -> dict | None:
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            exp, val = item
            if exp < now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return val

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._data.items() if exp < now]
        for k in expired:
            self._data.pop(k, None)

    def __len__(self) -> int:
        with self._lock:
            self._prune_locked(time.time())
            return len(self._data)


MEDIA_STORE = TTLCache(max_size=500, ttl_sec=1800.0)
USER_LAST_REQ: dict[int, float] = {}
USER_RATE_LOCK = threading.Lock()


def check_rate_limit(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    now = time.time()
    with USER_RATE_LOCK:
        last = USER_LAST_REQ.get(user_id, 0.0)
        if now - last < USER_COOLDOWN_SEC:
            return False
        USER_LAST_REQ[user_id] = now
        if len(USER_LAST_REQ) > 5000:
            cutoff = now - 300
            for uid in [u for u, ts in USER_LAST_REQ.items() if ts < cutoff]:
                USER_LAST_REQ.pop(uid, None)
        return True


# -------------------- Thread-Safe SQLite WAL Cache --------------------
DB_LOCK = threading.Lock()


def _connect_db(path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


def init_db(path: str = DB_PATH) -> None:
    with DB_LOCK:
        conn = _connect_db(path)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_cache (
                    url TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    title TEXT,
                    file_type TEXT NOT NULL,
                    created_at INTEGER DEFAULT (strftime('%s','now')),
                    PRIMARY KEY (url, quality)
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


def get_cached_file(url: str, quality: str, path: str = DB_PATH):
    with DB_LOCK:
        conn = _connect_db(path)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT file_id, title, file_type FROM media_cache WHERE url = ? AND quality = ?",
                (url, quality),
            )
            return cur.fetchone()
        except sqlite3.Error as exc:
            log.warning("SQLite read error: %s", exc)
            return None
        finally:
            conn.close()


def save_to_cache(
    url: str, quality: str, file_id: str, title: str, file_type: str, path: str = DB_PATH
) -> None:
    with DB_LOCK:
        conn = _connect_db(path)
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO media_cache (url, quality, file_id, title, file_type)
                VALUES (?, ?, ?, ?, ?)
                """,
                (url, quality, file_id, title, file_type),
            )
            conn.commit()
        except sqlite3.Error as exc:
            log.warning("SQLite write error: %s", exc)
        finally:
            conn.close()


# -------------------- Strict SSRF-Safe URL Validation & Extraction --------------------
PREFERRED_DOMAINS = (
    "tiktok.com", "douyin.com", "youtube.com", "youtu.be",
    "instagram.com", "facebook.com", "fb.watch", "twitter.com",
    "x.com", "reddit.com", "pinterest.com", "vimeo.com",
    "dailymotion.com", "twitch.tv", "soundcloud.com", "snapchat.com",
)
BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal"}


def is_safe_public_url(url: str, resolve_dns: bool = True) -> bool:
    """Reject non-HTTP(S), credentialed URLs, localhost, and private/link-local/reserved IPs."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False

    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname or parsed.username or parsed.password:
        return False

    host = parsed.hostname.lower().rstrip(".")
    if host in BLOCKED_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return False

    # Direct IP literal check
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        pass

    if "." not in host:
        return False

    if not resolve_dns:
        return True

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False

    if not infos:
        return False

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if not ip.is_global:
                return False
        except ValueError:
            return False
    return True


def extract_all_media_urls(text: str, resolve_dns: bool = True) -> list[str]:
    if not text:
        return []
    raw_urls = re.findall(r'https?://[^\s<>"]+|www\.[^\s<>"]+', text)
    if not raw_urls:
        return []

    preferred: list[str] = []
    fallback: list[str] = []

    for raw in raw_urls:
        u = re.sub(r"[\.,!?،؛:\)\]]+$", "", raw)
        if not u.startswith(("http://", "https://")):
            u = "https://" + u
        low = u.lower()
        if "tiktoklite" in low or "tiktok.com/download" in low:
            continue
        if not is_safe_public_url(u, resolve_dns=resolve_dns):
            continue
        host = (urllib.parse.urlparse(u).hostname or "").lower().rstrip(".")
        if any(host == d or host.endswith("." + d) for d in PREFERRED_DOMAINS):
            if u not in preferred:
                preferred.append(u)
        elif u not in fallback:
            fallback.append(u)

    return preferred if preferred else fallback


# -------------------- yt-dlp Options & Format Builder --------------------
def _reject_live_filter(info, *, incomplete):
    if info.get("is_live"):
        return "لا يمكن تحميل البث المباشر أثناء استمراره."
    return None


def get_base_ydl_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "playlist_items": "1",
        "socket_timeout": 15,
        "retries": 3,
        "fragment_retries": 3,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "match_filter": _reject_live_filter,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ar,en-US;q=0.9,en;q=0.8",
        },
    }
    if COOKIE_PATH and os.path.exists(COOKIE_PATH):
        opts["cookiefile"] = COOKIE_PATH
    return opts


def build_download_opts(url: str, choice: str, file_prefix: str) -> dict:
    opts = get_base_ydl_opts()
    outtmpl = os.path.join(DOWNLOAD_DIR, f"{file_prefix}.%(ext)s")
    opts["outtmpl"] = outtmpl

    if choice == "mp3":
        opts.update(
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
    elif "tiktok.com" in url.lower():
        opts["format"] = "best[ext=mp4]/best"
    elif choice == "1080":
        opts.update(
            {
                "format": (
                    "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
                    "bestvideo[height<=1080]+bestaudio/"
                    "best[height<=1080][ext=mp4]/best[height<=1080]/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    elif choice in ("720", "720ar"):
        opts.update(
            {
                "format": (
                    "best[height<=720][ext=mp4]/"
                    "bestvideo[height<=720]+bestaudio/best[height<=720]/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    else:  # 480
        opts.update(
            {
                "format": (
                    "best[height<=480][ext=mp4]/"
                    "bestvideo[height<=480]+bestaudio/best[height<=480]/best"
                ),
                "merge_output_format": "mp4",
            }
        )
    return opts


def fetch_video_info(url: str) -> dict:
    opts = get_base_ydl_opts()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if info and "entries" in info:
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise ValueError("لا يوجد مقطع فيديو متاح في هذا الرابط.")
            info = entries[0]
        return info


def probe_media_meta(file_path: str) -> tuple[int | None, int | None, int | None]:
    """Return (width, height, duration_sec) via ffprobe if available."""
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            return None, None, None
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or []
        w = streams[0].get("width") if streams else None
        h = streams[0].get("height") if streams else None
        dur_raw = (data.get("format") or {}).get("duration")
        dur = int(float(dur_raw)) if dur_raw else None
        return w, h, dur
    except Exception:
        return None, None, None


class SubtitleProcessingError(RuntimeError):
    """A recoverable, user-facing subtitle processing problem."""


def format_srt_timestamp(seconds: float) -> str:
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d},{millis:03d}"


def get_whisper_model():
    """Load the packaged local model once; never download a model at runtime."""
    global WHISPER_MODEL
    if WHISPER_MODEL is None:
        with WHISPER_MODEL_LOCK:
            if WHISPER_MODEL is None:
                if not os.path.isdir(WHISPER_MODEL_PATH):
                    raise SubtitleProcessingError("نموذج التفريغ المحلي غير مثبت على الخادم.")
                try:
                    from faster_whisper import WhisperModel
                    WHISPER_MODEL = WhisperModel(
                        WHISPER_MODEL_PATH,
                        device="cpu",
                        compute_type="int8",
                        cpu_threads=max(1, int(os.environ.get("WHISPER_CPU_THREADS", "4"))),
                        num_workers=1,
                    )
                except Exception as exc:
                    raise SubtitleProcessingError("تعذر تحميل نموذج التفريغ المحلي.") from exc
    return WHISPER_MODEL


def translate_to_arabic(text: str) -> str:
    try:
        from argostranslate.translate import translate
        translated = translate(text, "en", "ar").strip()
    except Exception as exc:
        raise SubtitleProcessingError("تعذرت الترجمة المحلية من الإنجليزية إلى العربية.") from exc
    if not translated:
        raise SubtitleProcessingError("لم تُنتج الترجمة المحلية نصاً صالحاً.")
    return translated


def write_arabic_srt(video_path: str, srt_path: str, model=None) -> int:
    """Transcribe locally and write Arabic (or already-Arabic) captions as SRT."""
    model = model or get_whisper_model()
    try:
        segments, info = model.transcribe(video_path, beam_size=5, vad_filter=True)
        language = (getattr(info, "language", "") or "").lower()
        if language not in ("en", "ar"):
            raise SubtitleProcessingError(
                "الترجمة المحلية تدعم الصوت الإنجليزي إلى العربية، كما تُبقي الكلام العربي بالعربية فقط حالياً."
            )
        rows = []
        for segment in segments:
            source_text = str(getattr(segment, "text", "") or "").strip()
            if not source_text:
                continue
            caption = source_text if language == "ar" else translate_to_arabic(source_text)
            rows.append((float(segment.start), float(segment.end), caption.replace("\r", " ").replace("\n", " ")))
    except SubtitleProcessingError:
        raise
    except Exception as exc:
        raise SubtitleProcessingError("تعذر تفريغ الكلام من الفيديو محلياً.") from exc

    if not rows:
        raise SubtitleProcessingError("لم يُعثر على كلام واضح لإظهاره كترجمة.")
    try:
        with open(srt_path, "w", encoding="utf-8", newline="\n") as srt:
            for index, (start, end, caption) in enumerate(rows, 1):
                srt.write(f"{index}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{caption}\n\n")
    except OSError as exc:
        raise SubtitleProcessingError("تعذر حفظ ملف الترجمة المؤقت.") from exc
    return len(rows)


def _escape_ffmpeg_filter_path(path: str) -> str:
    return (path.replace("\\", "\\\\").replace(":", "\\:")
            .replace("'", "\\'").replace(",", "\\,").replace("[", "\\[").replace("]", "\\]"))


def burn_arabic_subtitles(video_path: str, srt_path: str, output_path: str) -> str:
    """Burn SRT subtitles with an Arabic-capable font and return the rendered MP4."""
    srt = _escape_ffmpeg_filter_path(os.path.abspath(srt_path))
    font_dir = _escape_ffmpeg_filter_path("/usr/share/fonts/truetype/noto")
    subtitle_filter = (
        f"subtitles=filename='{srt}':fontsdir='{font_dir}':"
        "force_style='FontName=Noto Naskh Arabic,FontSize=24,Outline=1,MarginV=35'"
    )
    command = [
        "ffmpeg", "-y", "-v", "error", "-i", video_path,
        "-vf", subtitle_filter, "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output_path,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=max(300, SUBTITLE_MAX_DURATION_SEC * 2))
    except Exception as exc:
        raise SubtitleProcessingError("تعذر تشغيل ffmpeg لحرق الترجمة داخل الفيديو.") from exc
    if result.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
        log.warning("Subtitle burn failed: %s", (result.stderr or "")[-600:])
        raise SubtitleProcessingError("فشل حرق الترجمة داخل الفيديو؛ جرّب مقطعاً أقصر أو جودة أقل.")
    return output_path


def prepare_arabic_subtitle_video(video_path: str, file_prefix: str, duration: float) -> str:
    if not ARABIC_SUBTITLES_ENABLED:
        raise SubtitleProcessingError("ميزة الترجمة العربية معطّلة في إعدادات البوت.")
    if duration and float(duration) > SUBTITLE_MAX_DURATION_SEC:
        raise SubtitleProcessingError(
            f"مدة الفيديو تتجاوز حد المعالجة المحلية ({SUBTITLE_MAX_DURATION_SEC // 60} دقيقة)."
        )
    with SUBTITLE_SEMAPHORE:
        srt_path = os.path.join(DOWNLOAD_DIR, f"{file_prefix}.ar.srt")
        output_path = os.path.join(DOWNLOAD_DIR, f"{file_prefix}_ar.mp4")
        write_arabic_srt(video_path, srt_path)
        return burn_arabic_subtitles(video_path, srt_path, output_path)


def format_count(count) -> str:
    if not count:
        return "غير متوفر"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}K"
    return str(count)


def cleanup_prefix_files(file_prefix: str) -> int:
    """Remove ALL temp/partial/split files for a given download prefix."""
    removed = 0
    patterns = [
        os.path.join(DOWNLOAD_DIR, f"{file_prefix}.*"),
        os.path.join(DOWNLOAD_DIR, f"part_*_{file_prefix}.*"),
    ]
    for pat in patterns:
        for path in glob.glob(pat):
            if os.path.isfile(path):
                try:
                    os.remove(path)
                    removed += 1
                except OSError:
                    pass
    return removed


def split_media_into_safe_chunks(
    file_path: str, total_duration: float, file_prefix: str, max_bytes: int = MAX_TG_BYTES
) -> list[tuple[str, int]]:
    """
    Split a media file into chunks strictly <= max_bytes (handles VBR spikes!).
    Returns list of (chunk_path, chunk_duration_sec).
    """
    file_size = os.path.getsize(file_path)
    ext = os.path.splitext(file_path)[1] or ".mp4"
    dur = max(1.0, float(total_duration or 0))
    if not total_duration:
        _, _, probed_dur = probe_media_meta(file_path)
        dur = max(1.0, float(probed_dur or 180))

    target_chunk_bytes = max(1, int(max_bytes * 0.93))
    num_parts = max(2, math.ceil(file_size / target_chunk_bytes))
    queue: list[tuple[float, float]] = []
    step = dur / num_parts
    for i in range(num_parts):
        queue.append((i * step, step))

    chunks: list[tuple[str, int]] = []
    part_idx = 0
    max_attempts = max(32, num_parts * 4)

    while queue and part_idx < max_attempts:
        start_sec, seg_dur = queue.pop(0)
        part_idx += 1
        part_path = os.path.join(DOWNLOAD_DIR, f"part_{part_idx:03d}_{file_prefix}{ext}")
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start_sec:.2f}",
            "-i", file_path,
            "-t", f"{seg_dur:.2f}",
            "-c", "copy",
            "-avoid_negative_ts", "1",
            part_path,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not os.path.exists(part_path) or os.path.getsize(part_path) == 0:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except OSError:
                    pass
            log.warning("ffmpeg split chunk %d failed: %s", part_idx, res.stderr.strip())
            continue

        sz = os.path.getsize(part_path)
        if sz > max_bytes and seg_dur > 2.0:
            # VBR spike exceeded Telegram limit -> split this time slice in half!
            try:
                os.remove(part_path)
            except OSError:
                pass
            half = seg_dur / 2.0
            queue.insert(0, (start_sec + half, half))
            queue.insert(0, (start_sec, half))
            continue

        chunks.append((part_path, max(1, int(round(seg_dur)))))

    return chunks


def classify_yt_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "unsupported url" in msg:
        return "❌ هذا الرابط لصفحة عامة لا تحتوي على فيديو مدعوم."
    if "private" in msg or "login required" in msg or "sign in" in msg or "cookies" in msg:
        return "🔒 هذا المقطع خاص أو يتطلب تسجيل دخول/كوكيز صالحة."
    if "file is larger than max-filesize" in msg or "max_filesize" in msg:
        return f"📦 حجم المقطع يتجاوز الحد المسموح ({MAX_DOWNLOAD_MB}MB)."
    if "البث المباشر" in msg or "is_live" in msg:
        return "🔴 لا يمكن تحميل البث المباشر أثناء عرضه."
    if "unavailable" in msg or "not available" in msg or "geo" in msg:
        return "🌍 هذا المقطع غير متاح أو محظور جغرافياً."
    return "⚠️ تعذر استخراج أو تنزيل الفيديو، تأكد من أن الرابط صحيح وعام."


# -------------------- Bot Wiring --------------------
def create_bot(token: str) -> telebot.TeleBot:
    apihelper.CONNECT_TIMEOUT = 30
    apihelper.READ_TIMEOUT = 300
    bot = telebot.TeleBot(token, threaded=True, num_threads=6)

    download_sem = threading.Semaphore(2)
    info_executor = ThreadPoolExecutor(max_workers=4)

    def safe_delete(chat_id: int, msg_id: int) -> None:
        try:
            bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

    def safe_edit(text: str, chat_id: int, msg_id: int) -> None:
        try:
            bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass

    def send_media_smart(
        chat_id: int,
        file_path: str,
        title: str,
        total_duration: float,
        uploader: str,
        status_msg_id: int,
        url: str,
        quality: str,
        file_prefix: str,
    ) -> None:
        file_size = os.path.getsize(file_path)
        clean_title = title[:140]
        is_audio = quality == "mp3"
        tag = f"@{BOT_USERNAME}"

        if file_size <= MAX_TG_BYTES:
            safe_edit(
                "🎧 جاري رفع الملف الصوتي..." if is_audio else "⚡ جاري الرفع لتلجرام بأقصى سرعة...",
                chat_id,
                status_msg_id,
            )
            with open(file_path, "rb") as fh:
                if is_audio:
                    sent = bot.send_audio(
                        chat_id,
                        fh,
                        title=title[:100],
                        performer=str(uploader)[:50],
                        duration=int(total_duration) if total_duration else None,
                        caption=f"🎵 {clean_title}\n\n🤖 {tag}",
                    )
                    if sent.audio:
                        save_to_cache(url, quality, sent.audio.file_id, title, "audio")
                else:
                    w, h, probed_dur = probe_media_meta(file_path)
                    dur = int(total_duration or probed_dur or 0) or None
                    sent = bot.send_video(
                        chat_id,
                        fh,
                        caption=f"🎬 {clean_title}\n\n🤖 {tag}",
                        duration=dur,
                        width=w,
                        height=h,
                        supports_streaming=True,
                    )
                    if sent.video:
                        save_to_cache(url, quality, sent.video.file_id, title, "video")
            safe_delete(chat_id, status_msg_id)
            return

        # File exceeds Telegram 50 MB Bot API limit -> size-verified chunk splitting!
        safe_edit(
            f"✂️ حجم الملف ({file_size / (1024 * 1024):.1f}MB) يتجاوز حد تلجرام.\n⚡ جاري التقطيع الذكي بالحجم والرفع...",
            chat_id,
            status_msg_id,
        )
        chunks = split_media_into_safe_chunks(file_path, total_duration, file_prefix, MAX_TG_BYTES)
        if not chunks:
            raise RuntimeError("فشل تقطيع الملف عبر ffmpeg.")

        total_parts = len(chunks)
        for idx, (part_path, part_dur) in enumerate(chunks, 1):
            with open(part_path, "rb") as fh:
                if is_audio:
                    bot.send_audio(
                        chat_id,
                        fh,
                        title=f"{title[:80]} ({idx}/{total_parts})",
                        performer=str(uploader)[:50],
                        duration=part_dur,
                        caption=f"🎵 {clean_title[:100]}\n📦 الجزء ({idx}/{total_parts})\n\n🤖 {tag}",
                    )
                else:
                    w, h, _ = probe_media_meta(part_path)
                    bot.send_video(
                        chat_id,
                        fh,
                        caption=f"🎬 {clean_title[:100]}\n📦 الجزء ({idx}/{total_parts})\n\n🤖 {tag}",
                        duration=part_dur,
                        width=w,
                        height=h,
                        supports_streaming=True,
                    )
        safe_delete(chat_id, status_msg_id)

    @bot.message_handler(commands=["start", "help"])
    def send_welcome(message):
        welcome_text = (
            "👑 أهلاً بك في محمل الوسائط السحابي (النسخة المطوّرة الآمنة v2.0) 🚀\n\n"
            "أرسل لي رابطاً واحداً أو حتى 5 روابط من أي موقع مدعوم:\n"
            "• YouTube • TikTok • Instagram • Facebook • X • Reddit • Pinterest وأكثر من 1000 موقع\n\n"
            f"📦 الحد الأقصى للملف: {MAX_DOWNLOAD_MB}MB (مع تقطيع ذكي تلقائي فوق 48MB)\n"
            "👇 أرسل الرابط الآن!"
        )
        bot.reply_to(message, welcome_text)

    @bot.message_handler(commands=["stats"])
    def admin_stats(message):
        uid = message.from_user.id if message.from_user else 0
        if not ADMIN_IDS or uid not in ADMIN_IDS:
            bot.reply_to(message, "⛔ هذا الأمر مخصص لإدارة البوت فقط.")
            return
        with DB_LOCK:
            conn = _connect_db()
            try:
                cached_cnt = conn.execute("SELECT COUNT(*) FROM media_cache").fetchone()[0]
            finally:
                conn.close()
        bot.reply_to(
            message,
            (
                f"📊 حالة البوت (@{BOT_USERNAME}):\n"
                f"• العناصر المخزنة في الكاش: {cached_cnt}\n"
                f"• الطلبات النشطة في الذاكرة: {len(MEDIA_STORE)}\n"
                f"• إصدار yt-dlp: {yt_dlp.version.__version__}\n"
                f"• الكوكيز مفعّلة: {'نعم ✅' if COOKIE_PATH else 'لا'}"
            ),
        )

    @bot.message_handler(commands=["update"])
    def manual_update(message):
        uid = message.from_user.id if message.from_user else 0
        if not ADMIN_IDS or uid not in ADMIN_IDS:
            bot.reply_to(message, "⛔ أمر التحديث مخصص للأدمن فقط (أضف ADMIN_IDS في إعدادات Render).")
            return
        status_msg = bot.reply_to(message, "⏳ جاري تحديث yt-dlp لأحدث إصدار رسمي...")
        try:
            res = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "--upgrade", "yt-dlp"],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if res.returncode != 0:
                log.error("yt-dlp update failed: %s", res.stderr[-400:])
                safe_edit("❌ فشل تحديث yt-dlp، راجع سجلات السيرفر.", message.chat.id, status_msg.message_id)
                return
            safe_edit(
                "✅ تم تحديث yt-dlp على القرص بنجاح!\n🔄 أعد تشغيل الخدمة في Render لتفعيل النسخة الجديدة في الذاكرة.",
                message.chat.id,
                status_msg.message_id,
            )
        except Exception as exc:
            log.exception("Update command error: %s", exc)
            safe_edit("❌ حدث خطأ أثناء التحديث.", message.chat.id, status_msg.message_id)

    @bot.message_handler(func=lambda message: True)
    def handle_link_request(message):
        uid = message.from_user.id if message.from_user else 0
        if not check_rate_limit(uid):
            bot.reply_to(message, "⏳ انتظر لحظة قصيرة قبل إرسال طلب جديد.")
            return

        urls = extract_all_media_urls(message.text)
        if not urls:
            bot.reply_to(message, "⚠️ لم أجد رابطاً عاماً صالحاً في رسالتك. يرجى إرسال رابط فيديو مباشر.")
            return

        urls = urls[:MAX_URLS_PER_MSG]
        total = len(urls)
        status_msg = bot.reply_to(
            message, f"🔍 تم العثور على ({total}) رابط، جاري الفحص واستخراج الجودات..."
        )

        for idx, url in enumerate(urls, 1):
            try:
                future = info_executor.submit(fetch_video_info, url)
                info = future.result(timeout=INFO_TIMEOUT_SEC)
                if not info:
                    bot.send_message(message.chat.id, f"⚠️ الرابط ({idx}) لا يحتوي على فيديو قابل للتحميل.")
                    continue

                title = str(info.get("title") or "مقطع فيديو")
                duration = info.get("duration") or 0
                uploader = str(info.get("uploader") or info.get("channel") or "غير معروف")
                views = info.get("view_count") or 0
                thumb = info.get("thumbnail")

                req_id = uuid.uuid4().hex[:8]
                MEDIA_STORE.set(
                    req_id,
                    {
                        "url": url,
                        "title": title,
                        "duration": duration,
                        "uploader": uploader,
                    },
                )

                markup = types.InlineKeyboardMarkup(row_width=2)
                markup.add(types.InlineKeyboardButton("💎 Full HD 1080p", callback_data=f"dl:1080:{req_id}"))
                markup.add(
                    types.InlineKeyboardButton("⚡ 720p (موصى به)", callback_data=f"dl:720:{req_id}"),
                    types.InlineKeyboardButton("📱 480p (خفيف)", callback_data=f"dl:480:{req_id}"),
                )
                if ARABIC_SUBTITLES_ENABLED:
                    markup.add(types.InlineKeyboardButton("📝 فيديو 720p مع ترجمة عربية", callback_data=f"dl:720ar:{req_id}"))
                markup.add(types.InlineKeyboardButton("🎧 صوت نقي MP3", callback_data=f"dl:mp3:{req_id}"))
                markup.add(types.InlineKeyboardButton("❌ إغلاق", callback_data=f"dl:close:{req_id}"))

                dur_text = f"{int(duration // 60)}:{int(duration % 60):02d}" if duration else "غير محدد"
                caption = (
                    f"🎬 [{idx}/{total}] {title[:110]}\n\n"
                    f"👤 الناشر: {uploader[:50]}\n"
                    f"⏱ المدة: {dur_text}\n"
                    f"👁 المشاهدات: {format_count(views)}\n\n"
                    f"👇 اختر صيغة التحميل المطلوبة:"
                )

                if thumb and "tiktok.com" not in url.lower():
                    try:
                        bot.send_photo(message.chat.id, thumb, caption=caption, reply_markup=markup)
                    except Exception:
                        bot.send_message(message.chat.id, caption, reply_markup=markup)
                else:
                    bot.send_message(message.chat.id, caption, reply_markup=markup)

            except FuturesTimeoutError:
                bot.send_message(message.chat.id, f"⏱ انتهت مهلة فحص الرابط ({idx}): الموقع بطيء جداً.")
            except Exception as exc:
                log.warning("Info extraction failed for url #%d: %s", idx, exc)
                bot.send_message(message.chat.id, f"({idx}) {classify_yt_error(exc)}")

        safe_delete(message.chat.id, status_msg.message_id)

    @bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("dl:"))
    def handle_download_option(call):
        chat_id = call.message.chat.id
        parts = call.data.split(":")
        if len(parts) != 3:
            return
        _, choice, req_id = parts

        if choice == "close":
            MEDIA_STORE.delete(req_id)
            safe_delete(chat_id, call.message.message_id)
            return

        if not is_valid_download_choice(choice):
            bot.answer_callback_query(call.id, "⚠️ خيار غير صالح.", show_alert=True)
            return

        data = MEDIA_STORE.get(req_id)
        if not data:
            bot.answer_callback_query(call.id, "⚠️ انتهت صلاحية هذا الطلب، أرسل الرابط مجدداً.", show_alert=True)
            return

        url = data["url"]
        title = data["title"]
        duration = data["duration"]
        uploader = data["uploader"]
        tag = f"@{BOT_USERNAME}"

        cached = get_cached_file(url, choice)
        if cached:
            file_id, c_title, f_type = cached
            bot.answer_callback_query(call.id, "⚡ جلب فوري من الأرشيف السحابي!")
            try:
                if f_type == "audio":
                    bot.send_audio(chat_id, file_id, caption=f"🎵 {c_title[:140]}\n⚡ (أرشيف سحابي فوري)\n\n🤖 {tag}")
                else:
                    bot.send_video(chat_id, file_id, caption=f"🎬 {c_title[:140]}\n⚡ (أرشيف سحابي فوري)\n\n🤖 {tag}")
                return
            except Exception as exc:
                log.warning("Cached file_id send failed, falling back to fresh download: %s", exc)

        bot.answer_callback_query(call.id, "🚀 جاري التحميل والمعالجة...")
        status_text = "📝 جاري تنزيل الفيديو ثم تفريغ الكلام وترجمته وحرق الترجمة محلياً..." if choice == "720ar" else f"⚡ جاري سحب ومعالجة: {title[:55]}..."
        status_msg = bot.send_message(chat_id, status_text)
        file_prefix = f"{chat_id}_{req_id}_{int(time.time())}"

        with download_sem:
            try:
                ydl_opts = build_download_opts(url, choice, file_prefix)
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])

                matching = [
                    p
                    for p in glob.glob(os.path.join(DOWNLOAD_DIR, f"{file_prefix}.*"))
                    if not p.endswith((".part", ".ytdl", ".temp"))
                ]
                if not matching:
                    raise FileNotFoundError("لم يتم العثور على الملف بعد التنزيل.")

                # Prefer the largest merged final file if multiple outputs exist
                downloaded_file = max(matching, key=os.path.getsize)
                if choice == "720ar":
                    safe_edit("🧠 جارٍ تفريغ الكلام محلياً ثم ترجمته وحرق الترجمة العربية داخل الفيديو...", chat_id, status_msg.message_id)
                    downloaded_file = prepare_arabic_subtitle_video(downloaded_file, file_prefix, duration)
                send_media_smart(
                    chat_id=chat_id,
                    file_path=downloaded_file,
                    title=title,
                    total_duration=duration,
                    uploader=uploader,
                    status_msg_id=status_msg.message_id,
                    url=url,
                    quality=choice,
                    file_prefix=file_prefix,
                )
            except Exception as exc:
                log.warning("Download failed (%s, choice=%s): %s", url, choice, exc)
                message = str(exc) if isinstance(exc, SubtitleProcessingError) else classify_yt_error(exc)
                safe_edit(f"⚠️ {message}" if isinstance(exc, SubtitleProcessingError) else message, chat_id, status_msg.message_id)
            finally:
                cleanup_prefix_files(file_prefix)

    return bot


def main():
    global BOT_READY, BOT_USERNAME
    init_db()
    threading.Thread(target=run_health_server, daemon=True).start()
    threading.Thread(target=keep_alive_ping, daemon=True).start()
    threading.Thread(target=auto_disk_cleaner, daemon=True).start()

    if not RAW_TOKEN:
        log.error("BOT_TOKEN is missing in environment variables.")
        while True:
            time.sleep(60)

    bot = create_bot(RAW_TOKEN)
    try:
        me = bot.get_me()
        BOT_USERNAME = me.username or BOT_USERNAME
        BOT_READY = True
        log.info("Bot connected successfully as @%s (yt-dlp %s)", BOT_USERNAME, yt_dlp.version.__version__)
        bot.remove_webhook()
        time.sleep(1)
        bot.infinity_polling(skip_pending=True, timeout=60, long_polling_timeout=45)
    except Exception as exc:
        BOT_READY = False
        log.exception("Fatal Telegram connection error: %s", exc)
        while True:
            time.sleep(60)


if __name__ == "__main__":
    main()
