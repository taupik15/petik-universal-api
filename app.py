from __future__ import annotations

import os
import gc
import copy
import base64
import binascii
import hashlib
import ipaddress
import re
import json
import logging
import math
import html as html_lib
import shutil
import secrets
import signal
import socket
import calendar
import subprocess
import tempfile
import threading
import time
import zipfile
import urllib.error
import urllib.request
import urllib.parse
from contextlib import contextmanager
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs, urljoin

import httpx

try:
    from curl_cffi import requests as curl_requests
    HAS_CURL_CFFI = True
except ImportError:
    curl_requests = None
    HAS_CURL_CFFI = False

from fastapi import FastAPI, Request
try:
    from fastapi.exceptions import RequestValidationError
except Exception:
    class RequestValidationError(Exception):
        pass
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from yt_dlp import YoutubeDL

APP_VERSION = "1.33.11"
MAX_GALLERY_ITEMS = max(1, min(30, int(os.getenv("MAX_GALLERY_ITEMS", "20"))))
MAX_GALLERY_SOURCE_ITEMS = MAX_GALLERY_ITEMS * 2  # Mixed carousels can contain video entries between photos.
MAX_GALLERY_FILE_BYTES = int(os.getenv("MAX_GALLERY_FILE_MB", "20")) * 1024 * 1024
MAX_GALLERY_TOTAL_BYTES = int(os.getenv("MAX_GALLERY_TOTAL_MB", "300")) * 1024 * 1024
MAX_GALLERY_VIDEO_BYTES = int(os.getenv("MAX_GALLERY_VIDEO_MB", "140")) * 1024 * 1024
GALLERY_PLATFORMS = {"instagram", "facebook", "twitter", "pinterest", "reddit"}
THREADS_PAGE_HOSTS = {"threads.net", "threads.com"}
THREADS_MEDIA_SUFFIXES = (".cdninstagram.com", ".fbcdn.net", ".threads.net", ".threads.com", ".fbsbx.com")
SOCIAL_MEDIA_SUFFIXES = (".cdninstagram.com", ".fbcdn.net", ".fbsbx.com")
INSTAGRAM_GRAPHQL_DOC_ID = "27130156389949648"  # Current public post query used by yt-dlp InstagramIE
MAX_PUBLIC_HTML_BYTES = 3 * 1024 * 1024
THREADS_MAX_PAGE_BYTES = MAX_PUBLIC_HTML_BYTES
THREADS_CRAWLER_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".heic"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".weba", ".wma"}
FILE_TTL_SECONDS = int(os.getenv("FILE_TTL_SECONDS", "600"))
MAX_TEMP_TOTAL_MB = max(64, int(os.getenv("MAX_TEMP_TOTAL_MB", "1400") or 1400))
MAX_TEMP_TOTAL_BYTES = MAX_TEMP_TOTAL_MB * 1024 * 1024
RATE_LIMIT_COUNT = max(1, int(os.getenv("RATE_LIMIT_COUNT", "40")))
RATE_LIMIT_WINDOW = max(60, int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "300")))
PREVIEW_MAX_CONCURRENT = max(2, int(os.getenv("PREVIEW_MAX_CONCURRENT", "3")))
PREVIEW_RATE_COUNT = max(30, int(os.getenv("PREVIEW_RATE_COUNT", "240")))
PREVIEW_MAX_STREAM_BYTES = max(1, int(os.getenv("PREVIEW_MAX_STREAM_MB", "100") or 100)) * 1024 * 1024
PREVIEW_MAX_STREAM_SECONDS = max(10, int(os.getenv("PREVIEW_MAX_STREAM_SECONDS", "180") or 180))
DIRECT_STREAM_MAX_MB = max(100, min(8192, int(os.getenv("DIRECT_STREAM_MAX_MB", "2048") or 2048)))
DIRECT_STREAM_MAX_BYTES = DIRECT_STREAM_MAX_MB * 1024 * 1024
DIRECT_STREAM_MAX_SECONDS = max(60, int(os.getenv("DIRECT_STREAM_MAX_SECONDS", "1800") or 1800))
PREVIEW_CACHE_MAX_ENTRIES = 128
DOWNLOAD_PROGRESS_MAX_ENTRIES = 256
PROGRESS_RATE_COUNT = max(60, int(os.getenv("PROGRESS_RATE_COUNT", "360")))
MAX_JSON_BODY_BYTES = max(1024, int(os.getenv("MAX_JSON_BODY_BYTES", str(64 * 1024)) or (64 * 1024)))
TEMP_ROOT = Path(os.getenv("TEMP_DIR", "/tmp/petik-media"))
TEMP_ROOT.mkdir(parents=True, exist_ok=True)

ALL_SERVICES = [
    "youtube", "instagram", "facebook", "tiktok", "twitter",
    "reddit", "vimeo", "pinterest", "soundcloud", "telegram", "threads", "snapchat",
    "dailymotion", "linkedin", "twitch", "bluesky", "bilibili", "streamable",
    "spotify", "applemusic", "web",
]


def _service_role() -> str:
    """Peran instans ini: "youtube" (hanya YouTube), "social" (semua kecuali
    YouTube) atau "all" (semua, perilaku lama).

    Dibaca dari PETIK_ROLE. Bila kosong, nama service Render yang memuat "yt"
    atau "youtube" otomatis menjadi peran youtube; selain itu "all".
    """
    raw = (os.getenv("PETIK_ROLE") or "").strip().lower()
    aliases = {"youtube": "youtube", "yt": "youtube", "social": "social", "sosmed": "social", "all": "all", "full": "all"}
    if raw in aliases:
        return aliases[raw]
    name = (os.getenv("RENDER_SERVICE_NAME") or "").strip().lower()
    if "youtube" in name or "yt" in name:
        return "youtube"
    return "all"


SERVICE_ROLE = _service_role()
if SERVICE_ROLE == "youtube":
    SERVICES = ["youtube"]
elif SERVICE_ROLE == "social":
    SERVICES = [item for item in ALL_SERVICES if item != "youtube"]
else:
    SERVICES = list(ALL_SERVICES)


def _role_limits(role: str, environ: dict[str, str] | None = None) -> dict[str, int]:
    """Return isolated limits. Role-specific settings always win over legacy shared vars."""
    env = os.environ if environ is None else environ
    if role == "youtube":
        max_file_mb = _read_env_int(env, "YOUTUBE_MAX_FILE_MB", 1024, 1, 8192)
        return {
            "max_file_mb": max_file_mb,
            "max_audio_mb": min(max_file_mb, _read_env_int(env, "YOUTUBE_MAX_AUDIO_MB", 650, 1, 4096)),
            "max_duration_seconds": _read_env_int(env, "YOUTUBE_MAX_DURATION_SECONDS", 7200, 60, 43200),
            "max_concurrent_downloads": _read_env_int(env, "YOUTUBE_MAX_CONCURRENT_DOWNLOADS", 1, 1, 4),
            "transcode_timeout_seconds": _read_env_int(env, "YOUTUBE_TRANSCODE_TIMEOUT_SECONDS", 900, 60, 3600),
        }
    if role == "social":
        max_file_mb = _read_env_int(env, "SOCIAL_MAX_FILE_MB", 140, 1, 4096)
        return {
            "max_file_mb": max_file_mb,
            "max_audio_mb": min(max_file_mb, _read_env_int(env, "SOCIAL_MAX_AUDIO_MB", 400, 1, 4096)),
            "max_duration_seconds": _read_env_int(env, "SOCIAL_MAX_DURATION_SECONDS", 3600, 60, 43200),
            "max_concurrent_downloads": _read_env_int(env, "SOCIAL_MAX_CONCURRENT_DOWNLOADS", 2, 1, 4),
            "transcode_timeout_seconds": _read_env_int(env, "SOCIAL_TRANSCODE_TIMEOUT_SECONDS", 240, 60, 1800),
        }
    max_file_mb = _read_env_int(env, "MAX_FILE_MB", 140, 1, 8192)
    return {
        "max_file_mb": max_file_mb,
        "max_audio_mb": min(max_file_mb, _read_env_int(env, "MAX_AUDIO_MB", 400, 1, 4096)),
        "max_duration_seconds": _read_env_int(env, "MAX_DURATION_SECONDS", 3600, 60, 43200),
        "max_concurrent_downloads": _read_env_int(env, "MAX_CONCURRENT_DOWNLOADS", 1, 1, 4),
        "transcode_timeout_seconds": _read_env_int(env, "TRANSCODE_TIMEOUT_SECONDS", 240, 60, 3600),
    }


def _read_env_int(env: dict[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(env.get(name, default)).strip())
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


_ACTIVE_LIMITS = _role_limits(SERVICE_ROLE)
MAX_FILE_MB = _ACTIVE_LIMITS["max_file_mb"]
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
MAX_AUDIO_MB = _ACTIVE_LIMITS["max_audio_mb"]
MAX_AUDIO_BYTES = MAX_AUDIO_MB * 1024 * 1024
MAX_DURATION_SECONDS = _ACTIVE_LIMITS["max_duration_seconds"]
MAX_CONCURRENT = _ACTIVE_LIMITS["max_concurrent_downloads"]
TRANSCODE_TIMEOUT_SECONDS = _ACTIVE_LIMITS["transcode_timeout_seconds"]

HOSTS = {
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "instagram.com", "instagr.am",
    "facebook.com", "fb.watch", "fb.com", "fb.me",
    "tiktok.com",
    "x.com", "twitter.com",
    "reddit.com", "redd.it",
    "vimeo.com",
    "pinterest.com", "pin.it",
    "soundcloud.com",
    "t.me", "telegram.me",
    "threads.net", "threads.com",
    "snapchat.com",
    "dailymotion.com", "dai.ly",
    "linkedin.com", "lnkd.in",
    "twitch.tv", "clips.twitch.tv",
    "bsky.app",
    "bilibili.com", "b23.tv", "bilibili.tv",
    "streamable.com",
    "spotify.com", "spotify.link", "music.apple.com", "itunes.apple.com", "apple.co",
}

app = FastAPI(title="Petik Universal Extractor API", version=APP_VERSION)
allowed_origins = [
    item.strip()
    for item in os.getenv("ALLOWED_ORIGINS", "https://taupikh1.github.io,https://taupik15.github.io").split(",")
    if item.strip()
]


class _BodyTooLargeError(Exception):
    pass


class _BodySizeLimitMiddleware:
    """Reject oversized JSON/POST request bodies early with HTTP 413 to protect RAM."""

    def __init__(self, asgi_app, max_bytes: int | None = None):
        self.app = asgi_app
        self.max_bytes = max_bytes

    async def _send_413(self, send, limit: int) -> None:
        kb = max(1, limit // 1024)
        payload = json.dumps(
            {
                "status": "error",
                "error": {
                    "code": "error.api.request.too_large",
                    "context": {"message": f"Ukuran permintaan terlalu besar (maksimal {kb} KB)."},
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"cross-origin-resource-policy", b"cross-origin"),
            ],
        })
        await send({"type": "http.response.body", "body": payload})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method", "").upper() not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        limit = self.max_bytes if self.max_bytes is not None else MAX_JSON_BODY_BYTES
        for raw_key, raw_value in scope.get("headers") or ():
            if raw_key.lower() == b"content-length":
                try:
                    if int(raw_value.decode("ascii").strip()) > limit:
                        await self._send_413(send, limit)
                        return
                except (ValueError, UnicodeDecodeError):
                    pass
                break

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                received += len(body)
                if received > limit:
                    raise _BodyTooLargeError()
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                await self._send_413(send, limit)


class _CorpHeaderMiddleware:
    """Ensure every HTTP response carries Cross-Origin-Resource-Policy: cross-origin
    so COEP: require-corp clients (VideoPlayer) are never blocked by missing CORP headers."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_corp(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"cross-origin-resource-policy" for k, _ in headers):
                    headers.append((b"cross-origin-resource-policy", b"cross-origin"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_corp)


app.add_middleware(_BodySizeLimitMiddleware)
app.add_middleware(_CorpHeaderMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Length", "Content-Range", "Accept-Ranges", "Retry-After"],
)

download_slots = threading.BoundedSemaphore(MAX_CONCURRENT)
# Link inspection uses an independent pool so metadata checks cannot consume download slots.
INSPECT_MAX_CONCURRENT = max(1, min(8, int(os.getenv("INSPECT_MAX_CONCURRENT", "2"))))
inspect_slots = threading.BoundedSemaphore(INSPECT_MAX_CONCURRENT)
# Preview punya jatah sendiri: Safari/iOS mengirim banyak request Range paralel
# untuk satu video. Kalau berbagi slot (1) dan limit (20/5 menit) dengan unduhan,
# preview langsung kena 429 dan video tidak bisa diputar.
preview_slots = threading.BoundedSemaphore(PREVIEW_MAX_CONCURRENT)
preview_rate_events: dict[str, deque[float]] = defaultdict(deque)
progress_rate_events: dict[str, deque[float]] = defaultdict(deque)
active_files: dict[str, tuple[Path, str, float]] = {}
active_streams: dict[str, dict] = {}
rate_events: dict[str, deque[float]] = defaultdict(deque)
state_lock = threading.Lock()
preview_cache: dict[str, tuple[str, dict, float]] = {}

# Reddit diagnostics retain only coarse status metadata (never URLs, cookies, or media tokens).
REDDIT_DIAGNOSTICS_LOCK = threading.Lock()
REDDIT_LOCAL = threading.local()
REDDIT_PUBLIC_DIAGNOSTICS: dict[str, object] = {
    "lastOutcome": "not-run", "lastHttpStatus": None, "lastStage": "not-started",
    "lastContentType": None, "lastBlockType": None, "updatedAt": None,
}


def _reset_reddit_request_diagnostics() -> None:
    REDDIT_LOCAL.diag = {
        "lastOutcome": "not-run", "lastHttpStatus": None, "lastStage": "not-started",
        "lastContentType": None, "lastBlockType": None,
    }


def _get_reddit_request_diagnostics() -> dict[str, object]:
    diag = getattr(REDDIT_LOCAL, "diag", None)
    return dict(diag) if isinstance(diag, dict) else {}


def _set_reddit_public_diagnostics(**values) -> None:
    allowed = {"lastOutcome", "lastHttpStatus", "lastStage", "lastContentType", "lastBlockType"}
    cleaned: dict[str, object] = {}
    for key, value in values.items():
        if key not in allowed:
            continue
        if key == "lastContentType" and isinstance(value, str):
            value = value.split(";", 1)[0][:80].lower()
        if key == "lastBlockType" and isinstance(value, str):
            value = value[:50]
        cleaned[key] = value
    local_diag = getattr(REDDIT_LOCAL, "diag", None)
    if not isinstance(local_diag, dict):
        local_diag = {}
        REDDIT_LOCAL.diag = local_diag
    local_diag.update(cleaned)
    with REDDIT_DIAGNOSTICS_LOCK:
        REDDIT_PUBLIC_DIAGNOSTICS.update(cleaned)
        REDDIT_PUBLIC_DIAGNOSTICS["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# Only safe, non-sensitive YouTube diagnostics are retained in memory. Never
# store source URLs, cookies, visitor data, PO Tokens, or signed media URLs.
# yt-dlp 2026.11.23's maintained anonymous defaults are tv_samsung + visionos.
# "default" delegates that set to yt-dlp so it can evolve with upstream releases.
# mweb, web_safari, web and web_embedded route PO Tokens through BgUtils/telemetry.
YOUTUBE_CLIENTS_WITH_PROVIDER = ("mweb", "web_safari", "web", "web_embedded")
# v1.31: deliberate, small chain instead of blind cycling through five clients.
# mweb first (the PO-Token workflow; dropped automatically when no provider is
# ready), then web_safari, then tv_samsung (anonymous yt-dlp default). visionos,
# web and web_embedded stay reachable only through YOUTUBE_EXTRA_CLIENTS because
# they failed with the same bot_check and web_embedded cannot serve every video.
YOUTUBE_CLIENT_FALLBACKS = ("mweb", "web_safari", "tv_samsung")
YOUTUBE_EXTRA_CLIENT_ALLOWLIST = {
    "tv_samsung", "tv", "visionos", "ios_producer", "web_safari", "tv_downgraded", "tv_simply",
    "web", "web_embedded",
}
# Stop client cycling after this many consecutive bot_check results from distinct clients.
YOUTUBE_BOTCHECK_CLIENT_LIMIT = int(os.getenv("YOUTUBE_BOTCHECK_CLIENT_LIMIT", "3") or 3)
def _bounded_env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    if not math.isfinite(value):
        value = default
    return max(minimum, min(maximum, value))


def _bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS = _bounded_env_float("YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS", 5.0, 0.0, 60.0)
YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS = _bounded_env_float("YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS", 2.0, 0.0, 30.0)
YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS = _bounded_env_int("YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS", 300, 30, 3600)
YOUTUBE_SLEEP_INTERVAL_REQUESTS = _bounded_env_float("YOUTUBE_SLEEP_INTERVAL_REQUESTS", 1.0, 0.0, 10.0)
YOUTUBE_INFO_CACHE_TTL_SECONDS = _bounded_env_int("YOUTUBE_INFO_CACHE_TTL_SECONDS", 45, 0, 180)
YOUTUBE_INFO_CACHE_MAX = 64
# Do not let yt-dlp silently retry YouTube requests after upstream 429 responses.
# These are scoped to YouTube only; social extractors retain their normal retry behavior.
YOUTUBE_RETRY_OPTIONS = {
    "retries": 0,
    "extractor_retries": 0,
    "fragment_retries": 0,
    "file_access_retries": 0,
    "concurrent_fragment_downloads": 1,
}

YOUTUBE_PROXY_SCHEMES = {"http", "https", "socks4", "socks5", "socks5h"}



def _read_int_file(path: str) -> int | None:
    try:
        raw = Path(path).read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else None
    except (OSError, ValueError):
        return None


def _memory_snapshot() -> dict:
    """Container memory (cgroup v2/v1) so out-of-memory restarts are visible in /health."""
    mb = lambda value: round(value / (1024 * 1024), 1) if isinstance(value, int) else None
    current = _read_int_file("/sys/fs/cgroup/memory.current") or _read_int_file("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    limit = _read_int_file("/sys/fs/cgroup/memory.max") or _read_int_file("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    peak = _read_int_file("/sys/fs/cgroup/memory.peak") or _read_int_file("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")
    if limit and limit > 1 << 50:
        limit = None
    oom_kill = None
    try:
        for line in Path("/sys/fs/cgroup/memory.events").read_text(encoding="utf-8").splitlines():
            if line.startswith("oom_kill "):
                oom_kill = int(line.split()[1])
    except (OSError, ValueError):
        pass
    return {"currentMB": mb(current), "limitMB": mb(limit), "peakMB": mb(peak), "oomKillCount": oom_kill}


def _memory_pressure_high(threshold: float = 0.80) -> bool:
    """True when container cgroup memory usage reaches threshold (default 80%) of its limit."""
    snap = _memory_snapshot()
    cur = snap.get("currentMB")
    lim = snap.get("limitMB")
    if not isinstance(cur, (int, float)) or not isinstance(lim, (int, float)) or lim <= 0:
        return False
    return (cur / lim) >= threshold


def _log_memory(label: str) -> None:
    snap = _memory_snapshot()
    if snap.get("currentMB") is not None:
        print(f"[Petik memory] {label}: {snap['currentMB']} MB / {snap['limitMB']} MB (peak {snap['peakMB']} MB)", flush=True)


YOUTUBE_PROXY_LOCK = threading.Lock()
YOUTUBE_PROXY_BURNED: dict[str, float] = {}
YOUTUBE_PROXY_USE_COUNT: dict[str, int] = {}
YOUTUBE_PROXY_BURN_SECONDS = max(10, int(os.getenv("YOUTUBE_PROXY_BURN_SECONDS", "120") or 120))
YOUTUBE_ROTATION_MAX_ATTEMPTS = max(1, int(os.getenv("YOUTUBE_ROTATION_MAX_ATTEMPTS", "4") or 4))
YOUTUBE_LOCAL = threading.local()
_BULKY_INFO_CACHE_KEYS = frozenset({
    "automatic_captions", "subtitles", "heatmap", "chapters",
    "comments", "storyboards",
})


def _compact_info_for_cache(info: dict) -> dict:
    """Copy a yt-dlp info dict without multi-MB unused keys (captions/heatmap/comments)
    so 512 MB Render Free instances do not OOM under load."""
    if not isinstance(info, dict):
        return info
    trimmed = {k: v for k, v in info.items() if k not in _BULKY_INFO_CACHE_KEYS}
    return copy.deepcopy(trimmed)


youtube_preview_proxy: dict[str, str] = {}
YOUTUBE_DOWNLOAD_INFO_TTL_SECONDS = max(0, int(os.getenv("YOUTUBE_DOWNLOAD_INFO_TTL_SECONDS", "900") or 0))
YOUTUBE_DOWNLOAD_INFO: dict[str, tuple[dict, float]] = {}


def _remember_youtube_download_info(url: str, info: dict) -> None:
    """Keep the inspected info so Simpan does not re-extract (a second YouTube hit)."""
    if YOUTUBE_DOWNLOAD_INFO_TTL_SECONDS <= 0 or not isinstance(info, dict):
        return
    now = time.monotonic()
    with state_lock:
        for key, value in list(YOUTUBE_DOWNLOAD_INFO.items()):
            if value[1] <= now:
                YOUTUBE_DOWNLOAD_INFO.pop(key, None)
        YOUTUBE_DOWNLOAD_INFO[url] = (_compact_info_for_cache(info), now + YOUTUBE_DOWNLOAD_INFO_TTL_SECONDS)
        while len(YOUTUBE_DOWNLOAD_INFO) > 6:
            YOUTUBE_DOWNLOAD_INFO.pop(next(iter(YOUTUBE_DOWNLOAD_INFO)))


def _take_youtube_download_info(url: str) -> dict | None:
    now = time.monotonic()
    with state_lock:
        cached = YOUTUBE_DOWNLOAD_INFO.get(url)
    if not cached or cached[1] <= now:
        return None
    return copy.deepcopy(cached[0])


SOCIAL_INFO_CACHE_TTL_SECONDS = max(0, int(os.getenv("SOCIAL_INFO_CACHE_TTL_SECONDS", "120") or 0))
SOCIAL_INFO_CACHE: dict[str, tuple[dict, float]] = {}


def _remember_social_info(url: str, info: dict) -> None:
    """Briefly cache inspected metadata for non-YouTube platforms (e.g. Dailymotion)
    so follow-up /api/download or /api/preview requests reuse it instead of triggering
    a second extractor hit that can be rate-limited or return empty formats."""
    if SOCIAL_INFO_CACHE_TTL_SECONDS <= 0 or not isinstance(info, dict):
        return
    now = time.monotonic()
    with state_lock:
        for key, value in list(SOCIAL_INFO_CACHE.items()):
            if value[1] <= now:
                SOCIAL_INFO_CACHE.pop(key, None)
        SOCIAL_INFO_CACHE[url] = (_compact_info_for_cache(info), now + SOCIAL_INFO_CACHE_TTL_SECONDS)
        while len(SOCIAL_INFO_CACHE) > 8:
            SOCIAL_INFO_CACHE.pop(next(iter(SOCIAL_INFO_CACHE)))


def _get_social_info(url: str) -> dict | None:
    now = time.monotonic()
    with state_lock:
        cached = SOCIAL_INFO_CACHE.get(url)
    if not cached or cached[1] <= now:
        return None
    return copy.deepcopy(cached[0])


_REUSE_TRANSIENT_KEYS = (
    "requested_formats", "requested_downloads", "format", "format_id",
    "format_note", "ext", "url", "manifest_url", "protocol",
    "__files_to_merge", "__files_to_move", "_filename", "filename",
)


def _prepare_reuse_info(reuse_info: dict) -> dict:
    """Strip inspect-time selected-format fields when a full formats list is cached,
    so ydl.process_ie_result() cleanly applies the new mode/quality selector (e.g. audio)."""
    prepared = copy.deepcopy(reuse_info)
    if isinstance(prepared.get("formats"), list) and prepared["formats"]:
        for key in _REUSE_TRANSIENT_KEYS:
            prepared.pop(key, None)
    return prepared



def _valid_youtube_proxy(value: str) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in YOUTUBE_PROXY_SCHEMES or not parsed.hostname:
        return None
    return value


def _youtube_proxy_pool() -> list[str]:
    """All configured YouTube egress proxies, in stable order.

    Sources: YOUTUBE_PROXY and YOUTUBE_PROXY_POOL (comma separated) plus an
    optional file (YOUTUBE_PROXY_POOL_FILE, one URL per line) that start.sh
    fills as extra WARP tunnels come up in the background.
    """
    values: list[str] = []
    for env_name in ("YOUTUBE_PROXY", "YOUTUBE_PROXY_POOL"):
        values.extend(os.getenv(env_name, "").split(","))
    pool_file = os.getenv("YOUTUBE_PROXY_POOL_FILE", "").strip()
    if pool_file:
        try:
            values.extend(Path(pool_file).read_text(encoding="utf-8").split())
        except OSError:
            pass
    pool: list[str] = []
    for item in values:
        proxy = _valid_youtube_proxy(item)
        if proxy and proxy not in pool:
            pool.append(proxy)
    return pool


def _pick_youtube_proxy() -> str | None:
    """Choose the least-used healthy proxy; if all are burned, the one recovering first."""
    pool = _youtube_proxy_pool()
    if not pool:
        return None
    now = time.monotonic()
    with YOUTUBE_PROXY_LOCK:
        healthy = [item for item in pool if YOUTUBE_PROXY_BURNED.get(item, 0.0) <= now]
        if healthy:
            choice = min(healthy, key=lambda item: YOUTUBE_PROXY_USE_COUNT.get(item, 0))
        else:
            choice = min(pool, key=lambda item: YOUTUBE_PROXY_BURNED.get(item, 0.0))
        YOUTUBE_PROXY_USE_COUNT[choice] = YOUTUBE_PROXY_USE_COUNT.get(choice, 0) + 1
    return choice


def _youtube_proxy() -> str | None:
    """Proxy bound to this operation (so extraction, download and preview share one IP)."""
    bound = getattr(YOUTUBE_LOCAL, "proxy", None)
    if bound:
        return bound
    pool = _youtube_proxy_pool()
    if not pool:
        return None
    now = time.monotonic()
    with YOUTUBE_PROXY_LOCK:
        healthy = [item for item in pool if YOUTUBE_PROXY_BURNED.get(item, 0.0) <= now]
    return (healthy or pool)[0]



from petik_core.host_security import _is_trusted_public_host
from petik_core.ops_diag import (
    _OPS_DIAG_LOCK,
    _OPS_DIAG_MAX,
    _OPS_DIAG_RING,
    _OPS_LOGGER,
    _get_ops_diag_recent,
    _log_ops_exception,
    _sanitize_ops_message,
)
from petik_core.warp import (
    WARP_STATE_DIR,
    _warp_rotation_status as _core_warp_rotation_status,
    _warp_signal as _core_warp_signal,
)


def _warp_signal(name: str) -> None:
    _core_warp_signal(name, state_dir=WARP_STATE_DIR)


def _warp_rotation_status() -> dict:
    return _core_warp_rotation_status(state_dir=WARP_STATE_DIR)


def _burn_youtube_proxy(proxy: str | None) -> None:
    if not proxy:
        return
    with YOUTUBE_PROXY_LOCK:
        YOUTUBE_PROXY_BURNED[proxy] = time.monotonic() + YOUTUBE_PROXY_BURN_SECONDS
    match = re.fullmatch(r"socks5h?://127\.0\.0\.1:(\d{2,5})", proxy)
    if match:
        _warp_signal(f"rotate-{match.group(1)}")
    try:
        _bgutil_invalidate_tokens()
    except Exception as exc:
        _log_ops_exception("bgutil.invalidate", exc)


def _youtube_proxy_health() -> dict:
    pool = _youtube_proxy_pool()
    now = time.monotonic()
    with YOUTUBE_PROXY_LOCK:
        burned = [max(0, int(round(YOUTUBE_PROXY_BURNED.get(item, 0.0) - now))) for item in pool]
    healthy = sum(1 for value in burned if value <= 0)
    return {"poolSize": len(pool), "healthy": healthy, "burnedRemainingSeconds": [v for v in burned if v > 0]}


def _youtube_has_healthy_proxy(exclude: str | None = None) -> bool:
    pool = [item for item in _youtube_proxy_pool() if item != exclude]
    now = time.monotonic()
    with YOUTUBE_PROXY_LOCK:
        return any(YOUTUBE_PROXY_BURNED.get(item, 0.0) <= now for item in pool)


def _youtube_is_blocked_error(exc: BaseException) -> bool:
    code = _youtube_error_code(str(exc))
    text = str(exc).lower()
    return code in {"http_429", "bot_check"} or "http error 429" in text or "429" in text and "youtube" in text


def _with_youtube_rotation(operation, prefer_proxy: str | None = None):
    """Run a YouTube operation; on 429/anti-bot, burn this proxy and retry on another.

    Without a proxy pool this is a plain call. Each retry uses a different WARP
    tunnel (different Cloudflare identity), so switching videos no longer waits
    for a long global cooldown while another tunnel is still healthy.
    """
    _warp_signal("active")
    pool = _youtube_proxy_pool()
    if not pool:
        return operation()
    attempts = min(len(pool), YOUTUBE_ROTATION_MAX_ATTEMPTS)
    last_error: BaseException | None = None
    for attempt in range(attempts):
        proxy = None
        if attempt == 0 and prefer_proxy and prefer_proxy in pool:
            with YOUTUBE_PROXY_LOCK:
                if YOUTUBE_PROXY_BURNED.get(prefer_proxy, 0.0) <= time.monotonic():
                    proxy = prefer_proxy
        proxy = proxy or _pick_youtube_proxy()
        YOUTUBE_LOCAL.proxy = proxy
        try:
            return operation()
        except Exception as exc:
            last_error = exc
            if not _youtube_is_blocked_error(exc):
                raise
            _burn_youtube_proxy(proxy)
            if attempt >= attempts - 1 or not _youtube_has_healthy_proxy():
                raise
            time.sleep(1.0)
        finally:
            YOUTUBE_LOCAL.proxy = None
    if last_error:
        raise last_error
    return operation()


def _youtube_proxy_kind() -> str | None:
    pool = _youtube_proxy_pool()
    if not pool:
        return None
    local = all((urlparse(item).hostname or "").lower() in {"127.0.0.1", "localhost"} for item in pool)
    return "warp" if local and os.getenv("YOUTUBE_WARP_ACTIVE") == "1" else "custom"


class _HttpxUpstream:
    """Minimal urllib-like response wrapper so /api/preview can stream through a proxy."""

    def __init__(self, url: str, headers: dict, proxy: str, timeout: float = 30.0):
        self._client = httpx.Client(proxy=proxy, timeout=httpx.Timeout(timeout, connect=15.0), follow_redirects=False)
        self._response = None
        try:
            current = url
            for _ in range(6):
                _validate_public_web_url_static(urlparse(current))
                request = self._client.build_request("GET", current, headers=headers)
                resp = self._client.send(request, stream=True)
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    resp.close()
                    if not location:
                        raise RuntimeError("Upstream mengirim pengalihan tanpa alamat tujuan.")
                    current = urljoin(current, location)
                    continue
                self._response = resp
                break
            if self._response is None:
                raise RuntimeError("Terlalu banyak pengalihan pada sumber pratinjau.")
        except Exception:
            if self._response is not None:
                try:
                    self._response.close()
                except Exception:
                    pass
            self._client.close()
            raise
        self.status = self._response.status_code
        self.headers = self._response.headers
        self._iter = self._response.iter_raw(256 * 1024)
        self._buffer = b""

    def read(self, size: int = 262144) -> bytes:
        if self._buffer:
            chunk, self._buffer = self._buffer[:size], self._buffer[size:]
            return chunk
        try:
            return next(self._iter)
        except StopIteration:
            return b""

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._client.close()

YOUTUBE_RATE_LOCK = threading.Lock()
YOUTUBE_NETWORK_PROBE_LOCK = threading.Lock()
YOUTUBE_INFO_CACHE: dict[str, tuple[dict, float]] = {}
youtube_last_attempt_monotonic = 0.0
youtube_cooldown_until_monotonic = 0.0
youtube_429_count = 0
youtube_network_probe_last_monotonic = 0.0
YOUTUBE_DIAGNOSTICS_LOCK = threading.Lock()
YOUTUBE_DIAGNOSTICS = {
    "lastOutcome": "not-run",
    "lastStage": "not-started",
    "lastErrorStage": None,
    "lastErrorEvent": None,
    "stageEvents": [],
    "providerAttemptEvents": [],
    "providerEventBaseline": 0,
    "attemptedClients": [],
    "clientOutcomes": [],
    "providerAdvertised": None,
    "providerNames": [],
    "tokenGenerationObserved": False,
    "providerTelemetryAvailable": False,
    "providerRequestCount": 0,
    "providerHttpSuccessCount": 0,
    "providerHttpFailureCount": 0,
    "providerTokenResponseCount": 0,
    "providerLastStatusCode": None,
    "providerLastRequestAt": None,
    "providerLastTokenResponseAt": None,
    "providerRequestBaseline": 0,
    "providerTokenResponseBaseline": 0,
    "providerRequestsThisAttempt": 0,
    "providerTokenResponsesThisAttempt": 0,
    "lastStrategy": None,
    "hlsFormatsObserved": False,
    "rootCauseHint": None,
    "lastErrorCode": None,
    "attemptId": None,
    "attemptStartedAt": None,
    "errorEvents": [],
    "httpStatus": None,
    "http429Observed": False,
    "lastHttp429Client": None,
    "lastHttp429Stage": None,
    "lastHttp429At": None,
    "cooldownRemainingSeconds": 0,
    "infoCacheHit": False,
    "providerMode": "bgutil",
    "updatedAt": None,
}
youtube_client_cache: dict[str, tuple[str, float]] = {}
# v1.31: the old single YOUTUBE_ATTEMPT_LOCK was held for the whole extraction *and*
# download, which serialised YouTube downloads to one at a time and made inspections
# wait behind them. Now: PACING_LOCK only covers the short cooldown/spacing gate,
# INSPECT_LOCK serialises inspections among themselves and is never taken by downloads.
YOUTUBE_PACING_LOCK = threading.Lock()
YOUTUBE_INSPECT_LOCK = threading.Lock()
YOUTUBE_ATTEMPT_LOCK = YOUTUBE_INSPECT_LOCK  # backward-compatible alias
YOUTUBE_JOBS_LOCK = threading.Lock()
YOUTUBE_ACTIVE_JOBS: dict[str, dict] = {}
YOUTUBE_JOB_COUNTERS = {"started": 0, "succeeded": 0, "failed": 0}
YOUTUBE_JOB_STALE_SECONDS = max(300, int(os.getenv("YOUTUBE_JOB_STALE_SECONDS", "3600") or 3600))
YOUTUBE_TOKEN_RECOVERY_MAX = max(0, min(2, int(os.getenv("YOUTUBE_TOKEN_RECOVERY_MAX", "1") or 0)))
YOUTUBE_TOKEN_RECOVERY = {"attempts": 0, "succeeded": 0, "failed": 0, "unsupported": False, "lastOutcome": None}
YOUTUBE_COOKIE_LOCK = threading.Lock()
YOUTUBE_COOKIE_PATH = TEMP_ROOT / "youtube-cookies.txt"


def _base_url(request: Request) -> str:
    # Download tokens are kept in this process's memory. On Render, prefer
    # this exact service's generated hostname so a shared/stale PUBLIC_BASE_URL
    # cannot send the browser to the other Petik service and produce HTTP 404.
    configured = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_BASE_URL")
    if configured:
        return configured.rstrip("/")
    fallback_netloc = re.sub(r"[^A-Za-z0-9.\-:\[\]]+", "", str(request.url.netloc or ""))
    candidates = [
        (request.headers.get("x-forwarded-host") or "").split(",", 1)[0].strip(),
        (request.headers.get("host") or "").split(",", 1)[0].strip(),
    ]
    host = ""
    for raw_host in candidates:
        cleaned = re.sub(r"[^A-Za-z0-9.\-:\[\]]+", "", raw_host)
        if cleaned and _is_trusted_public_host(cleaned, fallback_netloc):
            host = cleaned
            break
    if not host:
        host = fallback_netloc or "localhost"
    raw_proto = request.headers.get("x-forwarded-proto", "https").split(",", 1)[0].strip().lower()
    proto = raw_proto if raw_proto in {"http", "https"} else "https"
    return f"{proto}://{host}".rstrip("/")


TRUST_CF_CONNECTING_IP = os.getenv("TRUST_CF_CONNECTING_IP", "0").strip().lower() in {"1", "true", "yes"}
TRUSTED_PROXY_HOPS = max(1, min(10, int(os.getenv("TRUSTED_PROXY_HOPS", "1") or 1)))
RATE_LIMIT_MAX_KEYS = 10_000


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    cf_ip = request.headers.get("cf-connecting-ip", "").strip() if TRUST_CF_CONNECTING_IP else ""
    forwarded_ip = ""
    if forwarded:
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        if parts:
            idx = max(0, len(parts) - max(1, TRUSTED_PROXY_HOPS))
            forwarded_ip = parts[idx]
    return (cf_ip or forwarded_ip or (request.client.host if request.client else "unknown"))[:80]


def _prune_rate_bucket(bucket: dict[str, deque[float]], now: float, window: int) -> None:
    if len(bucket) < 1000:
        return
    for k in list(bucket.keys()):
        q = bucket.get(k)
        if q is None:
            continue
        while q and now - q[0] > window:
            q.popleft()
        if not q:
            bucket.pop(k, None)
    while len(bucket) > RATE_LIMIT_MAX_KEYS:
        bucket.pop(next(iter(bucket)), None)


def _rate_limited(key: str) -> bool:
    now = time.time()
    with state_lock:
        _prune_rate_bucket(rate_events, now, RATE_LIMIT_WINDOW)
        q = rate_events[key]
        while q and now - q[0] > RATE_LIMIT_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT_COUNT:
            return True
        q.append(now)
        return False


def _preview_rate_limited(key: str) -> bool:
    now = time.time()
    with state_lock:
        _prune_rate_bucket(preview_rate_events, now, RATE_LIMIT_WINDOW)
        q = preview_rate_events[key]
        while q and now - q[0] > RATE_LIMIT_WINDOW:
            q.popleft()
        if len(q) >= PREVIEW_RATE_COUNT:
            return True
        q.append(now)
        return False


def _progress_rate_limited(key: str) -> bool:
    now = time.time()
    with state_lock:
        _prune_rate_bucket(progress_rate_events, now, RATE_LIMIT_WINDOW)
        q = progress_rate_events[key]
        while q and now - q[0] > RATE_LIMIT_WINDOW:
            q.popleft()
        if len(q) >= PROGRESS_RATE_COUNT:
            return True
        q.append(now)
        return False


def _cleanup_expired() -> None:
    now = time.time()
    expired_dirs: list[Path] = []
    with state_lock:
        expired = [token for token, (_, _, expiry) in active_files.items() if expiry <= now]
        for token in expired:
            path, _, _ = active_files.pop(token)
            expired_dirs.append(path.parent)
        expired_streams = [token for token, meta in active_streams.items() if float(meta.get("expiry") or 0) <= now]
        for token in expired_streams:
            active_streams.pop(token, None)
    for folder in expired_dirs:
        shutil.rmtree(folder, ignore_errors=True)
    # A download may legitimately run near the one-hour media-duration cap.
    # Keep abandoned in-progress folders longer than that cap before pruning.
    cutoff = now - max(FILE_TTL_SECONDS * 2, MAX_DURATION_SECONDS + 3600)
    try:
        entries = list(TEMP_ROOT.iterdir())
    except OSError:
        entries = []
    for folder in entries:
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _temp_root_usage_bytes() -> int:
    total = 0
    try:
        for item in TEMP_ROOT.rglob("*"):
            try:
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _enforce_temp_disk_quota(reserve_bytes: int = 0) -> None:
    """Keep TEMP_ROOT within MAX_TEMP_TOTAL_BYTES by evicting oldest active_files (LRU)."""
    _cleanup_expired()
    limit = max(1, MAX_TEMP_TOTAL_BYTES)
    usage = _temp_root_usage_bytes()
    while usage + max(0, reserve_bytes) > limit:
        evicted_dir: Path | None = None
        evicted_bytes = 0
        with state_lock:
            if not active_files:
                break
            oldest_token = min(active_files.items(), key=lambda item: item[1][2])[0]
            path, _, _ = active_files.pop(oldest_token)
            evicted_dir = path.parent
        if evicted_dir is None:
            break
        try:
            for item in evicted_dir.rglob("*"):
                if item.is_file() and not item.is_symlink():
                    evicted_bytes += item.stat().st_size
        except OSError:
            pass
        shutil.rmtree(evicted_dir, ignore_errors=True)
        usage = max(0, usage - evicted_bytes) if evicted_bytes > 0 else _temp_root_usage_bytes()


_BLOCKED_WEB_SUFFIXES = (
    ".localhost", ".local", ".internal", ".localdomain",
    ".home.arpa", ".arpa", ".lan", ".corp", ".intranet", ".test",
)


def _is_public_ip(ip_obj) -> bool:
    return bool(
        ip_obj.is_global
        and not ip_obj.is_multicast
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def _validate_public_web_url_static(parsed) -> None:
    """Static SSRF guard for generic web URLs (scheme, port, hostname, literal IP)."""
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Gunakan tautan http/https publik yang valid.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Port tautan tidak valid.") from exc
    if port is not None and port not in (80, 443):
        raise ValueError("Tautan web umum hanya mendukung port standar HTTP/HTTPS (80/443).")
    host = parsed.hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_WEB_SUFFIXES):
        raise ValueError("Alamat lokal/internal tidak diperbolehkan.")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if not _is_public_ip(addr):
            raise ValueError("Alamat IP privat, lokal, atau khusus tidak diperbolehkan.")
        return
    if "." not in host or any(not label or len(label) > 63 for label in host.split(".")):
        raise ValueError("Nama domain tautan web tidak valid.")


def _assert_public_host_dns(url: str) -> None:
    """Resolve hostname and verify every returned IP is globally routable (anti-SSRF)."""
    parsed = urlparse(url)
    _validate_public_web_url_static(parsed)
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if not _is_public_ip(addr):
            raise ValueError("Alamat IP privat, lokal, atau khusus tidak diperbolehkan.")
        return
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Domain tautan web tidak dapat dihubungi atau gagal diresolusi DNS.") from exc
    if not infos:
        raise ValueError("Domain tautan web tidak memiliki alamat IP publik.")
    for info in infos:
        ip_text = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_text.split("%", 1)[0])
        except ValueError as exc:
            raise ValueError("Alamat IP hasil resolusi DNS tidak valid.") from exc
        if not _is_public_ip(ip_obj):
            raise ValueError("Alamat tujuan mengarah ke jaringan privat/lokal dan diblokir demi keamanan.")


class _SafeWebRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ensure every HTTP redirect during generic web preview stays on public hosts/ports."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, newurl)
        _assert_public_host_dns(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _resolve_safe_web_url(url: str) -> str:
    """Validate DNS and any HTTP redirect hops with _SafeWebRedirectHandler before yt-dlp."""
    _assert_public_host_dns(url)
    opener = urllib.request.build_opener(_SafeWebRedirectHandler())
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}
    for method, extra_headers in (("HEAD", headers), ("GET", {**headers, "Range": "bytes=0-0"})):
        req = urllib.request.Request(url, headers=extra_headers, method=method)
        try:
            with opener.open(req, timeout=8) as resp:
                final_url = resp.geturl() or url
                _assert_public_host_dns(final_url)
                return final_url
        except ValueError:
            raise
        except urllib.error.HTTPError as exc:
            try:
                final_url = exc.geturl() or url
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            _assert_public_host_dns(final_url)
            if method == "HEAD" and exc.code in {405, 501}:
                continue
            return final_url
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ValueError):
                raise exc.reason
            return url
        except Exception:
            return url
    return url


def _unwrap_share_and_google_url(raw_url: str) -> str:
    """Extract the first http(s) URL from pasted share text and unwrap Google
    redirect / AMP wrapper links (e.g. google.com/url?q=... or /amp/s/...)."""
    text = (raw_url or "").strip().strip("\"'")
    if not text:
        return ""
    if not re.match(r"^https?://", text, re.I):
        m = re.search(r"https?://[^\s<>\"']+", text, re.I)
        if m:
            text = m.group(0).rstrip(".,;:!?)]}\"'")
    for _ in range(2):
        if not re.match(r"^https?://", text, re.I):
            break
        p = urlparse(text)
        host = (p.hostname or "").lower().rstrip(".")
        is_google = bool(re.fullmatch(r"(?:[a-z0-9-]+\.)*google\.[a-z.]{2,10}", host))
        if not is_google:
            break
        qs = parse_qs(p.query)
        target = None
        for key in ("q", "url", "u", "uddg"):
            vals = qs.get(key)
            if vals and re.match(r"^https?://", vals[0].strip(), re.I):
                target = vals[0].strip()
                break
        if not target and (p.path or "").startswith("/amp/s/"):
            rest = (p.path or "")[len("/amp/s/"):].lstrip("/")
            if rest:
                target = "https://" + rest + (f"?{p.query}" if p.query else "")
        elif not target and (p.path or "").startswith("/amp/"):
            rest = (p.path or "")[len("/amp/"):].lstrip("/")
            if rest and "." in rest.split("/")[0]:
                target = "https://" + rest + (f"?{p.query}" if p.query else "")
        if not target:
            break
        text = target
    return text


def _normalise_and_validate(raw_url: str) -> tuple[str, str]:
    value = _unwrap_share_and_google_url(raw_url)
    if not value or len(value) > 2048:
        raise ValueError("Tautan kosong atau terlalu panjang.")
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", value) and not re.match(r"^https?://", value, re.I):
        raise ValueError("Gunakan tautan http/https yang valid.")
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Gunakan tautan http/https yang valid.")
    host = parsed.hostname.lower().rstrip(".")
    known_host = any(host == allowed or host.endswith("." + allowed) for allowed in HOSTS)

    path = parsed.path or "/"
    platform = "web"
    if known_host:
        if host == "t.me" or host.endswith(".t.me") or host == "telegram.me":
            platform = "telegram"
            match = re.fullmatch(r"/(?:s/)?([A-Za-z0-9_]{3,})/(\d+)/?", path)
            if not match or match.group(1).lower() == "c":
                raise ValueError("Telegram hanya mendukung tautan postingan channel publik, misalnya t.me/channel/123.")
            value = f"https://t.me/{match.group(1)}/{match.group(2)}"
        elif host == "threads.net" or host.endswith(".threads.net") or host == "threads.com" or host.endswith(".threads.com"):
            platform = "threads"
            if not re.search(r"/(?:@[^/]+/post/[^/?#]+|t/[^/?#]+|share/[^/?#]+)", path):
                raise ValueError("Tautan Threads harus mengarah ke postingan publik.")
        elif host == "reddit.com" or host.endswith(".reddit.com") or host == "redd.it":
            platform = "reddit"
        elif host == "vimeo.com" or host.endswith(".vimeo.com"):
            platform = "vimeo"
        elif host == "pinterest.com" or host.endswith(".pinterest.com") or host == "pin.it":
            platform = "pinterest"
        elif host == "soundcloud.com" or host.endswith(".soundcloud.com"):
            platform = "soundcloud"
        elif host == "spotify.link" or host == "spotify.com" or host.endswith(".spotify.com"):
            platform = "spotify"
        elif host == "apple.co" or host.endswith(".apple.co") or host == "music.apple.com" or host.endswith(".music.apple.com") or host == "itunes.apple.com" or host.endswith(".itunes.apple.com"):
            platform = "applemusic"
        elif host == "youtube.com" or host.endswith(".youtube.com") or host in {"youtu.be", "youtube-nocookie.com"}:
            platform = "youtube"
        elif host == "instagram.com" or host.endswith(".instagram.com") or host == "instagr.am":
            platform = "instagram"
        elif host == "facebook.com" or host.endswith(".facebook.com") or host in {"fb.watch", "fb.com", "fb.me"}:
            platform = "facebook"
        elif host == "tiktok.com" or host.endswith(".tiktok.com"):
            platform = "tiktok"
        elif host in {"x.com", "twitter.com"} or host.endswith(".twitter.com"):
            platform = "twitter"
        elif host == "snapchat.com" or host.endswith(".snapchat.com"):
            platform = "snapchat"
        elif host == "dailymotion.com" or host.endswith(".dailymotion.com") or host == "dai.ly":
            platform = "dailymotion"
        elif host == "linkedin.com" or host.endswith(".linkedin.com") or host == "lnkd.in":
            platform = "linkedin"
        elif host == "twitch.tv" or host.endswith(".twitch.tv"):
            platform = "twitch"
        elif host == "bsky.app" or host.endswith(".bsky.app"):
            platform = "bluesky"
        elif host == "bilibili.com" or host.endswith(".bilibili.com") or host == "b23.tv" or host == "bilibili.tv" or host.endswith(".bilibili.tv"):
            platform = "bilibili"
        elif host == "streamable.com" or host.endswith(".streamable.com"):
            platform = "streamable"
    else:
        if SERVICE_ROLE == "youtube":
            raise ValueError("Server ini khusus YouTube. Platform lain ditangani server sosmed Petik.")
        _validate_public_web_url_static(parsed)
        platform = "web"

    # Pemisahan server: YouTube hanya di instans YouTube, sisanya (termasuk web umum) di instans sosmed.
    if SERVICE_ROLE == "social" and platform == "youtube":
        raise ValueError("Tautan YouTube ditangani server khusus YouTube Petik, bukan server ini.")
    if SERVICE_ROLE == "youtube" and platform != "youtube":
        raise ValueError("Server ini khusus YouTube. Platform lain ditangani server sosmed Petik.")
    return value, platform


def _safe_filename(info: dict, suffix: str) -> str:
    title = str(info.get("title") or info.get("id") or "petik")
    title = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" .")[:100] or "petik"
    safe_suffix = re.sub(r"[^a-z0-9]+", "", suffix.lower()) or "bin"
    return f"{title}.{safe_suffix}"


BGUTIL_PROVIDER_DEFAULT_URL = "http://127.0.0.1:4416"
BGUTIL_PROVIDER_VERSION = "2.0.2"
YOUTUBE_WPC_PACKAGE_VERSION = "1.1.2"


def _wpc_browser_path() -> str | None:
    """Return an explicitly configured or discoverable Chrome/Chromium binary."""
    configured = os.getenv("YOUTUBE_WPC_BROWSER_PATH", "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    for command in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(command)
        if found:
            return found
    return None


def _wpc_status() -> dict:
    """Report whether WPC can actually launch; the package auto-registers in yt-dlp."""
    installed = _package_available("yt-dlp-getpot-wpc")
    browser_path = _wpc_browser_path()
    try:
        from importlib.metadata import version as package_version
        installed_version = package_version("yt-dlp-getpot-wpc") if installed else None
    except Exception:
        installed_version = None
    requested = os.getenv("YOUTUBE_WPC_ENABLED", "0").strip() == "1"
    version_matches = installed_version == YOUTUBE_WPC_PACKAGE_VERSION
    runtime_available = bool(installed and version_matches and browser_path)
    runtime_enabled = bool(requested and runtime_available)
    return {
        "requested": requested,
        "pluginInstalled": installed,
        "pluginVersion": installed_version,
        "versionMatches": version_matches,
        "expectedPluginVersion": YOUTUBE_WPC_PACKAGE_VERSION,
        "browserAvailable": bool(browser_path),
        "browserPath": browser_path,
        "runtimeAvailable": runtime_available,
        "runtimeEnabled": runtime_enabled,
        "configuredAndReady": runtime_enabled,
        "providerAutoDiscovered": installed,
        "providerMode": os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower(),
    }


def _bgutil_provider_status() -> dict:
    """Check BgUtils directly and the loopback telemetry proxy, if available."""
    enabled = os.getenv("BGUTIL_POT_PROVIDER_ENABLED", "1").strip() == "1"
    base_url = (os.getenv("BGUTIL_POT_PROVIDER_URL") or BGUTIL_PROVIDER_DEFAULT_URL).strip().rstrip("/")
    telemetry_url = (os.getenv("BGUTIL_TELEMETRY_URL") or "http://127.0.0.1:4417").strip().rstrip("/")
    plugin_version = None
    try:
        from importlib.metadata import version as package_version
        plugin_version = package_version("bgutil-ytdlp-pot-provider")
    except Exception:
        plugin_version = None

    server_version = None
    server_uptime = None
    server_available = False
    telemetry = None
    telemetry_available = False
    if enabled:
        try:
            request = urllib.request.Request(
                f"{base_url}/ping",
                headers={"User-Agent": "Petik-Health/1.25.0"},
            )
            with urllib.request.urlopen(request, timeout=1.2) as response:
                payload = json.loads(response.read(4096).decode("utf-8", errors="replace"))
            if isinstance(payload, dict) and payload.get("version"):
                server_version = str(payload.get("version"))[:40]
                server_uptime = payload.get("server_uptime")
                server_available = True
        except Exception as exc:
            _log_ops_exception("bgutil.ping", exc)
        try:
            request = urllib.request.Request(
                f"{telemetry_url}/stats",
                headers={"User-Agent": "Petik-Health/1.25.0"},
            )
            with urllib.request.urlopen(request, timeout=0.8) as response:
                candidate = json.loads(response.read(4096).decode("utf-8", errors="replace"))
            required = {"requestCount", "httpSuccessCount", "httpFailureCount", "tokenResponseCount", "lastEventId"}
            if isinstance(candidate, dict) and required.issubset(candidate):
                telemetry = candidate
                telemetry_available = True
        except Exception as exc:
            _log_ops_exception("bgutil.telemetry", exc)

    plugin_matches = plugin_version == BGUTIL_PROVIDER_VERSION
    server_matches = server_version == BGUTIL_PROVIDER_VERSION
    return {
        "enabled": enabled,
        "ready": bool(enabled and server_available and plugin_matches and server_matches),
        "serverAvailable": server_available,
        "pluginVersion": plugin_version,
        "serverVersion": server_version,
        "serverUptimeSeconds": server_uptime,
        "expectedVersion": BGUTIL_PROVIDER_VERSION,
        "baseUrl": base_url,
        "clientBaseUrl": telemetry_url if telemetry_available else base_url,
        "telemetryAvailable": telemetry_available,
        "telemetry": telemetry or {},
    }


_YOUTUBE_COOKIE_USERS: set[int] = set()
_YOUTUBE_COOKIE_HASH: str | None = None
_YOUTUBE_COOKIE_PATH_WRITTEN: Path | None = None


def _youtube_cookies_file() -> str | None:
    """Materialize optional Netscape cookies supplied through a secret env var.

    The cookie value is never returned by health endpoints or written to logs.
    It is written atomically via temp file + os.replace with owner-only permissions.
    """
    global _YOUTUBE_COOKIE_HASH, _YOUTUBE_COOKIE_PATH_WRITTEN
    encoded = "".join(os.getenv("YOUTUBE_COOKIES_B64", "").split())
    if not encoded:
        return None
    if len(encoded) > 2_000_000:
        raise RuntimeError("YOUTUBE_COOKIES_B64 terlalu besar (maksimal 1,5 MB setelah decode).")
    with YOUTUBE_COOKIE_LOCK:
        try:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > 1_500_000:
                raise ValueError("cookie file too large")
            content = raw.decode("utf-8-sig")
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise RuntimeError("YOUTUBE_COOKIES_B64 tidak valid. Gunakan file cookies format Netscape yang di-Base64.") from exc
        lines = [line for line in content.splitlines() if line and (not line.startswith("#") or line.startswith("#HttpOnly_"))]
        if not any(len(line.split("\t")) >= 7 for line in lines):
            raise RuntimeError("File cookies YouTube bukan format Netscape yang valid.")
        content_hash = hashlib.sha256(raw).hexdigest()
        target_path = Path(YOUTUBE_COOKIE_PATH)
        if not (
            _YOUTUBE_COOKIE_HASH == content_hash
            and _YOUTUBE_COOKIE_PATH_WRITTEN == target_path
            and target_path.is_file()
        ):
            target_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".yt-cookies-", suffix=".tmp", dir=str(target_path.parent))
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, str(target_path))
                os.chmod(str(target_path), 0o600)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            _YOUTUBE_COOKIE_HASH = content_hash
            _YOUTUBE_COOKIE_PATH_WRITTEN = target_path
        _YOUTUBE_COOKIE_USERS.add(threading.get_ident())
        return str(target_path)


def _youtube_cookie_configured() -> bool:
    return bool(os.getenv("YOUTUBE_COOKIES_B64", "").strip())


def _cleanup_youtube_cookie_file() -> None:
    """Remove the ephemeral materialized cookie jar after the last active YouTube job finishes."""
    global _YOUTUBE_COOKIE_HASH, _YOUTUBE_COOKIE_PATH_WRITTEN
    with YOUTUBE_COOKIE_LOCK:
        _YOUTUBE_COOKIE_USERS.discard(threading.get_ident())
        if _YOUTUBE_COOKIE_USERS:
            return
        _YOUTUBE_COOKIE_HASH = None
        _YOUTUBE_COOKIE_PATH_WRITTEN = None
        try:
            Path(YOUTUBE_COOKIE_PATH).unlink(missing_ok=True)
        except OSError:
            pass


def _update_youtube_diagnostics(**updates) -> None:
    with YOUTUBE_DIAGNOSTICS_LOCK:
        YOUTUBE_DIAGNOSTICS.update(updates)
        YOUTUBE_DIAGNOSTICS["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _youtube_http_status(message: str) -> int | None:
    """Extract only a numeric HTTP status from an yt-dlp error string."""
    match = re.search(r"(?:http\s+error|status\s+code|http\s+status)\s*[:=]?\s*(\d{3})", str(message or ""), re.I)
    if match:
        status = int(match.group(1))
        return status if 100 <= status <= 599 else None
    match = re.search(r"\b(403|429|500|502|503|504)\s*[: ]", str(message or ""), re.I)
    return int(match.group(1)) if match else None


def _youtube_error_code(message: str) -> str:
    lowered = str(message or "").lower()
    if "sign in to confirm" in lowered or "confirm you're not a bot" in lowered or "confirm you’re not a bot" in lowered:
        return "bot_check"
    if any(term in lowered for term in (
        "n challenge", "nsig extraction failed", "challenge solving failed", "unable to solve",
        "js challenge", "javascript challenge", "jsc provider", "no js runtime", "js runtime",
    )):
        return "js_challenge"
    if "po token" in lowered or "bgutil" in lowered or "botguard" in lowered:
        return "po_token"
    http_status = _youtube_http_status(message)
    if http_status == 429:
        return "http_429"
    if http_status in {500, 502, 503, 504}:
        return "http_5xx"
    if http_status == 403 or "http error 403" in lowered or "403: forbidden" in lowered:
        return "http_403"
    if "no hls formats" in lowered or "no hls format" in lowered:
        return "no_hls_formats"
    if any(term in lowered for term in ("no formats", "no video formats", "requested format is not available", "no downloadable formats", "format yang dapat diunduh", "format non-hls", "sabr", "m3u8")):
        return "no_downloadable_formats"
    if "login_required" in lowered or "sign in" in lowered or "login" in lowered:
        return "login_required"
    if "timed out" in lowered or "timeout" in lowered:
        return "timeout"
    return "extractor_error"


def _youtube_rate_control_snapshot() -> dict:
    now = time.monotonic()
    with YOUTUBE_RATE_LOCK:
        cooldown = max(0, int(round(youtube_cooldown_until_monotonic - now)))
    return {
        "minimumAttemptIntervalSeconds": YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS,
        "clientFallbackIntervalSeconds": YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS,
        "cooldownSeconds": YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS,
        "cooldownRemainingSeconds": cooldown,
        "sleepBetweenExtractorRequestsSeconds": YOUTUBE_SLEEP_INTERVAL_REQUESTS,
        "inspectCacheTtlSeconds": YOUTUBE_INFO_CACHE_TTL_SECONDS,
    }


def _activate_youtube_cooldown(client: str | None, stage: str | None) -> None:
    global youtube_cooldown_until_monotonic, youtube_429_count
    now = time.monotonic()
    bound = getattr(YOUTUBE_LOCAL, "proxy", None)
    if bound and len(_youtube_proxy_pool()) > 1:
        _burn_youtube_proxy(bound)
        if _youtube_has_healthy_proxy(exclude=bound):
            # Another tunnel is healthy: rotate instead of freezing all of YouTube.
            with YOUTUBE_RATE_LOCK:
                youtube_429_count += 1
            _update_youtube_diagnostics(
                http429Observed=True, lastHttp429Client=client, lastHttp429Stage=stage,
                lastHttp429At=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                lastErrorCode="http_429", lastErrorEvent="http_429",
                lastErrorStage=stage or "http_429", httpStatus=429,
            )
            return
    with YOUTUBE_RATE_LOCK:
        youtube_cooldown_until_monotonic = max(
            youtube_cooldown_until_monotonic, now + YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS
        )
        youtube_429_count += 1
    _update_youtube_diagnostics(
        http429Observed=True,
        lastHttp429Client=client,
        lastHttp429Stage=stage,
        lastHttp429At=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        lastErrorCode="http_429",
        lastErrorEvent="http_429",
        lastErrorStage=stage or "http_429",
        httpStatus=429,
    )


def _youtube_fallback_pause() -> None:
    """Space distinct client attempts; the 429 path never reaches this pause."""
    if YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS > 0:
        time.sleep(YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS)


def _youtube_request_gate(*, allow_recent_inspect_followup: bool = False) -> None:
    """Honor cooldown and spacing; permit one immediate save after a fresh inspect."""
    global youtube_last_attempt_monotonic
    now = time.monotonic()
    with YOUTUBE_RATE_LOCK:
        remaining = youtube_cooldown_until_monotonic - now
        if remaining > 0:
            wait_for = 0.0
        else:
            wait_for = 0.0 if allow_recent_inspect_followup else max(
                0.0, YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS - (now - youtube_last_attempt_monotonic)
            )
    if remaining > 0:
        seconds = max(1, int(round(remaining)))
        _update_youtube_diagnostics(
            lastOutcome="cooldown-blocked", lastStage="rate_limit_cooldown",
            lastErrorCode="http_429", lastErrorEvent="http_429", lastErrorStage="rate_limit_cooldown",
            httpStatus=429, cooldownRemainingSeconds=seconds,
        )
        raise RuntimeError(f"YouTube HTTP Error 429: permintaan ditahan sementara selama cooldown ({seconds} detik tersisa).")
    if wait_for > 0:
        time.sleep(wait_for)
    with YOUTUBE_RATE_LOCK:
        now = time.monotonic()
        remaining = youtube_cooldown_until_monotonic - now
        if remaining > 0:
            seconds = max(1, int(round(remaining)))
            _update_youtube_diagnostics(
                lastOutcome="cooldown-blocked", lastStage="rate_limit_cooldown",
                lastErrorCode="http_429", lastErrorEvent="http_429", lastErrorStage="rate_limit_cooldown",
                httpStatus=429, cooldownRemainingSeconds=seconds,
            )
            raise RuntimeError(f"YouTube HTTP Error 429: permintaan ditahan sementara selama cooldown ({seconds} detik tersisa).")
        youtube_last_attempt_monotonic = now
    _update_youtube_diagnostics(cooldownRemainingSeconds=0)


def _get_cached_youtube_info(url: str) -> dict | None:
    if YOUTUBE_INFO_CACHE_TTL_SECONDS <= 0:
        return None
    now = time.monotonic()
    with state_lock:
        cached = YOUTUBE_INFO_CACHE.get(url)
        if not cached:
            return None
        if cached[1] <= now:
            YOUTUBE_INFO_CACHE.pop(url, None)
            return None
        return copy.deepcopy(cached[0])


def _cache_youtube_info(url: str, info: dict) -> None:
    if YOUTUBE_INFO_CACHE_TTL_SECONDS <= 0:
        return
    now = time.monotonic()
    cap = min(YOUTUBE_INFO_CACHE_MAX, 16)
    with state_lock:
        for key, value in list(YOUTUBE_INFO_CACHE.items()):
            if value[1] <= now:
                YOUTUBE_INFO_CACHE.pop(key, None)
        YOUTUBE_INFO_CACHE[url] = (_compact_info_for_cache(info), now + YOUTUBE_INFO_CACHE_TTL_SECONDS)
        while len(YOUTUBE_INFO_CACHE) > cap:
            YOUTUBE_INFO_CACHE.pop(next(iter(YOUTUBE_INFO_CACHE)))


def _consume_youtube_inspect_cache(url: str) -> bool:
    """Allow one immediate download following a successful inspection of this URL."""
    now = time.monotonic()
    with state_lock:
        cached = YOUTUBE_INFO_CACHE.pop(url, None)
    return bool(cached and cached[1] > now)


def _youtube_safe_extractor_overrides() -> dict:
    """Read optional, allowlisted test knobs without exposing secret values."""
    result: dict = {}
    host = os.getenv("YOUTUBE_INNERTUBE_HOST", "").strip().lower()
    allowed_hosts = {"youtubei.googleapis.com", "www.youtube.com", "music.youtube.com", "studio.youtube.com"}
    if host in allowed_hosts:
        result["innertube_host"] = [host]
    key = os.getenv("YOUTUBE_INNERTUBE_KEY", "").strip()
    if key and len(key) <= 256 and re.fullmatch(r"[A-Za-z0-9._-]+", key):
        result["innertube_key"] = [key]
    raw_skip = os.getenv("YOUTUBE_PLAYER_SKIP", "")
    skip_values = [item.strip().lower() for item in raw_skip.split(",") if item.strip()]
    skip_values = [item for item in skip_values if item in {"configs", "webpage", "js", "initial_data"}]
    if skip_values:
        result["player_skip"] = sorted(set(skip_values))
    visitor_data = os.getenv("YOUTUBE_VISITOR_DATA", "").strip()
    if (
        visitor_data and len(visitor_data) <= 512
        and re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", visitor_data)
        and {"webpage", "configs"}.issubset(set(skip_values))
        and not _youtube_cookie_configured()
    ):
        result["visitor_data"] = [visitor_data]
    return result


def _youtube_extra_clients() -> list[str]:
    values = [item.strip().lower() for item in os.getenv("YOUTUBE_EXTRA_CLIENTS", "").split(",") if item.strip()]
    return list(dict.fromkeys(item for item in values if item in YOUTUBE_EXTRA_CLIENT_ALLOWLIST))


def _youtube_impersonate_target() -> str | None:
    if not HAS_CURL_CFFI:
        return None
    value = os.getenv("YOUTUBE_HTTP_IMPERSONATE", "").strip().lower()
    if re.fullmatch(r"(?:chrome|safari|firefox|edge)(?:[-_]?[0-9]{2,3})?", value):
        return value
    return None


def _youtube_diagnostics_snapshot() -> dict:
    with YOUTUBE_DIAGNOSTICS_LOCK:
        return {
            **YOUTUBE_DIAGNOSTICS,
            "attemptedClients": list(YOUTUBE_DIAGNOSTICS.get("attemptedClients") or []),
            "clientOutcomes": [dict(item) for item in (YOUTUBE_DIAGNOSTICS.get("clientOutcomes") or [])],
            "providerNames": list(YOUTUBE_DIAGNOSTICS.get("providerNames") or []),
            "stageEvents": [dict(item) for item in (YOUTUBE_DIAGNOSTICS.get("stageEvents") or [])],
            "providerAttemptEvents": [dict(item) for item in (YOUTUBE_DIAGNOSTICS.get("providerAttemptEvents") or [])],
            "errorEvents": [dict(item) for item in (YOUTUBE_DIAGNOSTICS.get("errorEvents") or [])],
        }


def _youtube_error_priority(code: str | None) -> int:
    return {
        None: 0, "extractor_error": 1, "timeout": 2, "http_5xx": 3,
        "no_downloadable_formats": 4, "no_hls_formats": 4, "http_403": 5,
        "js_challenge": 6, "po_token": 7, "login_required": 8, "bot_check": 9, "http_429": 10,
    }.get(code, 2)


def _youtube_error_event(code: str | None) -> str | None:
    return "youtube_bot_check" if code == "bot_check" else code


def _record_youtube_attempt(client: str, outcome: str, error_code: str | None = None, stage: str | None = None) -> None:
    with YOUTUBE_DIAGNOSTICS_LOCK:
        attempted = list(YOUTUBE_DIAGNOSTICS.get("attemptedClients") or [])
        if client not in attempted:
            attempted.append(client)
        outcomes = list(YOUTUBE_DIAGNOSTICS.get("clientOutcomes") or [])
        outcomes.append({
            "attemptId": YOUTUBE_DIAGNOSTICS.get("attemptId"),
            "client": client, "outcome": outcome, "errorCode": error_code, "stage": stage,
        })
        updates = {
            "attemptedClients": attempted,
            "clientOutcomes": outcomes[-12:],
            "lastOutcome": outcome,
            "lastStage": stage or YOUTUBE_DIAGNOSTICS.get("lastStage"),
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        # Keep the first meaningful failure (for example bot_check at Player API)
        # instead of replacing it with yt-dlp's later generic extractor_error wrapper.
        previous_error = YOUTUBE_DIAGNOSTICS.get("lastErrorCode")
        if error_code and _youtube_error_priority(error_code) > _youtube_error_priority(previous_error):
            updates["lastErrorCode"] = error_code
            updates["lastErrorStage"] = stage or YOUTUBE_DIAGNOSTICS.get("lastErrorStage")
            updates["lastErrorEvent"] = _youtube_error_event(error_code)
        elif outcome in {"success", "download-success"}:
            updates.update({"lastErrorCode": None, "lastErrorStage": None, "lastErrorEvent": None, "httpStatus": None})
        YOUTUBE_DIAGNOSTICS.update(updates)


def _classify_youtube_stage(message: str) -> str | None:
    """Map yt-dlp debug text to safe stage labels; never retain the raw line."""
    value = str(message or "").lower()
    if "po token providers:" in value:
        return "provider_discovery"
    if "generating a" in value and "po token" in value:
        return "po_token_generation"
    if any(term in value for term in ("n challenge", "js challenge", "javascript challenge", "challenge solving")):
        return "js_challenge"
    if value.startswith("[download]") or "downloading fragment" in value or "[hlsnative]" in value:
        return "gvs_media_download"
    if "downloading" in value and "player api json" in value:
        return "innertube_player_api"
    if "downloading" in value and "client config" in value:
        return "innertube_client_config"
    if "downloading" in value and ("initial data" in value or "initial data json" in value):
        return "youtube_initial_data"
    if "downloading" in value and ("webpage" in value or "watch page" in value):
        return "youtube_watch_page"
    if "downloading" in value and "player" in value and ("js" in value or "javascript" in value):
        return "youtube_player_script"
    if "downloading" in value and "api json" in value:
        return "innertube_api"
    if "extracting url" in value:
        return "extractor_start"
    if "formats" in value and any(term in value for term in ("available", "requested", "format")):
        return "format_selection"
    http_status = _youtube_http_status(value)
    if http_status == 429:
        return "http_429"
    if http_status in {500, 502, 503, 504}:
        return "http_5xx"
    if http_status == 403:
        return "http_403"
    return None


class _YtDlpDiagnosticLogger:
    """Capture safe provider-flow evidence without retaining raw URLs or tokens."""
    def __init__(self, client: str):
        self.client = client
        self.logger = logging.getLogger("uvicorn.error")
        self.last_stage = "extractor_start"
        self.first_error_stage: str | None = None
        self.first_error_code: str | None = None
        self.http_status: int | None = None
        self.http_429_seen = False
        self.stage_events: list[dict] = []

    def _stage(self, stage: str, *, update_current: bool = True) -> None:
        event = {
            "attemptId": YOUTUBE_DIAGNOSTICS.get("attemptId"),
            "client": self.client, "stage": stage,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.stage_events.append(event)
        self.stage_events = self.stage_events[-16:]
        with YOUTUBE_DIAGNOSTICS_LOCK:
            history = list(YOUTUBE_DIAGNOSTICS.get("stageEvents") or [])
            history.append(event)
            YOUTUBE_DIAGNOSTICS["stageEvents"] = history[-40:]
            if update_current:
                self.last_stage = stage
                YOUTUBE_DIAGNOSTICS["lastStage"] = stage
            YOUTUBE_DIAGNOSTICS["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _error(self, message: str, *, level: str) -> None:
        value = str(message or "")
        stage = _classify_youtube_stage(value)
        # A 403/5xx that follows media-download output belongs to the GVS stage; keep it.
        if stage in {"http_403", "http_5xx"} and self.last_stage == "gvs_media_download":
            stage = None
        if stage:
            self._stage(stage)
        code = _youtube_error_code(value)
        status = _youtube_http_status(value)
        if code == "bot_check":
            self._stage("youtube_bot_check", update_current=False)
        if status is not None:
            self.http_status = status
        if status == 429 or code == "http_429":
            self.http_429_seen = True
            _update_youtube_diagnostics(
                http429Observed=True, lastHttp429Client=self.client,
                lastHttp429Stage=self.last_stage,
                lastHttp429At=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
        if _youtube_error_priority(code) > _youtube_error_priority(self.first_error_code):
            self.first_error_code = code
            self.first_error_stage = self.last_stage
        event = {
            "attemptId": YOUTUBE_DIAGNOSTICS.get("attemptId"),
            "client": self.client,
            "stage": self.first_error_stage or self.last_stage,
            "errorCode": code,
            "httpStatus": status,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with YOUTUBE_DIAGNOSTICS_LOCK:
            events = list(YOUTUBE_DIAGNOSTICS.get("errorEvents") or [])
            events.append(event)
            YOUTUBE_DIAGNOSTICS["errorEvents"] = events[-20:]
            previous_error = YOUTUBE_DIAGNOSTICS.get("lastErrorCode")
            if _youtube_error_priority(code) > _youtube_error_priority(previous_error):
                YOUTUBE_DIAGNOSTICS["lastErrorCode"] = code
                YOUTUBE_DIAGNOSTICS["lastErrorStage"] = self.first_error_stage or self.last_stage
                YOUTUBE_DIAGNOSTICS["lastErrorEvent"] = _youtube_error_event(code)
                YOUTUBE_DIAGNOSTICS["httpStatus"] = status
            YOUTUBE_DIAGNOSTICS["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if level == "warning":
            if any(term in value.lower() for term in ("po token", "bot", "403", "429", "login_required", "no formats")):
                self.logger.warning("[Petik YouTube] yt_dlp_warning=%s client=%s stage=%s http=%s", code, self.client, self.first_error_stage or self.last_stage, status)
        else:
            self.logger.error("[Petik YouTube] yt_dlp_error=%s client=%s stage=%s http=%s", code, self.client, self.first_error_stage or self.last_stage, status)

    def debug(self, message):
        value = str(message or "")
        lowered = value.lower()
        stage = _classify_youtube_stage(value)
        if stage:
            self._stage(stage, update_current=(stage != "provider_discovery"))
        if "po token providers:" in lowered:
            provider_names = []
            for name in ("bgutil:http", "bgutil:script-node", "bgutil:script-deno", "wpc"):
                if name in lowered:
                    provider_names.append(name)
            _update_youtube_diagnostics(providerAdvertised=bool(provider_names), providerNames=provider_names)
            self.logger.info("[Petik YouTube] provider_registry=%s client=%s", ",".join(provider_names) or "none", self.client)
        if "generating a" in lowered and "po token" in lowered:
            _update_youtube_diagnostics(tokenGenerationObserved=True, lastStrategy=self.client, lastStage="po_token_generation")
            context = "gvs" if "gvs" in lowered else "player" if "player" in lowered else "other"
            self.logger.info("[Petik YouTube] token_generation_requested=true context=%s client=%s", context, self.client)
        elif "po token" in lowered and any(term in lowered for term in ("generated", "generation failed", "failed to generate")):
            _update_youtube_diagnostics(tokenGenerationObserved=True, lastStage="po_token_generation")
            self.logger.info("[Petik YouTube] token_provider_event=true client=%s", self.client)

    def warning(self, message):
        self._error(str(message or ""), level="warning")

    def error(self, message):
        self._error(str(message or ""), level="error")


@contextmanager
def _youtube_job(kind: str):
    """Track an in-flight YouTube job (no URL/token stored). Always unregisters."""
    job_id = secrets.token_hex(3)
    with YOUTUBE_JOBS_LOCK:
        YOUTUBE_ACTIVE_JOBS[job_id] = {"kind": kind, "startedMonotonic": time.monotonic()}
        YOUTUBE_JOB_COUNTERS["started"] += 1
    ok = False
    try:
        yield job_id
        ok = True
    finally:
        with YOUTUBE_JOBS_LOCK:
            YOUTUBE_ACTIVE_JOBS.pop(job_id, None)
            YOUTUBE_JOB_COUNTERS["succeeded" if ok else "failed"] += 1


def _youtube_jobs_snapshot() -> dict:
    now = time.monotonic()
    with YOUTUBE_JOBS_LOCK:
        jobs = [
            {"id": key, "kind": value["kind"], "ageSeconds": int(now - value["startedMonotonic"]),
             "possiblyStale": (now - value["startedMonotonic"]) > YOUTUBE_JOB_STALE_SECONDS}
            for key, value in YOUTUBE_ACTIVE_JOBS.items()
        ]
        counters = dict(YOUTUBE_JOB_COUNTERS)
    return {"active": len(jobs), "jobs": jobs, "counters": counters,
            "staleAfterSeconds": YOUTUBE_JOB_STALE_SECONDS,
            "note": "Slot dilepas di blok finally; job hanya ditandai possiblyStale, tidak pernah dihapus paksa."}


def _youtube_botcheck_exhausted(codes: list[str]) -> bool:
    """True when the trailing run of failures is all bot_check and reached the limit."""
    limit = max(1, YOUTUBE_BOTCHECK_CLIENT_LIMIT)
    if len(codes) < limit:
        return False
    return all(code == "bot_check" for code in codes[-limit:])


def _youtube_is_gvs_403(code: str | None, stage: str | None) -> bool:
    return code == "http_403" and stage == "gvs_media_download"


def _bgutil_invalidate_tokens() -> str:
    """Ask BgUtils to drop cached tokens. Returns ok | unsupported | failed.

    The endpoint is not part of any stable contract, so it is guarded: a 404/405
    marks it unsupported for the life of the process and it is never retried.
    """
    with YOUTUBE_JOBS_LOCK:
        if YOUTUBE_TOKEN_RECOVERY["unsupported"]:
            return "unsupported"
        YOUTUBE_TOKEN_RECOVERY["attempts"] += 1
    base_url = (os.getenv("BGUTIL_POT_PROVIDER_URL") or BGUTIL_PROVIDER_DEFAULT_URL).strip().rstrip("/")
    outcome = "failed"
    try:
        request = urllib.request.Request(f"{base_url}/invalidate_caches", data=b"", method="POST",
                                         headers={"User-Agent": "Petik-Recovery/1.31"})
        with urllib.request.urlopen(request, timeout=3) as response:
            outcome = "ok" if 200 <= response.status < 300 else "failed"
    except urllib.error.HTTPError as exc:
        outcome = "unsupported" if exc.code in {404, 405, 501} else "failed"
    except Exception:
        outcome = "failed"
    with YOUTUBE_JOBS_LOCK:
        if outcome == "ok":
            YOUTUBE_TOKEN_RECOVERY["succeeded"] += 1
        elif outcome == "unsupported":
            YOUTUBE_TOKEN_RECOVERY["unsupported"] = True
        else:
            YOUTUBE_TOKEN_RECOVERY["failed"] += 1
        YOUTUBE_TOKEN_RECOVERY["lastOutcome"] = outcome
    return outcome


_RUNTIME_STATUS_CACHE: dict = {"at": 0.0, "value": None}


def _first_line_of(command: list[str]) -> str | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=4, check=False)
        text = (result.stdout or result.stderr or "").strip().splitlines()
        return text[0][:120] if text else None
    except Exception:
        return None


def _runtime_dependency_status(force: bool = False) -> dict:
    """Versions/availability as seen by THIS running process (cached 120 s, no secrets)."""
    now = time.monotonic()
    if not force and _RUNTIME_STATUS_CACHE["value"] and now - _RUNTIME_STATUS_CACHE["at"] < 120:
        return _RUNTIME_STATUS_CACHE["value"]

    def pkg(name: str) -> str | None:
        try:
            from importlib.metadata import version as package_version
            return package_version(name)
        except Exception:
            return None

    deno_path = shutil.which("deno")
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    plugin_registered = False
    try:
        import importlib.util as importlib_util
        plugin_registered = bool(importlib_util.find_spec("yt_dlp_plugins"))
    except Exception:
        plugin_registered = False
    value = {
        "python": ".".join(map(str, __import__("sys").version_info[:3])),
        "ytDlp": _ytdlp_version(),
        "ytDlpEjs": pkg("yt-dlp-ejs"),
        "jsRuntime": {"name": "deno", "found": bool(deno_path),
                      "version": _first_line_of([deno_path, "--version"]) if deno_path else None,
                      "passedToYtDlp": bool(deno_path)},
        "ffmpeg": {"found": bool(ffmpeg_path), "version": _first_line_of([ffmpeg_path, "-version"]) if ffmpeg_path else None},
        "ffprobe": {"found": bool(ffprobe_path)},
        "bgutilPlugin": {"version": pkg("bgutil-ytdlp-pot-provider"), "pluginNamespaceFound": plugin_registered},
        "note": "Versi dibaca dari proses API yang sedang berjalan, bukan dari lingkungan build.",
    }
    _RUNTIME_STATUS_CACHE.update({"at": now, "value": value})
    return value


def _warp_pool_states() -> dict:
    """configured vs registered vs connected vs usable vs cooling-down (no IPs/secrets)."""
    import socket
    pool = _youtube_proxy_pool()
    now = time.monotonic()
    try:
        configured = int(os.getenv("WARP_POOL_SIZE", "2") or 2) if os.getenv("YOUTUBE_WARP_ENABLED", "0") == "1" else 0
    except ValueError:
        configured = 0
    slots = []
    for item in pool:
        parsed = urlparse(item)
        connected = False
        if (parsed.hostname or "") in {"127.0.0.1", "localhost"} and parsed.port:
            try:
                with socket.create_connection((parsed.hostname, parsed.port), timeout=0.3):
                    connected = True
            except OSError:
                connected = False
        with YOUTUBE_PROXY_LOCK:
            cooling = max(0, int(round(YOUTUBE_PROXY_BURNED.get(item, 0.0) - now)))
        slots.append({"port": parsed.port, "connected": connected, "coolingSeconds": cooling,
                      "usable": connected and cooling <= 0})
    return {
        "configuredSlots": configured, "registeredSlots": len(pool),
        "connectedSlots": sum(1 for x in slots if x["connected"]),
        "usableSlots": sum(1 for x in slots if x["usable"]),
        "coolingDownSlots": sum(1 for x in slots if x["coolingSeconds"] > 0),
        "slots": slots,
        "connectedMeans": "listener SOCKS lokal menerima koneksi; belum membuktikan tunnel sampai ke Cloudflare/YouTube",
    }


def _youtube_provider_status() -> dict:
    return _bgutil_provider_status()


def _begin_youtube_diagnostics_attempt(provider: dict, outcome: str) -> None:
    telemetry = provider.get("telemetry") or {}
    request_baseline = int(telemetry.get("requestCount") or 0)
    token_baseline = int(telemetry.get("tokenResponseCount") or 0)
    event_baseline = int(telemetry.get("lastEventId") or 0)
    attempt_id = secrets.token_hex(4)
    _update_youtube_diagnostics(
        attemptId=attempt_id,
        attemptStartedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        errorEvents=[],
        httpStatus=None,
        http429Observed=False,
        lastHttp429Client=None,
        lastHttp429Stage=None,
        lastHttp429At=None,
        infoCacheHit=False,
        cooldownRemainingSeconds=_youtube_rate_control_snapshot()["cooldownRemainingSeconds"],
        providerMode=os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower(),
        lastOutcome=outcome,
        lastStage="attempt_started",
        lastErrorStage=None,
        lastErrorEvent=None,
        stageEvents=[],
        providerAttemptEvents=[],
        providerEventBaseline=event_baseline,
        attemptedClients=[],
        clientOutcomes=[],
        providerAdvertised=None,
        providerNames=[],
        tokenGenerationObserved=False,
        providerTelemetryAvailable=bool(provider.get("telemetryAvailable")),
        providerRequestCount=request_baseline,
        providerHttpSuccessCount=int(telemetry.get("httpSuccessCount") or 0),
        providerHttpFailureCount=int(telemetry.get("httpFailureCount") or 0),
        providerTokenResponseCount=token_baseline,
        providerLastStatusCode=telemetry.get("lastStatusCode"),
        providerLastRequestAt=telemetry.get("lastRequestAt"),
        providerLastTokenResponseAt=telemetry.get("lastTokenResponseAt"),
        providerRequestBaseline=request_baseline,
        providerTokenResponseBaseline=token_baseline,
        providerRequestsThisAttempt=0,
        providerTokenResponsesThisAttempt=0,
        lastErrorCode=None,
        lastStrategy=None,
        hlsFormatsObserved=False,
        rootCauseHint=None,
    )


def _youtube_root_cause_hint(diagnostics: dict) -> str | None:
    code = diagnostics.get("lastErrorCode")
    stage = diagnostics.get("lastErrorStage") or diagnostics.get("lastStage")
    if diagnostics.get("http429Observed") or code == "http_429":
        return "youtube_http_429_seen_stop_fallback_and_wait_for_process_cooldown"
    if code == "bot_check":
        if stage == "innertube_player_api":
            return "innertube_player_api_bot_check_before_format_delivery_possible_session_or_egress_reputation"
        if diagnostics.get("providerTelemetryAvailable") is False:
            return "provider_telemetry_unavailable_token_request_result_unknown"
        token_responses = int(diagnostics.get("providerTokenResponsesThisAttempt") or 0)
        requests = int(diagnostics.get("providerRequestsThisAttempt") or 0)
        if token_responses:
            return "bot_check_after_provider_returned_po_token_possible_ip_or_session_restriction"
        if requests:
            return "provider_called_but_no_po_token_response_confirmed"
        if diagnostics.get("providerAdvertised"):
            if stage == "po_token_generation":
                return "yt_dlp_started_po_token_generation_but_telemetry_saw_no_provider_request_check_provider_route"
            if stage in {"extractor_start", "youtube_watch_page", "youtube_initial_data", "innertube_client_config"}:
                return f"bot_check_before_player_or_format_stage_{stage}"
            return "provider_loaded_but_no_token_request_observed_before_extractor_failure"
        return "bot_check_without_provider_evidence_possible_client_session_or_egress_restriction"
    if code == "http_429":
        return "youtube_rate_limited_retry_after_cooldown_and_reduce_request_rate"
    if code == "http_403":
        return "youtube_forbidden_response_check_token_session_and_egress_policy"
    if code == "http_5xx":
        return "youtube_upstream_server_error_retry_after_short_cooldown"
    if code in {"no_downloadable_formats", "no_hls_formats"}:
        return "client_did_not_expose_a_supported_non_drm_download_format"
    if code == "po_token":
        return "po_token_provider_or_token_flow_error_check_provider_telemetry"
    return diagnostics.get("rootCauseHint")


def _finish_youtube_diagnostics(outcome: str, fallback_error: str | None = None) -> None:
    """Finalize outcome without replacing an earlier, more informative root cause."""
    with YOUTUBE_DIAGNOSTICS_LOCK:
        current = YOUTUBE_DIAGNOSTICS.get("lastErrorCode")
        YOUTUBE_DIAGNOSTICS["lastOutcome"] = outcome
        if fallback_error and _youtube_error_priority(fallback_error) > _youtube_error_priority(current):
            YOUTUBE_DIAGNOSTICS["lastErrorCode"] = fallback_error
            YOUTUBE_DIAGNOSTICS["lastErrorEvent"] = _youtube_error_event(fallback_error)
        YOUTUBE_DIAGNOSTICS["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _refresh_youtube_provider_diagnostics(provider: dict) -> None:
    telemetry = provider.get("telemetry") or {}
    if not provider.get("telemetryAvailable"):
        _update_youtube_diagnostics(
            providerTelemetryAvailable=False,
            providerRequestCount=None,
            providerHttpSuccessCount=None,
            providerHttpFailureCount=None,
            providerTokenResponseCount=None,
            providerLastStatusCode=None,
            providerLastRequestAt=None,
            providerLastTokenResponseAt=None,
            providerRequestsThisAttempt=None,
            providerTokenResponsesThisAttempt=None,
            providerAttemptEvents=[],
        )
        return
    request_count = int(telemetry.get("requestCount") or 0)
    token_count = int(telemetry.get("tokenResponseCount") or 0)
    baseline = int(YOUTUBE_DIAGNOSTICS.get("providerEventBaseline") or 0)
    events = telemetry.get("events") if isinstance(telemetry.get("events"), list) else None
    if events is not None:
        attempt_events = [
            {
                "attemptId": YOUTUBE_DIAGNOSTICS.get("attemptId"),
                "eventId": int(item.get("eventId") or 0),
                "at": item.get("at"),
                "statusCode": int(item.get("statusCode") or 0),
                "outcome": str(item.get("outcome") or "unknown"),
                "tokenPresent": bool(item.get("tokenPresent")),
                "elapsedMs": int(item.get("elapsedMs") or 0),
            }
            for item in events
            if isinstance(item, dict) and int(item.get("eventId") or 0) > baseline
        ]
        request_delta = len(attempt_events)
        token_delta = sum(1 for item in attempt_events if item["tokenPresent"])
    else:
        # Compatibility with older telemetry proxies: use lifetime counter deltas.
        attempt_events = []
        request_delta = max(0, request_count - int(YOUTUBE_DIAGNOSTICS.get("providerRequestBaseline") or 0))
        token_delta = max(0, token_count - int(YOUTUBE_DIAGNOSTICS.get("providerTokenResponseBaseline") or 0))
    _update_youtube_diagnostics(
        providerTelemetryAvailable=True,
        providerRequestCount=request_count,
        providerHttpSuccessCount=int(telemetry.get("httpSuccessCount") or 0),
        providerHttpFailureCount=int(telemetry.get("httpFailureCount") or 0),
        providerTokenResponseCount=token_count,
        providerLastStatusCode=telemetry.get("lastStatusCode"),
        providerLastRequestAt=telemetry.get("lastRequestAt"),
        providerLastTokenResponseAt=telemetry.get("lastTokenResponseAt"),
        providerRequestsThisAttempt=request_delta,
        providerTokenResponsesThisAttempt=token_delta,
        providerAttemptEvents=attempt_events[-25:],
        tokenGenerationObserved=(request_delta > 0) or bool(YOUTUBE_DIAGNOSTICS.get("tokenGenerationObserved")),
    )


def _youtube_client_candidates(
    provider_ready: bool, preferred: str | None = None, wpc_ready: bool = False, *, allow_cookies: bool = True
) -> list[str]:
    if allow_cookies and _youtube_cookie_configured():
        # Cookie-authenticated sessions work reliably with web_creator/tv_simply/web/web_safari/tv;
        # keep them ahead of tv_samsung (which is primarily an anonymous client).
        candidates = ["web_creator", "tv_simply", "web", "web_safari", "tv"]
        if provider_ready or wpc_ready:
            candidates.append("mweb")
        candidates.append("tv_samsung")
    else:
        candidates = list(YOUTUBE_CLIENT_FALLBACKS)
        if not (provider_ready or wpc_ready) and "mweb" in candidates:
            # Without a PO Token provider mweb is pointless; try the anonymous
            # default (tv_samsung) before web_safari.
            candidates = [item for item in candidates if item != "mweb"]
            if "tv_samsung" in candidates and "web_safari" in candidates:
                candidates.remove("tv_samsung")
                candidates.insert(candidates.index("web_safari"), "tv_samsung")
    for extra in _youtube_extra_clients():
        if extra not in candidates:
            candidates.append(extra)
    if preferred in candidates:
        candidates.remove(preferred)
        candidates.insert(0, preferred)
    return candidates


def _get_cached_youtube_client(url: str) -> str | None:
    with state_lock:
        cached = youtube_client_cache.get(url)
        if not cached:
            return None
        if cached[1] <= time.time():
            youtube_client_cache.pop(url, None)
            return None
        return cached[0]


def _cache_youtube_client(url: str, client: str) -> None:
    now = time.time()
    with state_lock:
        for key, value in list(youtube_client_cache.items()):
            if value[1] <= now:
                youtube_client_cache.pop(key, None)
        youtube_client_cache[url] = (client, now + 900)
        while len(youtube_client_cache) > 128:
            youtube_client_cache.pop(next(iter(youtube_client_cache)))


def _youtube_should_skip_hls_retry(previous_client: str | None, previous_error: str | None) -> bool:
    """Do not repeat Safari's same Player API request as an HLS-only strategy."""
    return previous_client == "web_safari" and previous_error in {
        "bot_check", "login_required", "http_403", "http_429", "http_5xx", "timeout"
    }


def _youtube_should_fallback(exc: Exception | str) -> bool:
    lowered = str(exc or "").lower()
    return any(term in lowered for term in (
        "sign in to confirm", "confirm you're not a bot", "confirm you’re not a bot",
        "login_required", "po token", "bgutil", "botguard", "http error 403",
        "403: forbidden", "no formats", "no video formats",
        "requested format is not available", "no downloadable formats", "no playable formats", "sabr", "hls", "m3u8",
        "tidak mengembalikan format", "format yang dapat diunduh", "format non-hls", "berkas media tidak terbentuk",
        "n challenge", "challenge solving failed", "js challenge", "not embeddable", "embedding disabled", "video unavailable", "this video is not available",
        "the page needs to be reloaded", "page needs to be reloaded",
    ))


def _youtube_hls_format_selector(quality: str) -> str:
    """Prefer a muxed HLS format and never fall back to a silent video-only stream."""
    height_filter = f"[height<={quality}]" if quality not in {"max", "best"} else ""
    return (
        f"best[protocol^=m3u8]{height_filter}[vcodec!=none][acodec!=none]"
        f"/best[protocol^=hls]{height_filter}[vcodec!=none][acodec!=none]"
    )


def _youtube_info_has_downloadable_formats(
    info: dict, *, hls_only: bool = False, exclude_hls: bool = False
) -> bool:
    formats = _media_formats(info)
    for item in formats:
        if not isinstance(item, dict) or item.get("has_drm"):
            continue
        protocol = str(item.get("protocol") or "").lower()
        ext = str(item.get("ext") or "").lower()
        is_hls = "m3u8" in protocol or "hls" in protocol or ext == "m3u8"
        if hls_only and not is_hls:
            continue
        if exclude_hls and is_hls:
            continue
        if any(term in protocol for term in ("mhtml", "sabr")):
            continue
        if item.get("url") or item.get("manifest_url"):
            return True
    return False


def _yt_common_options(platform: str | None = None, youtube_client: str | None = None, *, use_cookies: bool = True) -> dict:
    options = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": False,
        "retries": 2,
        "extractor_retries": 2,
        "socket_timeout": 25,
        "cachedir": False,
        "playlist_items": "1",
        "enable_file_urls": False,
    }
    deno_path = shutil.which("deno")
    if deno_path:
        options["js_runtimes"] = {"deno": {"path": deno_path}}

    if platform in ("web", "dailymotion") and HAS_CURL_CFFI:
        if platform == "web":
            options["extractor_args"] = {"generic": {"impersonate": [""]}}
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            options["impersonate"] = ImpersonateTarget.from_str("chrome")
        except Exception:
            options["impersonate"] = "chrome"

    if platform == "youtube":
        options.update(YOUTUBE_RETRY_OPTIONS)
        provider = _youtube_provider_status()
        wpc = _wpc_status()
        provider_mode = os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower()
        wpc_selected = bool(wpc.get("runtimeEnabled") and provider_mode == "wpc")
        strategy = youtube_client or ("mweb" if (provider.get("ready") or wpc_selected) else "tv_samsung")
        client = "web_safari" if strategy == "web_safari_hls" else strategy
        youtube_args = {}
        # Use one explicit client per Petik attempt. The yt-dlp "default" alias
        # expands to multiple internal clients, which makes a precise stop on 429
        # harder to enforce. Petik owns the sequential fallback order instead.
        if client != "default":
            youtube_args["player_client"] = [client]
        youtube_args.update(_youtube_safe_extractor_overrides())
        extractor_args = {"youtube": youtube_args} if youtube_args else {}
        if "visitor_data" in youtube_args:
            extractor_args["youtubetab"] = {"skip": ["webpage"]}
        if wpc_selected and wpc.get("browserPath"):
            # WPC is an external yt-dlp PO Token provider; its browser binary is
            # explicit to avoid relying on environment-specific auto-discovery.
            extractor_args["youtubepot-wpc"] = {"browser_path": [wpc["browserPath"]]}
        elif provider.get("ready") and client in YOUTUBE_CLIENTS_WITH_PROVIDER:
            extractor_args.setdefault("youtube", {})
            extractor_args["youtubepot-bgutilhttp"] = {"base_url": [provider.get("clientBaseUrl") or provider["baseUrl"]]}
        elif os.getenv("BGUTIL_POT_PROVIDER_ENABLED", "1").strip() == "0":
            # Prevent yt-dlp's bundled bgutil:script-deno plugin from spawning Deno
            # (which spikes ~250-300 MB RAM on 512 MB Render Free instances).
            extractor_args.setdefault("youtube", {})
            extractor_args["youtube"].setdefault("fetch_pot", ["never"])
        proxy = _youtube_proxy()
        if proxy:
            options["proxy"] = proxy
        elif os.getenv("YOUTUBE_FORCE_IPV4", "1").strip() == "1":
            options["source_address"] = "0.0.0.0"
        cookie_file = _youtube_cookies_file() if use_cookies else None
        if cookie_file:
            options["cookiefile"] = cookie_file
        if YOUTUBE_SLEEP_INTERVAL_REQUESTS > 0:
            options["sleep_interval_requests"] = YOUTUBE_SLEEP_INTERVAL_REQUESTS
        impersonate = _youtube_impersonate_target()
        if impersonate:
            options["impersonate"] = impersonate
        if extractor_args:
            options["extractor_args"] = extractor_args
        options.update({
            "logger": _YtDlpDiagnosticLogger(client),
            "verbose": True,
            # Warnings are routed through the filtered logger above; raw yt-dlp
            # messages are never copied to Render logs.
            "no_warnings": False,
        })
    return options


def _extract_info(url: str) -> dict:
    platform = _normalise_and_validate(url)[1]
    if platform != "youtube":
        cached = _get_social_info(url)
        if cached is not None:
            return cached
        info = _extract_info_impl(url)
        if isinstance(info, dict):
            _remember_social_info(url, info)
        return info
    try:
        with YOUTUBE_INSPECT_LOCK, _youtube_job("inspect"):
            cached = _get_cached_youtube_info(url)
            if cached is not None:
                _update_youtube_diagnostics(infoCacheHit=True, lastOutcome="cache-hit", lastStage="inspect_cache")
                return cached
            with YOUTUBE_PACING_LOCK:
                _youtube_request_gate()
            _log_memory("inspect-start")
            used = {}

            def _run():
                used["proxy"] = _youtube_proxy()
                return _extract_info_impl(url)

            info = _with_youtube_rotation(_run)
            _log_memory("inspect-done")
            if isinstance(info, dict):
                if used.get("proxy"):
                    info = dict(info)
                    info["_petik_proxy"] = used["proxy"]
                _cache_youtube_info(url, info)
                _remember_youtube_download_info(url, info)
            return info
    finally:
        _cleanup_youtube_cookie_file()


def _fallback_extractors_enabled() -> bool:
    if os.getenv("PETIK_ENABLE_FALLBACK_EXTRACTORS", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("PETIK_TEST_ALLOW_FALLBACK", "0").strip() != "1":
        return False
    return True


def _extract_youtube_video_id(url: str) -> str | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().lstrip("www.")
    path = parsed.path or ""
    if host == "youtu.be":
        cand = path.strip("/").split("/")[0]
    else:
        qs = parse_qs(parsed.query)
        cand = (qs.get("v") or [""])[0]
        if not cand:
            m = re.search(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", path)
            if m:
                cand = m.group(1)
    return cand if re.fullmatch(r"[A-Za-z0-9_-]{11}", cand or "") else None


def _try_youtube_innertube_ios_audio(url: str) -> dict | None:
    """Fallback YouTube audio-only via Innertube IOS client (MIT-adapted from
    taupik15/social-media-downloader). Useful when yt-dlp hits anti-bot login
    walls; IOS often still serves unsigned audio/mp4 (itag 140) streams."""
    if not _fallback_extractors_enabled():
        return None
    video_id = _extract_youtube_video_id(url)
    if not video_id:
        return None
    payload = {
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
        "context": {
            "client": {
                "clientName": "IOS",
                "clientVersion": "20.10.4",
                "deviceMake": "Apple",
                "deviceModel": "iPhone16,2",
                "osName": "iPhone",
                "osVersion": "18.3.2.22D82",
                "hl": "en",
                "gl": "US",
            }
        },
    }
    headers = {
        "User-Agent": "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)",
        "Content-Type": "application/json",
    }
    try:
        proxy_url = _youtube_proxy()
        post_kwargs = {
            "json": payload,
            "headers": headers,
            "timeout": 12.0,
        }
        if proxy_url:
            post_kwargs["proxy"] = proxy_url
        resp = httpx.post(
            "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
            **post_kwargs,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    status = (data.get("playabilityStatus") or {}).get("status")
    if status != "OK":
        return None
    streaming = data.get("streamingData") or {}
    adaptive = streaming.get("adaptiveFormats") or []
    formats = []
    for item in adaptive:
        if not isinstance(item, dict):
            continue
        media_url = str(item.get("url") or "").strip()
        mime = str(item.get("mimeType") or "").lower()
        if not media_url.startswith("https://") or not mime.startswith("audio/"):
            continue
        ext = "m4a" if "mp4" in mime else ("webm" if "webm" in mime else "m4a")
        abr = round(float(item.get("bitrate") or 128000) / 1000.0, 1)
        formats.append({
            "format_id": str(item.get("itag") or "140"),
            "url": media_url,
            "ext": ext,
            "vcodec": "none",
            "acodec": "mp4a.40.2" if ext == "m4a" else "opus",
            "abr": abr,
            "tbr": abr,
            "filesize": int(item["contentLength"]) if str(item.get("contentLength") or "").isdigit() else None,
        })
    if not formats:
        return None
    details = data.get("videoDetails") or {}
    thumbs = (details.get("thumbnail") or {}).get("thumbnails") or []
    thumb_url = thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    dur_raw = details.get("lengthSeconds")
    duration = int(dur_raw) if str(dur_raw or "").isdigit() else None
    return {
        "id": video_id,
        "title": str(details.get("title") or f"YouTube {video_id}"),
        "uploader": str(details.get("author") or ""),
        "duration": duration,
        "thumbnail": thumb_url,
        "webpage_url": url,
        "formats": formats,
        "_petik_youtube_client": "innertube_ios_audio",
        "_petik_fallback": "innertube_ios_audio",
    }


def _safe_public_httpx_get(
    url: str,
    *,
    headers: dict | None = None,
    params: dict | None = None,
    timeout: float = 10.0,
    max_redirects: int = 4,
):
    """Perform httpx.get with manual redirect validation to block SSRF to loopback/private hosts."""
    current = url
    current_params = params
    for _ in range(max_redirects + 1):
        _validate_public_web_url_static(urlparse(current))
        kwargs: dict = {"timeout": timeout, "follow_redirects": False}
        if headers is not None:
            kwargs["headers"] = headers
        if current_params is not None:
            kwargs["params"] = current_params
        resp = httpx.get(current, **kwargs)
        current_params = None
        if getattr(resp, "status_code", 0) in (301, 302, 303, 307, 308):
            resp_headers = getattr(resp, "headers", None) or {}
            location = resp_headers.get("location") or resp_headers.get("Location")
            if not location:
                raise ValueError("Pengalihan upstream tidak memiliki tujuan.")
            current = urljoin(current, str(location))
            continue
        return resp
    raise ValueError("Terlalu banyak pengalihan pada layanan fallback.")


def _try_youtube_piped_fallback(url: str) -> dict | None:
    """Last-resort YouTube fallback via public Piped API instances (non-Render IP)
    when yt-dlp and Innertube IOS both hit datacenter anti-bot blocks."""
    if not _fallback_extractors_enabled():
        return None
    video_id = _extract_youtube_video_id(url)
    if not video_id:
        return None
    raw_bases = os.getenv(
        "PETIK_PIPED_APIS",
        "https://api.piped.private.coffee,https://pipedapi.kavin.rocks",
    )
    bases = [b.strip().rstrip("/") for b in raw_bases.split(",") if b.strip().startswith("https://")]
    for base in bases[:3]:
        try:
            resp = _safe_public_httpx_get(
                f"{base}/streams/{video_id}",
                headers={"User-Agent": "Petik/1.33", "Accept": "application/json"},
                timeout=10.0,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("error"):
            continue
        formats = []
        for idx, item in enumerate(data.get("audioStreams") or []):
            if not isinstance(item, dict):
                continue
            murl = str(item.get("url") or "").strip()
            if not murl.startswith("https://"):
                continue
            mime = str(item.get("mimeType") or "").lower()
            ext = "m4a" if ("mp4" in mime or "m4a" in mime) else ("webm" if "webm" in mime else "m4a")
            abr = round(float(item.get("bitrate") or 128000) / 1000.0, 1)
            formats.append({
                "format_id": f"piped-a-{idx}",
                "url": murl,
                "ext": ext,
                "vcodec": "none",
                "acodec": str(item.get("codec") or ("mp4a.40.2" if ext == "m4a" else "opus")),
                "abr": abr,
                "tbr": abr,
            })
        for idx, item in enumerate(data.get("videoStreams") or []):
            if not isinstance(item, dict) or item.get("videoOnly"):
                continue
            murl = str(item.get("url") or "").strip()
            if not murl.startswith("https://"):
                continue
            h_raw = str(item.get("height") or "").strip()
            height = int(h_raw) if h_raw.isdigit() else None
            formats.append({
                "format_id": f"piped-v-{idx}",
                "url": murl,
                "ext": "mp4",
                "vcodec": str(item.get("codec") or "avc1"),
                "acodec": "mp4a.40.2",
                "height": height,
            })
        if formats:
            dur = data.get("duration")
            return {
                "id": video_id,
                "title": str(data.get("title") or f"YouTube {video_id}").strip()[:120] or f"YouTube {video_id}",
                "uploader": str(data.get("uploader") or ""),
                "duration": int(dur) if str(dur or "").isdigit() else None,
                "thumbnail": str(data.get("thumbnailUrl") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"),
                "webpage_url": url,
                "formats": formats,
                "_petik_youtube_client": "piped_fallback",
                "_petik_fallback": "piped_fallback",
            }
    return None


def _try_vxtwitter_extract(url: str) -> dict | None:
    """Fast X/Twitter fallback via api.vxtwitter.com / api.fxtwitter.com."""
    if not _fallback_extractors_enabled():
        return None
    m = re.search(r"/(?:[^/]+/status|i/web/status)/(\d+)", urlparse(url).path or "")
    if not m:
        return None
    tweet_id = m.group(1)
    user_m = re.search(r"/([A-Za-z0-9_]{1,32})/status/\d+", urlparse(url).path or "")
    user = user_m.group(1) if user_m else "i"
    endpoints = [
        f"https://api.vxtwitter.com/{user}/status/{tweet_id}",
        f"https://api.fxtwitter.com/{user}/status/{tweet_id}",
    ]
    for ep in endpoints:
        try:
            resp = _safe_public_httpx_get(ep, headers={"User-Agent": "Petik/1.33"}, timeout=10.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        tweet = data.get("tweet") if isinstance(data.get("tweet"), dict) else data
        media_list = tweet.get("media_extended") or (tweet.get("media") or {}).get("videos") or []
        formats = []
        thumb = None
        for idx, item in enumerate(media_list):
            if not isinstance(item, dict):
                continue
            murl = str(item.get("url") or "").strip()
            mtype = str(item.get("type") or "").lower()
            if not murl.startswith("https://"):
                continue
            if not thumb and item.get("thumbnail_url"):
                thumb = str(item.get("thumbnail_url"))
            if mtype in {"video", "gif"} or ".mp4" in murl.lower():
                sz = item.get("size") if isinstance(item.get("size"), dict) else {}
                formats.append({
                    "format_id": f"vx-{idx}",
                    "url": murl,
                    "ext": "mp4",
                    "vcodec": "avc1",
                    "acodec": "mp4a",
                    "width": sz.get("width") or item.get("width"),
                    "height": sz.get("height") or item.get("height"),
                })
        if formats:
            title = str(tweet.get("text") or f"X post {tweet_id}").strip().splitlines()[0][:120]
            author = tweet.get("user_name") or (tweet.get("author") or {}).get("name") or user
            return {
                "id": tweet_id,
                "title": title or f"X post {tweet_id}",
                "uploader": str(author),
                "thumbnail": thumb,
                "webpage_url": url,
                "formats": formats,
                "_petik_fallback": "vxtwitter",
            }
    return None


def _try_tikwm_extract(url: str) -> dict | None:
    """Fast TikTok fallback via tikwm.com API (HD no-watermark + MP3 audio)."""
    if not _fallback_extractors_enabled():
        return None
    try:
        resp = _safe_public_httpx_get(
            "https://www.tikwm.com/api/",
            params={"url": url, "hd": "1"},
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"},
            timeout=12.0,
        )
        if resp.status_code != 200:
            return None
        body = resp.json()
    except Exception:
        return None
    if not isinstance(body, dict) or body.get("code") != 0 or not isinstance(body.get("data"), dict):
        return None
    d = body["data"]
    formats = []
    for fid, key, height in (("tikwm-hd", "hdplay", 1080), ("tikwm-sd", "play", 720)):
        vurl = str(d.get(key) or "").strip()
        if vurl.startswith("https://"):
            formats.append({
                "format_id": fid,
                "url": vurl,
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": height,
            })
    murl = str(d.get("music") or "").strip()
    if murl.startswith("https://"):
        formats.append({
            "format_id": "tikwm-audio",
            "url": murl,
            "ext": "mp3",
            "vcodec": "none",
            "acodec": "mp3",
            "abr": 128,
        })
    if not formats:
        return None
    author = d.get("author") if isinstance(d.get("author"), dict) else {}
    return {
        "id": str(d.get("id") or "tiktok"),
        "title": str(d.get("title") or "TikTok video").strip()[:120] or "TikTok video",
        "uploader": str(author.get("nickname") or author.get("unique_id") or ""),
        "duration": int(d["duration"]) if str(d.get("duration") or "").isdigit() else None,
        "thumbnail": str(d.get("cover") or d.get("origin_cover") or "") or None,
        "webpage_url": url,
        "formats": formats,
        "_petik_fallback": "tikwm",
    }


def _try_dailymotion_extract(url: str) -> dict | None:
    """Fast Dailymotion fallback via player metadata API (MIT-adapted from
    Vette1123/social-media-downloader #115)."""
    if not _fallback_extractors_enabled():
        return None
    p = urlparse(url)
    host = (p.hostname or "").lower().lstrip("www.")
    path = p.path or ""
    vid = None
    if host == "dai.ly":
        cand = path.strip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9]+", cand or ""):
            vid = cand
    else:
        m = re.search(r"/(?:video|embed/video)/([A-Za-z0-9]+)", path)
        if m:
            vid = m.group(1)
    if not vid:
        return None
    try:
        resp = _safe_public_httpx_get(
            f"https://www.dailymotion.com/player/metadata/video/{vid}",
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("error"):
        return None
    qualities = data.get("qualities")
    if not isinstance(qualities, dict):
        return None
    formats = []
    for q_key, entries in qualities.items():
        if not isinstance(entries, list):
            continue
        height = int(q_key) if str(q_key).isdigit() else None
        for idx, item in enumerate(entries):
            if not isinstance(item, dict):
                continue
            murl = str(item.get("url") or "").strip()
            mtype = str(item.get("type") or "").lower()
            if not murl.startswith("https://"):
                continue
            ext = "mp4" if "mp4" in mtype else ("m3u8" if "mpegurl" in mtype or ".m3u8" in murl.lower() else "mp4")
            formats.append({
                "format_id": f"dm-{q_key}-{idx}",
                "url": murl,
                "ext": ext,
                "protocol": "m3u8_native" if ext == "m3u8" else "https",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": height,
            })
    if not formats:
        return None
    posters = data.get("posters") if isinstance(data.get("posters"), dict) else {}
    thumb = next((str(v) for _, v in sorted(posters.items(), reverse=True) if isinstance(v, str) and v.startswith("https://")), None)
    owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
    return {
        "id": vid,
        "title": str(data.get("title") or f"Dailymotion {vid}").strip()[:120] or f"Dailymotion {vid}",
        "uploader": str(owner.get("screenname") or owner.get("username") or ""),
        "duration": int(data["duration"]) if str(data.get("duration") or "").isdigit() else None,
        "thumbnail": thumb,
        "webpage_url": url,
        "formats": formats,
        "_petik_fallback": "dailymotion_metadata",
    }


_WEB_IFRAME_DENY_TOKENS = (
    "googlesyndication", "doubleclick", "googleadservices", "googletagmanager",
    "googletagservices", "facebook.com/plugins", "platform.twitter", "disqus.com",
    "recaptcha", "hcaptcha", "challenges.cloudflare", "turnstile", "histats",
    "popads", "propellerads", "exoclick", "juicyads", "adsterra", "mgid.com",
    "taboola", "outbrain", "chatango", "tawk.to", "crisp.chat", "gravatar.com",
    "ads.", "/ads/", "/banner", "adserver", "clickadu", "hilltopads", "a-ads.com",
    "coinzilla", "plugrush", "trafficjunky", "yandex.ru/metrika", "mc.yandex",
)

_WEB_IFRAME_VIDEO_HINTS = (
    "embed", "player", "stream", "video", "watch", "play", "mirror", "desustream",
    "blogger.com/video", "youtube.com/embed", "youtu.be", "vimeo.com", "dailymotion.com",
    "yourupload", "mp4upload", "filemoon", "streamwish", "vidhide", "ok.ru", "pixeldrain",
    "drive.google.com", "sibnet", "sendvid", "dood", "mixdrop", "streamtape", "voe.",
    "vidmoly", "krakenfiles", "acefile", "filed", "hls", "mp4", "cdn",
)

_WEB_DIRECT_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|m3u8|webm|m4v|m4a|mp3)(?:$|[?#])", re.I)

_WEB_KNOWN_MIRROR_HOST_RE = re.compile(
    r"^https?://(?:www\.)?(?:"
    r"pixeldrain\.com/(?:u|api/file)/[A-Za-z0-9_-]+"
    r"|gofile\.io/d/[A-Za-z0-9_-]+"
    r"|mp4upload\.com/(?:embed-)?[A-Za-z0-9_-]+"
    r"|yourupload\.com/(?:watch|embed)/[A-Za-z0-9_-]+"
    r"|streamtape\.com/[ev]/[A-Za-z0-9_-]+"
    r"|dailymotion\.com/(?:video|embed/video)/[A-Za-z0-9_-]+"
    r"|vimeo\.com/(?:video/)?\d+"
    r"|ok\.ru/(?:video|videoembed)/\d+"
    r"|drive\.google\.com/file/d/[A-Za-z0-9_-]+"
    r")",
    re.I,
)

_WEB_GENERIC_TITLES = {
    "", "player", "video player", "embed", "video", "watch", "stream", "web video",
    "blogger", "video.g", "jwplayer", "plyr",
}

_BLOGGER_ITAG_HEIGHT = {
    18: 360,
    22: 720,
    37: 1080,
    59: 480,
    78: 480,
}


def _decode_web_js_url(raw: str) -> str:
    """Clean HTML entities and JS string escapes inside embedded media URLs."""
    text = html_lib.unescape(str(raw or "")).strip()
    if not text:
        return ""
    text = (
        text.replace("\\/", "/")
        .replace("\\u0026", "&")
        .replace("\\u002f", "/")
        .replace("\\u002F", "/")
        .replace("\\u003d", "=")
        .replace("\\u003D", "=")
        .replace("\\u003f", "?")
        .replace("\\u003F", "?")
        .replace("\\x26", "&")
        .replace("\\x3d", "=")
        .replace("\\x2f", "/")
    )
    return text.strip().strip("\"'")


def _unpack_dean_edwards(text: str) -> str:
    """Safely unpack Dean Edwards p,a,c,k,e,d JS blocks in pure Python (no eval)."""
    if not text or "eval(function(p,a,c,k,e," not in text:
        return ""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def _to_base(num: int, radix: int) -> str:
        if radix < 2 or radix > len(alphabet):
            return str(num)
        if num == 0:
            return "0"
        out = []
        n = num
        while n > 0:
            n, rem = divmod(n, radix)
            out.append(alphabet[rem])
        return "".join(reversed(out))

    pattern = re.compile(
        r"eval\(function\(p,a,c,k,e,[dr]\)\{.*?\}\(\s*'((?:\\'|[^'])*)'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'((?:\\'|[^'])*)'\.split\('\|'\)",
        re.S,
    )
    unpacked_chunks: list[str] = []
    for idx, m in enumerate(pattern.finditer(text)):
        if idx >= 6:
            break
        payload = m.group(1).replace("\\'", "'").replace("\\\\", "\\")
        try:
            radix = int(m.group(2))
            count = int(m.group(3))
        except ValueError:
            continue
        if count <= 0 or count > 8192 or len(payload) > 400_000:
            continue
        symtab = m.group(4).split("|")
        lookup: dict[str, str] = {}
        for i in range(min(count, len(symtab))):
            word = symtab[i]
            if word:
                lookup[_to_base(i, radix)] = word
        if not lookup:
            continue
        unpacked = re.sub(r"\b[0-9A-Za-z]+\b", lambda tok: lookup.get(tok.group(0), tok.group(0)), payload)
        unpacked_chunks.append(unpacked)
    return "\n".join(unpacked_chunks)


def _is_cloudflare_challenge_response(status: int, headers: dict, body_text: str) -> bool:
    """Detect Cloudflare anti-bot/Turnstile challenge pages without attempting bypass."""
    lower_headers = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    if "challenge" in lower_headers.get("cf-mitigated", ""):
        return True
    if status in {403, 503}:
        sample = (body_text or "")[:12000].lower()
        if ("just a moment" in sample and ("cf_chl_opt" in sample or "cloudflare" in sample)) or (
            "challenges.cloudflare.com/turnstile" in sample
        ):
            return True
    return False


def _fetch_public_web_html(
    url: str,
    *,
    referer: str | None = None,
    max_bytes: int = 1_500_000,
    timeout: int = 12,
    raise_on_cloudflare: bool = False,
) -> tuple[str, str, str] | None:
    """SSRF-safe HTML/media fetcher using curl_cffi Chrome TLS when available, else urllib.

    Returns (kind, payload, final_url) where kind is 'html' or 'media'.
    Every redirect hop is validated against _assert_public_host_dns().
    """
    _assert_public_host_dns(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if referer and referer.startswith(("http://", "https://")):
        headers["Referer"] = referer

    if HAS_CURL_CFFI and curl_requests is not None:
        try:
            with curl_requests.Session(impersonate="chrome") as session:
                current = url
                for _ in range(6):
                    _assert_public_host_dns(current)
                    resp = session.get(current, headers=headers, timeout=timeout, allow_redirects=False)
                    status = int(getattr(resp, "status_code", 0) or 0)
                    resp_headers = dict(getattr(resp, "headers", None) or {})
                    if status in {301, 302, 303, 307, 308}:
                        loc = resp_headers.get("location") or resp_headers.get("Location")
                        if not loc:
                            break
                        current = urljoin(current, str(loc))
                        _assert_public_host_dns(current)
                        continue
                    ctype = str(resp_headers.get("content-type") or resp_headers.get("Content-Type") or "").lower()
                    raw = bytes(getattr(resp, "content", b"") or b"")[:max_bytes]
                    if any(tok in ctype for tok in ("video/", "audio/", "mpegurl")):
                        return ("media", current, current)
                    text = raw.decode("utf-8", errors="ignore")
                    if _is_cloudflare_challenge_response(status, resp_headers, text):
                        if raise_on_cloudflare:
                            raise RuntimeError("Cloudflare anti-bot challenge detected (HTTP 403)")
                        return None
                    if status >= 400:
                        break
                    if ctype and not any(tok in ctype for tok in ("html", "text", "json", "javascript", "xml")):
                        return None
                    return ("html", text, current)
        except ValueError:
            raise
        except RuntimeError:
            if raise_on_cloudflare:
                raise
            return None
        except Exception:
            pass

    try:
        safe_url = _resolve_safe_web_url(url)
        opener = urllib.request.build_opener(_SafeWebRedirectHandler())
        req = urllib.request.Request(safe_url, headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            final_url = resp.geturl() or safe_url
            _assert_public_host_dns(final_url)
            if any(tok in ctype for tok in ("video/", "audio/", "mpegurl")):
                return ("media", final_url, final_url)
            if ctype and not any(tok in ctype for tok in ("html", "text", "json", "javascript", "xml")):
                return None
            raw = resp.read(max_bytes)
            text = raw.decode("utf-8", errors="ignore")
            return ("html", text, final_url)
    except urllib.error.HTTPError as exc:
        try:
            err_headers = dict(exc.headers.items()) if exc.headers else {}
            err_body = exc.read(16000).decode("utf-8", errors="ignore")
            if _is_cloudflare_challenge_response(int(exc.code or 0), err_headers, err_body) and raise_on_cloudflare:
                raise RuntimeError("Cloudflare anti-bot challenge detected (HTTP 403)") from exc
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return None
    except ValueError:
        raise
    except Exception:
        return None


def _extract_web_page_meta(page_html: str, base_url: str) -> tuple[str, str | None]:
    """Extract clean page title and thumbnail URL from HTML metadata."""
    title_match = (
        re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\'][^>]+content=["\']([^"\']+)["\']', page_html, re.I)
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:title|twitter:title)["\']', page_html, re.I)
        or re.search(r'<title[^>]*>([^<]+)</title>', page_html, re.I)
    )
    thumb_match = (
        re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']', page_html, re.I)
        or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']', page_html, re.I)
    )
    title = html_lib.unescape(title_match.group(1)).strip()[:160] if title_match else (urlparse(base_url).hostname or "Web Video")
    thumbnail = urljoin(base_url, html_lib.unescape(thumb_match.group(1)).strip()) if thumb_match else None
    return title, thumbnail


def _infer_web_height(url_or_hint: str, itag: int | None = None) -> int | None:
    if itag and itag in _BLOGGER_ITAG_HEIGHT:
        return _BLOGGER_ITAG_HEIGHT[itag]
    m = re.search(r"(?:^|[^0-9])(2160|1440|1080|720|480|360)p?(?:[^0-9]|$)", str(url_or_hint or ""), re.I)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def _parse_web_html_media(page_html: str, base_url: str, *, referer: str | None = None) -> dict | None:
    """Extract direct public video/audio URLs from HTML (<video>, <source>, og:video,
    JSON-LD VideoObject, Blogger VIDEO_CONFIG, JS player configs, packed JS, .mp4/.m3u8)."""
    if not page_html:
        return None
    title, thumbnail = _extract_web_page_meta(page_html, base_url)
    unpacked_js = _unpack_dean_edwards(page_html)
    scan_text = f"{page_html}\n{unpacked_js}" if unpacked_js else page_html

    raw_candidates: list[tuple[str, int | None]] = []
    # 1. OpenGraph / Twitter direct video meta tags
    for m in re.finditer(
        r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::url|:secure_url)?|twitter:player:stream)["\'][^>]+content=["\']([^"\']+)["\']',
        page_html, re.I,
    ):
        raw_candidates.append((_decode_web_js_url(m.group(1)), None))
    # 2. JSON-LD VideoObject contentUrl
    for m in re.finditer(r'"contentUrl"\s*:\s*"((?:https?:|\\?/|//)[^"]+)"', scan_text, re.I):
        raw_candidates.append((_decode_web_js_url(m.group(1)), None))
    # 3. <video src/data-src> and <source src/data-src>
    for m in re.finditer(r'<(?:video|source)\b[^>]+(?:src|data-src)=["\']([^"\']+)["\']', scan_text, re.I):
        raw_candidates.append((_decode_web_js_url(m.group(1)), None))
    # 4. Blogger / GoogleVideo VIDEO_CONFIG streams
    for m in re.finditer(r'"play_url"\s*:\s*"((?:https?:\\?/\\?/)[^"]+)"(?:[^{}]{0,120}?"format_id"\s*:\s*(\d+))?', scan_text, re.I):
        itag = int(m.group(2)) if m.group(2) and m.group(2).isdigit() else None
        raw_candidates.append((_decode_web_js_url(m.group(1)), _infer_web_height(m.group(1), itag)))
    # 5. JS player configs (JWPlayer / Video.js / Plyr / Artplayer / Clappr)
    for m in re.finditer(
        r'(?:["\']?(?:file|src|hls|dash|mp4|stream|video_url|videoUrl|source)["\']?\s*[:=]\s*["\'])((?:https?:\\?/\\?/|//)[^"\'<>\\]+?)["\']',
        scan_text, re.I,
    ):
        cand = _decode_web_js_url(m.group(1))
        low = cand.lower()
        if any(tok in low for tok in (".mp4", ".m3u8", ".webm", ".m4a", ".mp3", "videoplayback", "mime=video", "/hls/", "/stream/", "master.txt")):
            raw_candidates.append((cand, _infer_web_height(cand)))
    # 6. Direct media URLs in HTML/JSON/inline scripts (.mp4, .m3u8, .webm, .m4a, .mp3)
    for m in re.finditer(r'(https?:\\?/\\?/[^\s"\'<>\\]+?\.(?:mp4|m3u8|webm|m4a|mp3)(?:\?[^\s"\'<>\\]*)?)', scan_text, re.I):
        cand = _decode_web_js_url(m.group(1))
        raw_candidates.append((cand, _infer_web_height(cand)))
    # 7. Base64-encoded direct media URLs in atob("...")
    for m in re.finditer(r'atob\(\s*["\']([A-Za-z0-9+/=_-]{16,1024})["\']\s*\)', scan_text):
        try:
            padded = m.group(1) + "=" * (-len(m.group(1)) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
            if decoded.startswith(("http://", "https://")) and _WEB_DIRECT_MEDIA_EXT_RE.search(decoded):
                raw_candidates.append((_decode_web_js_url(decoded), _infer_web_height(decoded)))
        except Exception:
            continue

    effective_referer = referer or base_url
    seen: set[str] = set()
    formats: list[dict] = []
    for raw, height_hint in raw_candidates:
        if not raw or raw.startswith(("blob:", "data:", "javascript:")):
            continue
        resolved = urljoin(base_url, raw)
        if not resolved.startswith(("http://", "https://")) or resolved in seen:
            continue
        parsed_res = urlparse(resolved)
        path_lower = (parsed_res.path or "").lower()
        if path_lower.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".css", ".js", ".woff", ".woff2", ".vtt", ".srt")):
            continue
        seen.add(resolved)
        ext = "mp4"
        protocol = "https" if resolved.startswith("https://") else "http"
        vcodec = "unknown"
        acodec = "unknown"
        if path_lower.endswith(".m3u8") or ".m3u8" in path_lower or "m3u8" in (parsed_res.query or "").lower():
            ext = "mp4"
            protocol = "m3u8_native"
        elif path_lower.endswith(".webm"):
            ext = "webm"
        elif path_lower.endswith(".m4a"):
            ext = "m4a"
            vcodec = "none"
        elif path_lower.endswith(".mp3"):
            ext = "mp3"
            vcodec = "none"
        fmt_entry: dict = {
            "format_id": f"web-{len(formats) + 1}",
            "url": resolved,
            "ext": ext,
            "protocol": protocol,
            "vcodec": vcodec,
            "acodec": acodec,
            "http_headers": {"Referer": effective_referer},
        }
        if height_hint and 144 <= height_hint <= 2160:
            fmt_entry["height"] = height_hint
        formats.append(fmt_entry)
        if len(formats) >= 8:
            break

    if not formats:
        return None
    primary = formats[0]
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", urlparse(base_url).path.strip("/")[-40:] or "web-video").strip("-") or "web-video"
    return {
        "id": slug,
        "title": title,
        "uploader": urlparse(base_url).hostname or "",
        "thumbnail": thumbnail,
        "url": primary["url"],
        "ext": primary["ext"],
        "formats": formats,
        "http_headers": {"Referer": effective_referer},
        "webpage_url": base_url,
        "_petik_fallback": "web_html_scanner",
    }


def _extract_web_iframe_candidates(page_html: str, base_url: str) -> list[str]:
    """Discover likely video player iframe URLs from HTML, JSON-LD, and Base64 embeds."""
    if not page_html:
        return []
    scored: list[tuple[int, int, str]] = []
    seen: set[str] = set()

    def _add(raw_url: str, bonus: int = 0) -> None:
        cleaned = _decode_web_js_url(raw_url)
        if not cleaned or cleaned.startswith(("about:", "javascript:", "data:", "blob:", "#")):
            return
        resolved = urljoin(base_url, cleaned)
        if not resolved.startswith(("http://", "https://")) or resolved == base_url or resolved in seen:
            return
        low = resolved.lower()
        if any(tok in low for tok in _WEB_IFRAME_DENY_TOKENS):
            return
        score = bonus
        for hint in _WEB_IFRAME_VIDEO_HINTS:
            if hint in low:
                score += 10
        seen.add(resolved)
        scored.append((-score, len(scored), resolved))

    # 1. Standard & lazy-loaded <iframe> tags
    for m in re.finditer(r"<iframe\b([^>]*)>", page_html, re.I | re.S):
        attrs = m.group(1) or ""
        has_fs = bool(re.search(r"\ballowfullscreen\b", attrs, re.I))
        bonus = 15 if has_fs else 5
        for attr_m in re.finditer(r'\b(?:src|data-src|data-lazy-src|data-litespeed-src|data-original)\s*=\s*["\']([^"\']+)["\']', attrs, re.I):
            _add(attr_m.group(1), bonus=bonus)

    # 2. JSON-LD embedUrl and twitter:player meta
    for m in re.finditer(r'"embedUrl"\s*:\s*"((?:https?:|\\?/|//)[^"]+)"', page_html, re.I):
        _add(m.group(1), bonus=12)
    for m in re.finditer(r'<meta[^>]+(?:property|name)=["\']twitter:player["\'][^>]+content=["\']([^"\']+)["\']', page_html, re.I):
        _add(m.group(1), bonus=12)

    # 3. Base64-encoded <iframe src="..."> in data-* attributes, <option value>, or atob()
    b64_patterns = (
        r'\b(?:data-content|data-em|data-video|data-embed|data-iframe)\s*=\s*["\']([A-Za-z0-9+/=_-]{20,2048})["\']',
        r'<option\b[^>]+value=["\']([A-Za-z0-9+/=_-]{24,2048})["\']',
        r'atob\(\s*["\']([A-Za-z0-9+/=_-]{20,2048})["\']\s*\)',
    )
    for pat in b64_patterns:
        for idx, m in enumerate(re.finditer(pat, page_html, re.I)):
            if idx >= 12:
                break
            try:
                raw_b64 = m.group(1)
                padded = raw_b64 + "=" * (-len(raw_b64) % 4)
                decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
            except Exception:
                continue
            if "<iframe" in decoded.lower():
                for sm in re.finditer(r'\bsrc\s*=\s*["\']([^"\']+)["\']', decoded, re.I):
                    _add(sm.group(1), bonus=18)
            elif decoded.startswith(("http://", "https://")):
                _add(decoded, bonus=10)

    scored.sort()
    return [item[2] for item in scored[:4]]


def _extract_web_direct_host_links(page_html: str, base_url: str) -> list[str]:
    """Last-resort <a href> scanner for direct media files or known yt-dlp-supported hosts."""
    if not page_html:
        return []
    scored: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for m in re.finditer(r'<a\b[^>]+href=["\']([^"\']+)["\']', page_html, re.I):
        cleaned = _decode_web_js_url(m.group(1))
        if not cleaned or cleaned.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        resolved = urljoin(base_url, cleaned)
        if not resolved.startswith(("http://", "https://")) or resolved in seen:
            continue
        if _WEB_DIRECT_MEDIA_EXT_RE.search(resolved):
            seen.add(resolved)
            scored.append((0, len(scored), resolved))
        elif _WEB_KNOWN_MIRROR_HOST_RE.match(resolved):
            seen.add(resolved)
            priority = 1 if "pixeldrain.com" in resolved.lower() else 2
            scored.append((priority, len(scored), resolved))
    scored.sort()
    return [item[2] for item in scored[:2]]


def _validate_web_info_formats(info: dict | None) -> dict | None:
    """Filter discovered formats to verified public-DNS URLs (strict SSRF guard)."""
    if not isinstance(info, dict):
        return None
    raw_formats = info.get("formats") or []
    valid_formats = []
    for fmt in raw_formats:
        if not isinstance(fmt, dict) or not isinstance(fmt.get("url"), str):
            continue
        try:
            _assert_public_host_dns(fmt["url"])
            valid_formats.append(fmt)
        except Exception:
            continue
    if valid_formats:
        info["formats"] = valid_formats
        info["url"] = valid_formats[0]["url"]
        if valid_formats[0].get("ext"):
            info["ext"] = valid_formats[0]["ext"]
        return info
    direct_url = info.get("url")
    if isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
        try:
            _assert_public_host_dns(direct_url)
            return info
        except Exception:
            return None
    return None


def _merge_outer_web_meta(info: dict, outer_title: str, outer_thumb: str | None, outer_url: str, fallback_tag: str) -> dict:
    """Keep the outer page's human-readable title/thumbnail when an iframe has a generic one."""
    inner_title = str(info.get("title") or "").strip()
    inner_host = (urlparse(str(info.get("webpage_url") or "")).hostname or "").lower()
    if outer_title and (inner_title.lower() in _WEB_GENERIC_TITLES or inner_title.lower() == inner_host or len(inner_title) < 4):
        info["title"] = outer_title
    if outer_thumb and not info.get("thumbnail"):
        info["thumbnail"] = outer_thumb
    info.setdefault("webpage_url", outer_url)
    info["_petik_fallback"] = fallback_tag
    return info


def _build_direct_web_media_info(media_url: str, outer_title: str, outer_thumb: str | None, referer: str, fallback_tag: str) -> dict:
    path_lower = (urlparse(media_url).path or "").lower()
    ext = "mp4"
    protocol = "https" if media_url.startswith("https://") else "http"
    if path_lower.endswith(".m3u8") or ".m3u8" in path_lower:
        protocol = "m3u8_native"
    elif path_lower.endswith(".webm"):
        ext = "webm"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", urlparse(media_url).path.strip("/")[-40:] or "web-video").strip("-") or "web-video"
    return {
        "id": slug,
        "title": outer_title or (urlparse(media_url).hostname or "Web Video"),
        "uploader": urlparse(referer or media_url).hostname or "",
        "thumbnail": outer_thumb,
        "url": media_url,
        "ext": ext,
        "formats": [{
            "format_id": "web-1",
            "url": media_url,
            "ext": ext,
            "protocol": protocol,
            "vcodec": "unknown",
            "acodec": "unknown",
            "http_headers": {"Referer": referer},
        }],
        "http_headers": {"Referer": referer},
        "webpage_url": referer or media_url,
        "_petik_fallback": fallback_tag,
    }


def _try_ytdlp_embed_extract(embed_url: str, referer: str) -> dict | None:
    """Delegate a discovered public iframe or mirror URL to yt-dlp with Referer."""
    try:
        _assert_public_host_dns(embed_url)
        opts = _yt_common_options("web")
        opts.update({"skip_download": True, "extract_flat": False, "socket_timeout": 15})
        if referer and referer.startswith(("http://", "https://")):
            opts["http_headers"] = {"Referer": referer}
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(embed_url, download=False)
        if not isinstance(info, dict):
            return None
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
            info = entries[0] if entries else None
        if not info:
            return None
        if referer and not (info.get("http_headers") or {}).get("Referer"):
            hdrs = dict(info.get("http_headers") or {})
            hdrs["Referer"] = referer
            info["http_headers"] = hdrs
        return _validate_web_info_formats(info)
    except Exception:
        return None


def _try_web_html_extract(url: str) -> dict | None:
    """SSRF-safe HTML & embedded iframe/JS-player resolver when yt-dlp cannot extract a web page."""
    try:
        fetched = _fetch_public_web_html(url, raise_on_cloudflare=True)
        if not fetched:
            return None
        kind, payload, final_url = fetched
        if kind == "media":
            return _validate_web_info_formats(
                _build_direct_web_media_info(payload, urlparse(final_url).hostname or "Web Video", None, final_url, "web_direct_media")
            )

        page_html = payload
        outer_title, outer_thumb = _extract_web_page_meta(page_html, final_url)

        # Stage 1: direct media tags / JSON-LD / JS player configs / packed JS on main page
        direct_info = _validate_web_info_formats(_parse_web_html_media(page_html, final_url))
        if direct_info:
            return direct_info

        # Stage 2: follow embedded <iframe> players (BFS, max depth 2, max 6 fetches)
        visited: set[str] = {final_url}
        queue: deque[tuple[str, str, int]] = deque()
        for iframe_url in _extract_web_iframe_candidates(page_html, final_url):
            if iframe_url not in visited:
                visited.add(iframe_url)
                queue.append((iframe_url, final_url, 1))

        fetches_used = 0
        while queue and fetches_used < 6:
            iframe_url, parent_url, depth = queue.popleft()
            try:
                _assert_public_host_dns(iframe_url)
            except Exception:
                continue

            if _WEB_DIRECT_MEDIA_EXT_RE.search(iframe_url):
                info = _build_direct_web_media_info(iframe_url, outer_title, outer_thumb, parent_url, "web_iframe_direct")
                valid = _validate_web_info_formats(info)
                if valid:
                    return valid

            fetches_used += 1
            iframe_fetched = _fetch_public_web_html(iframe_url, referer=parent_url, timeout=10)
            if iframe_fetched:
                ikind, ipayload, ifinal = iframe_fetched
                if ikind == "media":
                    info = _build_direct_web_media_info(ipayload, outer_title, outer_thumb, parent_url, "web_iframe_media")
                    valid = _validate_web_info_formats(info)
                    if valid:
                        return valid
                else:
                    parsed_iframe = _validate_web_info_formats(
                        _parse_web_html_media(ipayload, ifinal, referer=ifinal)
                    )
                    if parsed_iframe:
                        return _merge_outer_web_meta(parsed_iframe, outer_title, outer_thumb, final_url, "web_iframe_scanner")
                    if depth < 2:
                        for nested in _extract_web_iframe_candidates(ipayload, ifinal):
                            if nested not in visited:
                                visited.add(nested)
                                queue.append((nested, ifinal, depth + 1))

            # Delegate this iframe URL directly to yt-dlp (handles Blogger, Vimeo, Dailymotion, Mp4upload, etc.)
            ytdlp_info = _try_ytdlp_embed_extract(iframe_url, parent_url)
            if ytdlp_info:
                return _merge_outer_web_meta(ytdlp_info, outer_title, outer_thumb, final_url, "web_iframe_ytdlp")

        # Stage 3: last-resort known public mirror / direct media links (<a href>) on page
        for link_url in _extract_web_direct_host_links(page_html, final_url):
            try:
                _assert_public_host_dns(link_url)
            except Exception:
                continue
            if _WEB_DIRECT_MEDIA_EXT_RE.search(link_url):
                info = _build_direct_web_media_info(link_url, outer_title, outer_thumb, final_url, "web_mirror_direct")
                valid = _validate_web_info_formats(info)
                if valid:
                    return valid
            mirror_info = _try_ytdlp_embed_extract(link_url, final_url)
            if mirror_info:
                return _merge_outer_web_meta(mirror_info, outer_title, outer_thumb, final_url, "web_mirror_ytdlp")

        return None
    except RuntimeError as exc:
        if "cloudflare" in str(exc).lower():
            raise
        return None
    except Exception:
        return None


def _extract_info_impl(url: str) -> dict:
    platform = _normalise_and_validate(url)[1]
    if platform != "youtube":
        if platform == "web":
            url = _resolve_safe_web_url(url)
        options = _yt_common_options(platform)
        options.update({"skip_download": True, "extract_flat": False})
        try:
            with YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception:
            info = None
            if platform == "twitter":
                info = _try_vxtwitter_extract(url)
            elif platform == "tiktok":
                info = _try_tikwm_extract(url)
            elif platform == "dailymotion":
                info = _try_dailymotion_extract(url)
            elif platform == "web":
                info = _try_web_html_extract(url)
            if not info:
                raise
        if not info:
            if platform == "twitter":
                info = _try_vxtwitter_extract(url)
            elif platform == "tiktok":
                info = _try_tikwm_extract(url)
            elif platform == "dailymotion":
                info = _try_dailymotion_extract(url)
            elif platform == "web":
                info = _try_web_html_extract(url)
        if not info:
            raise RuntimeError("Platform tidak mengembalikan informasi media.")
    else:
        provider = _youtube_provider_status()
        _refresh_youtube_provider_diagnostics(provider)
        preferred = _get_cached_youtube_client(url)
        wpc_ready = bool(
            _wpc_status().get("runtimeEnabled")
            and os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower() == "wpc"
        )
        clients = _youtube_client_candidates(bool(provider.get("ready")), preferred, wpc_ready)
        _begin_youtube_diagnostics_attempt(provider, "attempting")
        failures = []
        info = None
        selected_client = None
        last_exception = None
        previous_client = None
        previous_error_code = None
        failure_codes: list[str] = []
        for index, client in enumerate(clients):
            if client == "web_safari_hls" and _youtube_should_skip_hls_retry(previous_client, previous_error_code):
                continue
            _record_youtube_attempt(client, "attempting")
            _update_youtube_diagnostics(lastStrategy=client)
            options = _yt_common_options("youtube", client)
            diagnostic_logger = options.get("logger")
            options.update({"skip_download": True, "extract_flat": False})
            try:
                with YoutubeDL(options) as ydl:
                    candidate = ydl.extract_info(url, download=False)
                if not candidate:
                    raise RuntimeError("YouTube tidak mengembalikan informasi media.")
                hls_only = client == "web_safari_hls"
                if hls_only:
                    has_hls = _youtube_info_has_downloadable_formats(candidate, hls_only=True)
                    _update_youtube_diagnostics(hlsFormatsObserved=bool(has_hls), lastStrategy=client)
                    if not has_hls:
                        raise RuntimeError("web_safari tidak mengembalikan format HLS m3u8.")
                elif not _youtube_info_has_downloadable_formats(candidate):
                    raise RuntimeError(f"YouTube client {client} tidak mengembalikan format yang dapat diunduh.")
                info = candidate
                selected_client = client
                _record_youtube_attempt(client, "success")
                _cache_youtube_client(url, client)
                break
            except Exception as exc:
                last_exception = exc
                observed_429 = bool(getattr(diagnostic_logger, "http_429_seen", False))
                code = "http_429" if observed_429 else _youtube_error_code(exc)
                stage = "http_429" if observed_429 else getattr(diagnostic_logger, "last_stage", None)
                is_rate_limited = observed_429 or code == "http_429"
                if is_rate_limited:
                    _activate_youtube_cooldown(client, stage or "http_429")
                previous_client, previous_error_code = client, code
                failures.append(f"{client}:{code}")
                failure_codes.append(code)
                _record_youtube_attempt(client, "failed", code, stage=stage)
                if _youtube_botcheck_exhausted(failure_codes):
                    _update_youtube_diagnostics(fallbackStopReason="botcheck_limit_reached")
                    break
                if (
                    _youtube_cookie_configured()
                    and len(failure_codes) >= 2
                    and all(fc in {"no_downloadable_formats", "extractor_error", "login_required"} for fc in failure_codes[-2:])
                ):
                    # Stale/rotated cookies fail across every cookie client; jump straight to
                    # the cookieless pass instead of burning RAM across 5+ Deno/yt-dlp retries.
                    _update_youtube_diagnostics(fallbackStopReason="cookie_stale_early_fallback")
                    gc.collect()
                    break
                if is_rate_limited or index >= len(clients) - 1 or not _youtube_should_fallback(exc):
                    break
                gc.collect()
                _youtube_fallback_pause()
        if info is None and _youtube_cookie_configured() and not any(item.endswith(":http_429") for item in failures):
            anon_clients = _youtube_client_candidates(bool(provider.get("ready")), None, wpc_ready, allow_cookies=False)
            for anon_idx, anon_client in enumerate(anon_clients):
                _record_youtube_attempt(f"{anon_client}:anon", "attempting")
                _update_youtube_diagnostics(lastStrategy=f"{anon_client}:anon")
                options = _yt_common_options("youtube", anon_client, use_cookies=False)
                diagnostic_logger = options.get("logger")
                options.update({"skip_download": True, "extract_flat": False})
                try:
                    with YoutubeDL(options) as ydl:
                        candidate = ydl.extract_info(url, download=False)
                    if not candidate:
                        raise RuntimeError("YouTube tidak mengembalikan informasi media.")
                    if not _youtube_info_has_downloadable_formats(candidate):
                        raise RuntimeError(f"YouTube client {anon_client} tidak mengembalikan format yang dapat diunduh.")
                    candidate["_petik_youtube_cookieless"] = True
                    info = candidate
                    selected_client = anon_client
                    _record_youtube_attempt(f"{anon_client}:anon", "success")
                    _cache_youtube_client(url, anon_client)
                    break
                except Exception as exc:
                    last_exception = exc
                    observed_429 = bool(getattr(diagnostic_logger, "http_429_seen", False))
                    code = "http_429" if observed_429 else _youtube_error_code(exc)
                    stage = "http_429" if observed_429 else getattr(diagnostic_logger, "last_stage", None)
                    is_rate_limited = observed_429 or code == "http_429"
                    if is_rate_limited:
                        _activate_youtube_cooldown(anon_client, stage or "http_429")
                    failures.append(f"{anon_client}_anon:{code}")
                    _record_youtube_attempt(f"{anon_client}:anon", "failed", code, stage=stage)
                    if is_rate_limited or anon_idx >= len(anon_clients) - 1 or not _youtube_should_fallback(exc):
                        break
                    gc.collect()
                    _youtube_fallback_pause()
        if info is None and not any(item.endswith(":http_429") for item in failures):
            ios_audio = _try_youtube_innertube_ios_audio(url)
            if ios_audio is not None:
                info = ios_audio
                selected_client = "innertube_ios_audio"
                _record_youtube_attempt("innertube_ios_audio", "success")
            else:
                piped_info = _try_youtube_piped_fallback(url)
                if piped_info is not None:
                    info = piped_info
                    selected_client = "piped_fallback"
                    _record_youtube_attempt("piped_fallback", "success")
        if info is None:
            detail = str(last_exception)[:240] if last_exception else "YouTube tidak mengembalikan media yang dapat diunduh."
            _finish_youtube_diagnostics(
                "failed", failures[-1].split(":", 1)[-1] if failures else "unknown"
            )
            if any(item.endswith(":http_429") for item in failures):
                raise RuntimeError(f"YouTube HTTP Error 429: {detail}")
            raise RuntimeError(f"YouTube gagal pada client yang diuji ({', '.join(failures)}). {detail}")
        info = dict(info)
        info["_petik_youtube_client"] = selected_client

    if info.get("_type") in {"playlist", "multi_video"}:
        entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict)]
        if not entries:
            raise RuntimeError("Postingan tidak memiliki media yang bisa diproses.")
        info = dict(entries[0])
        info["_petik_entries"] = entries[:MAX_GALLERY_SOURCE_ITEMS]
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        raise RuntimeError(f"Durasi melebihi batas {MAX_DURATION_SECONDS // 60} menit.")
    return info


def _media_formats(info: dict) -> list[dict]:
    """Return yt-dlp formats, including formats nested in requested downloads."""
    formats = list(info.get("formats") or [])
    for key in ("requested_formats", "requested_downloads"):
        value = info.get(key) or []
        if isinstance(value, dict):
            value = [value]
        if isinstance(value, list):
            formats.extend(item for item in value if isinstance(item, dict))
    if info.get("url") and not formats:
        formats.append(info)
    return formats


def _codec_present(value) -> bool:
    return bool(value and str(value).lower() != "none")


def _available_options(info: dict, platform: str) -> tuple[list[dict], list[dict]]:
    if platform == "soundcloud":
        return [], [{"id": "best", "label": "MP3 · kualitas terbaik"}]

    formats = _media_formats(info)
    heights: set[int] = set()
    has_video = _codec_present(info.get("vcodec"))
    has_audio = _codec_present(info.get("acodec"))
    video_extensions = {"mp4", "webm", "mov", "m4v", "mkv", "flv", "3gp"}
    audio_extensions = {"mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "weba"}
    image_extensions = {"jpg", "jpeg", "png", "webp", "gif", "avif", "heic"}
    for fmt in formats:
        fmt_ext = str(fmt.get("ext") or "").lower()
        fmt_proto = str(fmt.get("protocol") or "").lower()
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        height = fmt.get("height")
        v_none = _is_none_codec(vcodec)
        a_none = _is_none_codec(acodec)
        if _codec_present(acodec) or (not a_none and fmt_ext in audio_extensions):
            has_audio = True
        is_video_fmt = (
            _codec_present(vcodec)
            or (
                not v_none
                and fmt_ext not in image_extensions
                and fmt_ext not in audio_extensions
                and (
                    (isinstance(height, (int, float)) and 0 < height <= 4320)
                    or fmt_ext in video_extensions
                    or "m3u8" in fmt_proto
                )
            )
        )
        if is_video_fmt:
            has_video = True
            if isinstance(height, (int, float)) and 0 < height <= 4320:
                heights.add(int(height))
            if not a_none and (fmt_ext in video_extensions or "m3u8" in fmt_proto):
                has_audio = True
    # Some social extractors expose a single direct URL instead of a formats array.
    # Infer the media type from its extension only when codec metadata is absent.
    ext = str(info.get("ext") or "").lower()
    if info.get("url") and not has_video and not has_audio:
        if ext in image_extensions:
            pass
        elif ext in video_extensions or (not ext and platform not in {"soundcloud", "pinterest"}):
            has_video = True
        elif ext in audio_extensions or platform == "soundcloud":
            has_audio = True
    # The user chooses an upper bound; yt-dlp picks the best available format under it.
    video_options = [{"id": "max", "label": "Terbaik yang tersedia"}] if has_video else []
    for height in sorted(heights, reverse=True):
        video_options.append({"id": str(height), "label": f"Maksimal {height}p"})
    audio_options = [{"id": "best", "label": "MP3 · kualitas terbaik"}] if has_audio else []
    return video_options, audio_options


def _safe_preview_url(value) -> str | None:
    """Accept only public HTTP(S) media URLs on standard ports suitable for browser direct links."""
    if not isinstance(value, str) or len(value) > 8192:
        return None
    try:
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        port = parsed.port
        if port is not None and port not in (80, 443):
            return None
        host = parsed.hostname.rstrip(".").lower()
        if not host or host == "localhost" or host.endswith(_BLOCKED_WEB_SUFFIXES):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not _is_public_ip(address):
            return None
        return value.strip()
    except Exception:
        return None


def _is_none_codec(value) -> bool:
    """True only when yt-dlp explicitly says "none" (bukan sekadar tidak dilaporkan)."""
    return isinstance(value, str) and value.strip().lower() == "none"


def _preview_url(info: dict, platform: str) -> str | None:
    """Choose a browser-friendly progressive stream for inline video preview."""
    if platform == "soundcloud":
        return None
    candidates = []
    for fmt in _media_formats(info):
        url = _safe_preview_url(fmt.get("url"))
        if not url:
            continue
        vcodec, acodec = fmt.get("vcodec"), fmt.get("acodec")
        # "none" berarti pasti tidak ada; None/kosong berarti tidak dilaporkan.
        # Video-only streams are valid previews (they may be silent in-browser).
        # Do not reject them merely because the source exposes audio as a separate track.
        if _is_none_codec(vcodec) or (_is_none_codec(acodec) and platform != "tiktok"):
            continue
        ext = str(fmt.get("ext") or "").lower()
        protocol = str(fmt.get("protocol") or "").lower()
        if ext in {item.lstrip(".") for item in IMAGE_EXTENSIONS} | {"m3u8", "mpd"} or "m3u8" in protocol or "dash" in protocol:
            continue
        known = _codec_present(vcodec) and _codec_present(acodec)
        if not known and ext not in {"mp4", "mov", "m4v", "webm"}:
            continue
        height = fmt.get("height")
        height = int(height) if isinstance(height, (int, float)) and height > 0 else 0
        candidates.append((0 if known else 1, 0 if ext == "mp4" else 1, 0 if 0 < height <= 720 else 1, -min(height or 720, 720), url))
    if candidates:
        candidates.sort()
        return candidates[0][-1]

    root_url = _safe_preview_url(info.get("url"))
    ext = str(info.get("ext") or "").lower()
    if root_url and not _is_none_codec(info.get("vcodec")) and not _is_none_codec(info.get("acodec")) \
            and ext not in ({item.lstrip(".") for item in IMAGE_EXTENSIONS} | {"mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "m3u8", "mpd"}):
        return root_url
    return None


def _preview_hls_url(info: dict, platform: str) -> str | None:
    """Choose a browser-playable HLS (.m3u8) stream (for Safari native HLS preview)
    when progressive MP4 preview is unavailable (e.g. Dailymotion)."""
    if platform in {"soundcloud", "spotify", "applemusic"}:
        return None
    candidates = []
    for fmt in _media_formats(info):
        url = _safe_preview_url(fmt.get("url"))
        if not url:
            continue
        ext = str(fmt.get("ext") or "").lower()
        protocol = str(fmt.get("protocol") or "").lower()
        path = (urlparse(url).path or "").lower()
        if not (ext == "m3u8" or "m3u8" in protocol or path.endswith(".m3u8")):
            continue
        vcodec, acodec = fmt.get("vcodec"), fmt.get("acodec")
        if _is_none_codec(vcodec) or (_is_none_codec(acodec) and platform != "tiktok"):
            continue
        height = fmt.get("height")
        height = int(height) if isinstance(height, (int, float)) and height > 0 else 0
        candidates.append((0 if 0 < height <= 720 else 1, -min(height or 720, 720), url))
    if candidates:
        candidates.sort()
        return candidates[0][-1]
    for key in ("manifest_url", "url"):
        cand = _safe_preview_url(info.get(key))
        if cand and (urlparse(cand).path or "").lower().endswith(".m3u8"):
            return cand
    return None


def _preview_direct_url(info: dict | None, platform: str) -> str | None:
    """Return a direct browser preview only when no server-only auth headers are required.

    Native video playback can request byte ranges from the media CDN directly. When
    extractor metadata says the origin needs cookies, authorization, referer, or
    origin headers, keep the normal Petik range proxy as the reliable fallback.
    YouTube remains proxied because its signed/PO-token stream URLs are more fragile.
    """
    if not isinstance(info, dict) or platform == "youtube":
        return None
    headers = info.get("http_headers") or {}
    if not isinstance(headers, dict):
        return None
    restricted = {"authorization", "cookie", "proxy-authorization", "referer", "origin", "x-csrf-token"}
    if any(str(key).strip().lower() in restricted for key in headers):
        return None
    return _preview_url(info, platform)


def _direct_media_urls(info: dict | None, platform: str) -> dict[str, str | None]:
    """Return independently usable progressive media URLs, even if Petik's save pipeline later fails."""
    if not isinstance(info, dict):
        return {"video": None, "audio": None}

    video_url = _preview_url(info, platform)
    audio_candidates: list[tuple[int, str]] = []
    audio_extensions = {"mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "weba", "webm"}
    for fmt in _media_formats(info):
        direct = _safe_preview_url(fmt.get("url"))
        if not direct:
            continue
        ext = str(fmt.get("ext") or "").lower()
        protocol = str(fmt.get("protocol") or "").lower()
        if ext in {"m3u8", "mpd"} or "m3u8" in protocol or "dash" in protocol:
            continue
        acodec, vcodec = fmt.get("acodec"), fmt.get("vcodec")
        audio_only = _is_none_codec(vcodec) and _codec_present(acodec)
        if not audio_only and vcodec is None and ext in audio_extensions:
            audio_only = True
        if audio_only and (ext in audio_extensions or not ext):
            rank = 0 if ext in {"mp3", "m4a"} else 1
            audio_candidates.append((rank, direct))

    if not audio_candidates:
        root_url = _safe_preview_url(info.get("url"))
        ext = str(info.get("ext") or "").lower()
        if root_url and ext in audio_extensions and (info.get("vcodec") is None or _is_none_codec(info.get("vcodec"))):
            audio_candidates.append((0 if ext in {"mp3", "m4a"} else 1, root_url))

    audio_url = sorted(audio_candidates, key=lambda item: item[0])[0][1] if audio_candidates else None
    return {"video": video_url, "audio": audio_url}


def _safe_thumbnail(info: dict) -> str | None:
    thumb = info.get("thumbnail")
    if not isinstance(thumb, str):
        return None
    try:
        parsed = urlparse(thumb)
        return thumb if parsed.scheme in {"http", "https"} and parsed.hostname else None
    except Exception:
        return None


def _gallery_command() -> str | None:
    return shutil.which("gallery-dl")


def _image_extension_from_url(value: str) -> str | None:
    """Resolve common image extensions from a CDN path or signed query string."""
    parsed = urlparse(value)
    suffix = Path(unquote(parsed.path)).suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        return suffix

    query = parse_qs(parsed.query, keep_blank_values=False)
    for key in ("format", "fm", "ext", "extension", "image_format", "mime", "mime_type", "content_type", "filename", "file", "name"):
        for raw in query.get(key, []):
            candidate = unquote(str(raw)).lower().strip()
            if "image/" in candidate:
                candidate = candidate.split("image/", 1)[1].split(";", 1)[0]
            candidate = candidate.split("?", 1)[0].split("#", 1)[0]
            ext = Path(candidate).suffix.lower()
            if ext in IMAGE_EXTENSIONS:
                return ext
            candidate = candidate.lstrip(".")
            if f".{candidate}" in IMAGE_EXTENSIONS:
                return f".{candidate}"
            if candidate in {item.lstrip(".") for item in IMAGE_EXTENSIONS}:
                return f".{candidate}"
    return None


VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".3gp", ".ts", ".m3u8", ".mpd"}
DIRECT_VIDEO_EXTENSIONS = VIDEO_EXTENSIONS - {".ts", ".m3u8", ".mpd"}


def _is_direct_video_url(value: str) -> bool:
    extension = _video_extension_from_url(value)
    return extension in DIRECT_VIDEO_EXTENSIONS if extension else False


def _video_extension_from_url(value: str) -> str | None:
    try:
        parsed = urlparse(value)
        suffix = Path(unquote(parsed.path)).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            return suffix
        query = parse_qs(parsed.query, keep_blank_values=False)
        for key in ("format", "fm", "ext", "extension", "mime", "mime_type", "content_type", "filename", "file", "name"):
            for raw in query.get(key, []):
                token = unquote(str(raw)).lower().strip().split(";", 1)[0]
                if token.startswith("video/"):
                    token = token.split("/", 1)[1]
                if token in {item.lstrip(".") for item in VIDEO_EXTENSIONS}:
                    return f".{token}"
                suffix = Path(token.split("?", 1)[0]).suffix.lower()
                if suffix in VIDEO_EXTENSIONS:
                    return suffix
    except Exception:
        return None
    return None


def _audio_extension_from_url(value: str) -> str | None:
    try:
        parsed = urlparse(value)
        suffix = Path(unquote(parsed.path)).suffix.lower()
        if suffix in AUDIO_EXTENSIONS:
            return suffix
        query = parse_qs(parsed.query, keep_blank_values=False)
        for key in ("format", "fm", "ext", "extension", "mime", "mime_type", "content_type", "filename", "file", "name"):
            for raw in query.get(key, []):
                token = unquote(str(raw)).lower().strip().split(";", 1)[0]
                if token.startswith("audio/"):
                    token = token.split("/", 1)[1]
                if token in {item.lstrip(".") for item in AUDIO_EXTENSIONS}:
                    return f".{token}"
                candidate = Path(token.split("?", 1)[0]).suffix.lower()
                if candidate in AUDIO_EXTENSIONS:
                    return candidate
    except Exception:
        return None
    return None


def _media_url_key(value: str) -> str:
    parsed = urlparse(value)
    return f"{(parsed.hostname or '').lower()}{unquote(parsed.path).lower()}"


def _normalise_media_items(items: list[dict]) -> list[dict]:
    """Merge extractor manifests, deduplicate CDN URLs and assign stable ordered IDs."""
    unique: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        item_type = item.get("type") or ("video" if item.get("kind") == "video" else "audio" if item.get("kind") == "audio" else "photo")
        if item_type not in {"photo", "video", "audio"}:
            continue
        value = item["url"]
        if urlparse(value).scheme != "https" or not _safe_preview_url(value):
            continue
        key = _media_url_key(value)
        if key not in unique:
            unique[key] = {**item, "type": item_type, "kind": "video" if item_type == "video" else "audio" if item_type == "audio" else "image"}
        else:
            old = unique[key]
            if not old.get("thumbnail") and item.get("thumbnail"):
                old["thumbnail"] = item["thumbnail"]
            if not old.get("duration") and item.get("duration"):
                old["duration"] = item["duration"]
    ordered = sorted(unique.values(), key=lambda item: int(item.get("sourceIndex") or item.get("id") or 999999))
    result: list[dict] = []
    counters = {"photo": 0, "video": 0, "audio": 0}
    for index, item in enumerate(ordered[:MAX_GALLERY_ITEMS], 1):
        item_type = item["type"]
        counters[item_type] += 1
        prefix = {"video": "video", "audio": "audio", "photo": "foto"}[item_type]
        extension = str(item.get("extension") or {"video": "mp4", "audio": "m4a", "photo": "jpg"}[item_type]).lstrip(".")
        item["kind"] = "video" if item_type == "video" else "audio" if item_type == "audio" else "image"
        item["id"] = index
        item["index"] = index
        item["extension"] = extension
        item["filename"] = f"{prefix}-{counters[item_type]:03d}.{extension}"
        item["label"] = f"{prefix.title()} {counters[item_type]}"
        item["directUrl"] = _safe_preview_url(item.get("directUrl")) or item["url"]
        result.append(item)
    return result


def _media_photo_alias(items: list[dict]) -> list[dict]:
    """Legacy photoItems contract: photo-only IDs remain compact and sequential."""
    photos = [dict(item) for item in items if item.get("type") == "photo"]
    for index, item in enumerate(photos, 1):
        item["mediaIndex"] = item.get("id")
        item["id"] = index
        item["label"] = f"Foto {index}"
        item["filename"] = f"foto-{index:03d}.{item.get('extension') or 'jpg'}"
    return photos


def _parse_gallery_media_urls(output: str) -> list[dict]:
    """Parse ordered gallery-dl URLs for supported image, video and audio attachments."""
    found: list[dict] = []
    seen: set[str] = set()
    source_index = 0
    for raw in (output or "").splitlines():
        value = raw.strip().strip('"').strip("'")
        if not value.startswith(("https://", "http://")):
            continue
        source_index += 1
        if source_index > MAX_GALLERY_SOURCE_ITEMS:
            break
        try:
            parsed = urlparse(value)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                continue
            image_ext = _image_extension_from_url(value)
            video_ext = _video_extension_from_url(value)
            audio_ext = _audio_extension_from_url(value)
            if image_ext:
                item_type, suffix = "photo", image_ext
            elif video_ext and video_ext not in {".m3u8", ".mpd", ".ts"}:
                item_type, suffix = "video", video_ext
            elif audio_ext:
                item_type, suffix = "audio", audio_ext
            else:
                continue
            key = _media_url_key(value)
            if key in seen:
                continue
            seen.add(key)
            prefix = {"video": "video", "audio": "audio", "photo": "foto"}[item_type]
            count = sum(1 for item in found if item["type"] == item_type) + 1
            filename = Path(unquote(parsed.path)).name
            if not Path(filename).suffix:
                filename = f"{prefix}-{count:03d}{suffix}"
            found.append({
                "id": len(found) + 1, "sourceIndex": source_index, "type": item_type,
                "kind": "video" if item_type == "video" else "audio" if item_type == "audio" else "image", "url": value, "directUrl": value,
                "thumbnail": value if item_type == "photo" else None, "extension": suffix.lstrip("."),
                "filename": filename[:160], "label": f"{prefix.title()} {count}",
            })
        except Exception:
            continue
        if len(found) >= MAX_GALLERY_ITEMS:
            break
    return _normalise_media_items(found)


def _parse_gallery_urls(output: str) -> list[dict]:
    """Legacy photo-only parser retaining gallery-dl's original source numbers."""
    media = _parse_gallery_media_urls(output)
    photos = [dict(item) for item in media if item.get("type") == "photo"]
    for item in photos:
        item["id"] = int(item.get("sourceIndex") or item.get("id") or 0)
        item["kind"] = "image"
        item.pop("type", None)
    return photos


def _gallery_list_media(url: str, platform: str) -> list[dict]:
    """Enumerate one ordered, mixed gallery-dl manifest for a public post."""
    if platform not in GALLERY_PLATFORMS:
        return []
    executable = _gallery_command()
    if not executable:
        return []
    command = [executable, "--config-ignore", "--no-input", "--no-colors", "--quiet",
               "--range", f"1-{MAX_GALLERY_SOURCE_ITEMS}", "--get-urls", "--", url]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=40, check=False)
        if result.returncode not in (0, 1):
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            if detail:
                print(f"[gallery-dl:{platform}] {detail[-1][:300]}")
            return []
        return _parse_gallery_media_urls(result.stdout)
    except subprocess.TimeoutExpired:
        print(f"[gallery-dl:{platform}] timeout after 40 seconds")
        return []
    except OSError as exc:
        print(f"[gallery-dl:{platform}] unavailable: {exc}")
        return []


def _gallery_list_images(url: str, platform: str) -> list[dict]:
    """Backward-compatible photo-only view over the ordered mixed manifest."""
    return [dict(item) for item in _gallery_list_media(url, platform) if item.get("type") == "photo"]


def _gallery_list_videos(url: str, platform: str) -> list[dict]:
    """Backward-compatible video-only view over the ordered mixed manifest."""
    return [dict(item) for item in _gallery_list_media(url, platform) if item.get("type") == "video"]


def _gallery_source_indices(media_items: list[dict], selected_ids: list[int]) -> list[int]:
    """Translate UI's sequential mixed-media IDs to gallery-dl's source item numbers."""
    lookup = {int(item.get("id")): int(item.get("sourceIndex") or item.get("id"))
              for item in media_items if isinstance(item, dict) and item.get("id") is not None}
    if any(item_id not in lookup for item_id in selected_ids):
        raise RuntimeError("Pilihan media tidak cocok dengan daftar sumber. Ambil ulang tautannya.")
    return [lookup[item_id] for item_id in selected_ids]


def _gallery_dl_indices_for_items(url: str, platform: str, selected_items: list[dict]) -> list[int]:
    """Map selected CDN objects back to gallery-dl item numbers for safe fallback."""
    manifest = _gallery_list_media(url, platform)
    by_url = {_media_url_key(str(item.get("url") or "")): int(item.get("sourceIndex") or item.get("id") or 0)
              for item in manifest}
    mapped = []
    for item in selected_items:
        key = _media_url_key(str(item.get("url") or ""))
        source_index = by_url.get(key)
        if not source_index:
            raise RuntimeError("Extractor cadangan tidak menemukan media terpilih yang sama. Ambil ulang tautannya.")
        mapped.append(source_index)
    return mapped


def _gallery_download_failures(media_items: list[dict], selected_ids: list[int], source_indices: list[int], files: list[Path]) -> list[dict]:
    """Report partial gallery-dl results by matching the source number in each filename."""
    downloaded_sources: set[int] = set()
    for file_path in files:
        match = re.match(r"^0*(\d+)(?:[._-]|$)", file_path.name)
        if match:
            downloaded_sources.add(int(match.group(1)))
    by_id = {int(item.get("id")): item for item in media_items
             if isinstance(item, dict) and item.get("id") is not None}
    failures: list[dict] = []
    for media_id, source_index in zip(selected_ids, source_indices):
        if source_index in downloaded_sources:
            continue
        item = by_id.get(media_id, {})
        media_type = item.get("type") or ("video" if item.get("kind") == "video" else "photo")
        failures.append({
            "id": media_id,
            "type": media_type,
            "message": "Extractor tidak mengembalikan berkas untuk item ini.",
        })
    return failures

def _safe_social_media_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        return bool(
            parsed.scheme == "https" and host and not parsed.username and not parsed.password
            and any(host.endswith(suffix) for suffix in SOCIAL_MEDIA_SUFFIXES)
            and (parsed.port is None or parsed.port == 443)
        )
    except Exception:
        return False


PINTEREST_MEDIA_HOSTS = {"pinimg.com"}
REDDIT_MEDIA_HOSTS = {"v.redd.it", "i.redd.it", "preview.redd.it", "external-preview.redd.it", "redditmedia.com"}


def _safe_hosted_media_url(value: str, allowed_hosts: set[str]) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        return bool(
            parsed.scheme == "https" and host and not parsed.username and not parsed.password
            and any(host == suffix or host.endswith("." + suffix) for suffix in allowed_hosts)
            and (parsed.port is None or parsed.port == 443)
        )
    except Exception:
        return False


def _safe_pinterest_media_url(value: str) -> bool:
    return _safe_hosted_media_url(value, PINTEREST_MEDIA_HOSTS)


def _safe_reddit_media_url(value: str) -> bool:
    return _safe_hosted_media_url(value, REDDIT_MEDIA_HOSTS)


@contextmanager
def _safe_hosted_media_stream(client: httpx.Client, url: str, validator):
    """Stream approved public CDN URLs and validate every redirect target."""
    current = url
    for _ in range(5):
        if not validator(current):
            raise RuntimeError("Alamat CDN media tidak lolos pemeriksaan keamanan.")
        with client.stream("GET", current) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise RuntimeError("CDN mengirim pengalihan tanpa alamat tujuan.")
                target = urljoin(current, location)
                if not validator(target):
                    raise RuntimeError("Pengalihan CDN ke host di luar daftar aman ditolak.")
                current = target
                continue
            if not validator(str(response.url)):
                raise RuntimeError("Host CDN tujuan tidak termasuk daftar aman.")
            yield response
            return
    raise RuntimeError("Terlalu banyak pengalihan dari CDN media.")


def _instagram_shortcode_to_media_id(shortcode: str) -> str:
    """Convert an Instagram shortcode to its numeric media ID (base64 alphabet)."""
    if len(shortcode) > 28:
        shortcode = shortcode[:-28]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    value = 0
    for char in shortcode:
        try:
            digit = alphabet.index(char)
        except ValueError as exc:
            raise ValueError("Kode postingan Instagram tidak valid.") from exc
        value = value * 64 + digit
    if value <= 0:
        raise ValueError("Kode postingan Instagram tidak valid.")
    return str(value)


def _instagram_best_image(node: dict) -> str | None:
    image_url = node.get("display_url") or node.get("display_src") or node.get("thumbnail_src")
    if isinstance(image_url, str) and _safe_social_media_url(image_url):
        return image_url
    versions = node.get("image_versions2")
    candidates = versions.get("candidates") if isinstance(versions, dict) else []
    if not isinstance(candidates, list):
        candidates = []
    candidates = [item for item in candidates if isinstance(item, dict)
                  and isinstance(item.get("url"), str) and _safe_social_media_url(item["url"])]
    resources = node.get("display_resources")
    if not candidates and isinstance(resources, list):
        candidates = [{"url": item.get("src"), "width": item.get("config_width") or item.get("width") or 0,
                       "height": item.get("config_height") or item.get("height") or 0}
                      for item in resources if isinstance(item, dict) and isinstance(item.get("src"), str)
                      and _safe_social_media_url(item["src"])]
    best = max(candidates, key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0)) if candidates else None
    return best.get("url") if best else None


def _instagram_best_video(node: dict) -> str | None:
    candidates = node.get("video_versions")
    if isinstance(candidates, list):
        candidates = [item for item in candidates if isinstance(item, dict)
                      and isinstance(item.get("url"), str) and _safe_social_media_url(item["url"])
                      and _is_direct_video_url(item["url"])]
        best = max(candidates, key=lambda item: (
            int(item.get("width") or 0) * int(item.get("height") or 0),
            int(item.get("type") or 0), int(item.get("bitrate") or 0)
        )) if candidates else None
        if best:
            return best["url"]
    for key in ("video_url", "url"):
        value = node.get(key)
        if isinstance(value, str) and _safe_social_media_url(value) and _is_direct_video_url(value):
            return value
    return None


def _instagram_media_items(media: dict | list) -> list[dict]:
    """Normalize logged-out Instagram post/carousel data without dropping videos."""
    if isinstance(media, list):
        nodes = media
    elif isinstance(media, dict) and isinstance(media.get("carousel_media"), list):
        nodes = media["carousel_media"]
    else:
        sidecar = media.get("edge_sidecar_to_children") if isinstance(media, dict) else None
        edges = sidecar.get("edges") if isinstance(sidecar, dict) else None
        nodes = [edge.get("node") for edge in edges if isinstance(edge, dict) and isinstance(edge.get("node"), dict)] if isinstance(edges, list) else [media]

    items: list[dict] = []
    seen: set[str] = set()
    for source_index, node in enumerate(nodes, 1):
        if not isinstance(node, dict):
            continue
        is_video = (node.get("is_video") is True or str(node.get("media_type") or "") == "2"
                    or bool(node.get("video_versions") or node.get("video_url")))
        if is_video:
            media_url = _instagram_best_video(node)
            if not media_url:
                # A video poster is decorative; do not expose it as a photo.
                continue
            extension = _video_extension_from_url(media_url) or ".mp4"
            thumbnail = _instagram_best_image(node) or node.get("thumbnail_url")
            item_type = "video"
        else:
            media_url = _instagram_best_image(node)
            if not media_url:
                continue
            extension = _image_extension_from_url(media_url) or ".jpg"
            thumbnail = media_url
            item_type = "photo"
        canonical = _media_url_key(media_url)
        if canonical in seen:
            continue
        seen.add(canonical)
        count = sum(1 for item in items if item["type"] == item_type) + 1
        prefix = "video" if item_type == "video" else "foto"
        filename = f"{prefix}-{count:03d}{extension}"
        items.append({
            "id": len(items) + 1, "sourceIndex": source_index, "type": item_type,
            "kind": "video" if item_type == "video" else "image",
            "url": media_url, "directUrl": media_url,
            "thumbnail": thumbnail if isinstance(thumbnail, str) and _safe_social_media_url(thumbnail) else None,
            "extension": extension.lstrip("."), "filename": filename,
            "label": f"{prefix.title()} {count}",
            "duration": node.get("video_duration") or node.get("duration") if item_type == "video" else None,
        })
        if len(items) >= MAX_GALLERY_ITEMS:
            break
    return items


def _instagram_photo_items(media: dict | list) -> list[dict]:
    """Backward-compatible photo-only view of the Instagram mixed-media parser."""
    photos = [dict(item) for item in _instagram_media_items(media) if item.get("type") == "photo"]
    for index, item in enumerate(photos, 1):
        item["mediaIndex"] = item.get("id")
        item["id"] = index
        item["label"] = f"Foto {index}"
        item["filename"] = f"foto-{index:03d}.{item.get('extension') or 'jpg'}"
    return photos


def _instagram_find_product_info(root: object) -> dict | list | None:
    """Walk Instagram page JSON and locate the logged-out product payload."""
    stack = [root]
    visited = 0
    while stack and visited < 200_000:
        value = stack.pop()
        visited += 1
        if isinstance(value, dict):
            media = value.get("xig_polaris_media")
            if isinstance(media, dict):
                product = media.get("if_not_gated_logged_out")
                if isinstance(product, (dict, list)):
                    return product
            # Legacy/older page JSON variants.
            for key in ("xdt_shortcode_media", "shortcode_media"):
                candidate = value.get(key)
                if isinstance(candidate, dict):
                    return candidate
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return None



def _is_meta_page_url(value: str, platform: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.port not in (None, 443):
            return False
        if platform == "instagram":
            return host == "instagram.com" or host.endswith(".instagram.com")
        return host in {"facebook.com", "fb.com", "fb.watch", "fb.me"} or host.endswith(".facebook.com")
    except Exception:
        return False


class _CappedHttpResponse:
    """Lightweight response container holding at most max_bytes read from an HTTP stream."""

    def __init__(self, status_code: int, headers, url: str, body: bytes, json_override=None):
        self.status_code = int(status_code)
        self.headers = headers or {}
        self.url = str(url or "")
        self.content = body
        self._text: str | None = None
        self._json_override = json_override

    @property
    def text(self) -> str:
        if self._text is None:
            self._text = self.content.decode("utf-8", errors="replace")
        return self._text

    def json(self):
        if not self.content and callable(self._json_override):
            return self._json_override()
        return json.loads(self.text)


def _read_capped_chunks(iterator, max_bytes: int = MAX_PUBLIC_HTML_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in iterator:
        if not chunk:
            continue
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", errors="replace")
        remaining = max_bytes - total
        if remaining <= 0:
            break
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            total += remaining
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _capped_curl_get(session, url: str, *, headers: dict | None = None, timeout: int = 14, params: dict | None = None, max_bytes: int = MAX_PUBLIC_HTML_BYTES) -> _CappedHttpResponse:
    kwargs = {"headers": headers, "timeout": timeout, "allow_redirects": False}
    if params is not None:
        kwargs["params"] = params
    try:
        resp = session.get(url, stream=True, **kwargs)
    except TypeError:
        resp = session.get(url, **kwargs)
    try:
        status = int(resp.status_code)
        resp_headers = getattr(resp, "headers", None) or {}
        final_url = str(getattr(resp, "url", url) or url)
        if status in (301, 302, 303, 307, 308):
            return _CappedHttpResponse(status, resp_headers, final_url, b"")
        json_override = None
        if hasattr(resp, "iter_content"):
            try:
                body = _read_capped_chunks(resp.iter_content(chunk_size=65536), max_bytes)
            except TypeError:
                body = _read_capped_chunks(resp.iter_content(), max_bytes)
        else:
            raw = getattr(resp, "content", None)
            if isinstance(raw, (bytes, bytearray)):
                body = bytes(raw[:max_bytes])
            else:
                body = str(getattr(resp, "text", "") or "").encode("utf-8", errors="replace")[:max_bytes]
            if not body and hasattr(resp, "json"):
                json_override = resp.json
        return _CappedHttpResponse(status, resp_headers, final_url, body, json_override=json_override)
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _capped_httpx_get(client, url: str, *, headers: dict | None = None, params: dict | None = None, max_bytes: int = MAX_PUBLIC_HTML_BYTES) -> _CappedHttpResponse:
    if hasattr(client, "stream"):
        kwargs = {}
        if headers is not None:
            kwargs["headers"] = headers
        if params is not None:
            kwargs["params"] = params
        with client.stream("GET", url, **kwargs) as resp:
            status = int(resp.status_code)
            resp_headers = getattr(resp, "headers", None) or {}
            final_url = str(getattr(resp, "url", url) or url)
            if status in (301, 302, 303, 307, 308):
                return _CappedHttpResponse(status, resp_headers, final_url, b"")
            body = _read_capped_chunks(resp.iter_bytes(65536), max_bytes)
            return _CappedHttpResponse(status, resp_headers, final_url, body)
    kwargs = {}
    if headers is not None:
        kwargs["headers"] = headers
    if params is not None:
        kwargs["params"] = params
    resp = client.get(url, **kwargs) if kwargs else client.get(url)
    status = int(resp.status_code)
    resp_headers = getattr(resp, "headers", None) or {}
    final_url = str(getattr(resp, "url", url) or url)
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        body = bytes(raw[:max_bytes])
    else:
        body = str(getattr(resp, "text", "") or "").encode("utf-8", errors="replace")[:max_bytes]
    json_override = resp.json if (not body and hasattr(resp, "json")) else None
    return _CappedHttpResponse(status, resp_headers, final_url, body, json_override=json_override)


def _curl_meta_page_get(session, url: str, *, headers: dict, timeout: int, platform: str, params: dict | None = None):
    """Fetch an Instagram/Facebook page while restricting redirects and capping HTML at 3 MB."""
    current = url
    current_params = params
    for _ in range(5):
        if not _is_meta_page_url(current, platform):
            raise RuntimeError("Pengalihan halaman Meta ke host di luar platform ditolak.")
        response = _capped_curl_get(session, current, headers=headers, timeout=timeout, params=current_params, max_bytes=MAX_PUBLIC_HTML_BYTES)
        current_params = None
        if response.status_code in (301, 302, 303, 307, 308):
            location = getattr(response, "headers", {}).get("location")
            if not location:
                raise RuntimeError("Halaman Meta mengirim pengalihan tanpa alamat tujuan.")
            target = urljoin(current, location)
            if not _is_meta_page_url(target, platform):
                raise RuntimeError("Pengalihan halaman Meta ke host di luar platform ditolak.")
            current = target
            continue
        final_url = str(getattr(response, "url", current))
        if not _is_meta_page_url(final_url, platform):
            raise RuntimeError("Host akhir halaman Meta tidak termasuk daftar yang diizinkan.")
        return response
    raise RuntimeError("Terlalu banyak pengalihan halaman Meta.")

def _instagram_public_media(url: str) -> list[dict]:
    """Best-effort logged-out Instagram resolver returning ordered photos and videos."""
    if not HAS_CURL_CFFI or curl_requests is None:
        return []
    match = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    if not match:
        return []
    shortcode = match.group(1)
    try:
        media_id = _instagram_shortcode_to_media_id(shortcode)
    except ValueError:
        return []

    session = None
    try:
        # curl_cffi accepts impersonation in Session(...); assigning a property later
        # does not configure the underlying TLS/browser fingerprint.
        session = curl_requests.Session(impersonate="chrome")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        home = _curl_meta_page_get(session, "https://www.instagram.com/", headers=headers, timeout=14, platform="instagram")
        home_html = str(getattr(home, "text", "") or "")
        page = _curl_meta_page_get(session, url, headers=headers, timeout=14, platform="instagram")
        if page.status_code != 200:
            print(f"[instagram-public-gallery] post page HTTP {page.status_code}")
            return []
        page_html = str(getattr(page, "text", "") or "")
        combined_html = home_html + "\n" + page_html

        # The current logged-out query initializes its LSD token on the home page.
        lsd = ""
        eqmc = re.search(r'<script\b[^>]*\bid=["\']__eqmc["\'][^>]*>(.*?)</script>', combined_html, re.I | re.S)
        if eqmc:
            try:
                eqmc_data = json.loads(eqmc.group(1))
                lsd = str(eqmc_data.get("l") or "") if isinstance(eqmc_data, dict) else ""
            except Exception:
                pass
        if not lsd:
            lsd_match = re.search(r'\["LSD",\[\],\{"token":"([^"\\]+)', combined_html)
            lsd = lsd_match.group(1) if lsd_match else ""

        try:
            csrf = session.cookies.get("csrftoken")
        except Exception:
            csrf = None
        api_check = None
        try:
            api_check = _curl_meta_page_get(
                session,
                "https://www.instagram.com/api/v1/web/get_ruling_for_content/",
                params={"content_type": "MEDIA", "target_id": media_id},
                headers={**headers, "X-IG-App-ID": "936619743392459", "X-ASBD-ID": "359341",
                         "X-IG-WWW-Claim": "0", "Origin": "https://www.instagram.com", "Referer": url}, timeout=12, platform="instagram",
            )
        except Exception as exc:
            print(f"[instagram-public-gallery] access check: {str(exc)[:180]}")
        if api_check is not None and api_check.status_code == 200:
            try:
                if (api_check.json() or {}).get("status") != "ok":
                    csrf = None
            except Exception:
                csrf = None

        if lsd:
            try:
                response = session.post(
                    "https://www.instagram.com/api/graphql",
                    data={
                        "lsd": lsd,
                        "fb_api_caller_class": "RelayModern",
                        "fb_api_req_friendly_name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
                        "server_timestamps": "true",
                        "variables": json.dumps({"media_id": media_id}, separators=(",", ":")),
                        "doc_id": INSTAGRAM_GRAPHQL_DOC_ID,
                    },
                    headers={
                        **headers,
                        "X-IG-App-ID": "936619743392459",
                        "X-ASBD-ID": "359341",
                        "X-IG-WWW-Claim": "0",
                        "Origin": "https://www.instagram.com",
                        "X-FB-Friendly-Name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
                        "X-CSRFToken": csrf or "",
                        "X-FB-LSD": lsd,
                        "X-Requested-With": "XMLHttpRequest",
                        "Referer": url,
                        "Accept": "*/*",
                    }, timeout=14, allow_redirects=False,
                )
                if response.status_code == 200 and _is_meta_page_url(str(getattr(response, "url", "https://www.instagram.com/api/graphql")), "instagram"):
                    payload = response.json()
                    product = _instagram_find_product_info(payload)
                    if product:
                        media_items = _instagram_media_items(product)
                        if media_items:
                            return media_items
            except Exception as exc:
                print(f"[instagram-public-gallery] GraphQL: {str(exc)[:240]}")

        # The page itself can contain the same prefetched JSON when GraphQL is disabled.
        for raw_json in re.findall(r'<script\b[^>]*\bdata-sjs[^>]*>(\{.+?\})</script>', page_html, re.I | re.S):
            try:
                product = _instagram_find_product_info(json.loads(html_lib.unescape(raw_json)))
                if product:
                    media_items = _instagram_media_items(product)
                    if media_items:
                        return media_items
            except Exception:
                continue
        print("[instagram-public-gallery] no public mixed-media payload was exposed")
        return []
    except Exception as exc:
        print(f"[instagram-public-gallery] {str(exc)[:240]}")
        return []
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass


def _instagram_public_gallery(url: str) -> list[dict]:
    """Backward-compatible Instagram photo-only gallery resolver."""
    return [item for item in _instagram_public_media(url) if item.get("type") == "photo"]


def _facebook_target_ids(value: str) -> set[str]:
    """Return post/photo identifiers explicitly present in a Facebook URL."""
    try:
        parsed = urlparse(value)
    except Exception:
        return set()
    query = parse_qs(parsed.query, keep_blank_values=False)
    identifiers: set[str] = set()
    for key in ("fbid", "story_fbid", "post_id", "video_id", "media_id", "photo_id", "v"):
        for item in query.get(key, []):
            item = str(item).strip()
            if item and len(item) <= 160:
                identifiers.add(item)
    parts = [part for part in parsed.path.split("/") if part]
    for index, part in enumerate(parts[:-1]):
        if part.lower() in {"posts", "videos", "photos", "permalink", "reel", "reels"}:
            candidate = parts[index + 1].split("?", 1)[0]
            if candidate and len(candidate) <= 160:
                identifiers.add(candidate)
    return identifiers


def _facebook_photo_url_from_node(node: dict) -> str | None:
    """Read only the image URL belonging to a structured Facebook Photo node."""
    image = node.get("image")
    candidates = []
    if isinstance(image, dict):
        candidates.extend([image.get("uri"), image.get("url"), image.get("src")])
    elif isinstance(image, str):
        candidates.append(image)
    for key in ("photo_image", "thumbnail", "preferred_thumbnail"):
        value = node.get(key)
        if isinstance(value, dict):
            candidates.extend([value.get("uri"), value.get("url"), value.get("src")])
        elif isinstance(value, str):
            candidates.append(value)
    for value in candidates:
        if isinstance(value, str) and _safe_social_media_url(value) and _image_extension_from_url(value):
            return value
    return None


def _facebook_collect_target_attachment_photos(target: dict) -> list[str]:
    """Walk only the attachment subtree of a URL-matched post/photo object."""
    relation_keys = {
        "attachments", "all_subattachments", "nodes", "edges", "media", "attachment",
        "style_type_renderer", "styles", "target", "target_group", "comet_sections",
        "content", "story", "attached_story", "image", "photo",
    }
    photos: list[str] = []
    seen: set[str] = set()
    stack: list[object] = [target]
    visited = 0
    while stack and visited < 100_000 and len(photos) < MAX_GALLERY_ITEMS:
        value = stack.pop()
        visited += 1
        if isinstance(value, dict):
            typename = str(value.get("__typename") or "")
            is_photo = typename == "Photo" or value.get("__isMedia") == "Photo"
            if is_photo:
                image_url = _facebook_photo_url_from_node(value)
                if image_url:
                    canonical = image_url.split("?", 1)[0]
                    if canonical not in seen:
                        seen.add(canonical)
                        photos.append(image_url)
                continue
            for key in relation_keys:
                child = value.get(key)
                if isinstance(child, (dict, list)):
                    stack.append(child)
        elif isinstance(value, list):
            stack.extend(value)
    return list(reversed(photos))


def _facebook_photo_items_from_html(page_html: str, source_url: str | None = None) -> list[dict]:
    """Extract only post-scoped Facebook photos; never scrape arbitrary page CDN URLs.

    Open Graph images are authoritative for the requested page. Additional album
    images are accepted only from a structured Photo attachment subtree whose
    owning post/photo identifier matches the supplied URL or its canonical og:url.
    Broad URL harvesting is intentionally forbidden because Facebook pages also
    embed recommendations, profile pictures, reaction assets, and unrelated cards.
    """
    if not isinstance(page_html, str) or not page_html:
        return []
    html_text = html_lib.unescape(page_html)
    html_text = (html_text.replace(r"\/", "/").replace(r"\u0026", "&")
                 .replace(r"\u003d", "=").replace(r"\u003A", ":").replace(r"\u003a", ":"))

    target_ids = _facebook_target_ids(source_url or "")
    candidates: list[str] = []
    canonical_urls: list[str] = []
    meta_entries: list[tuple[str, str]] = []

    for tag in re.findall(r"<meta\b[^>]*>", html_text, re.I):
        prop = re.search(r"\b(?:property|name)\s*=\s*([\"'])(.*?)\1", tag, re.I)
        content = re.search(r"\bcontent\s*=\s*([\"'])(.*?)\1", tag, re.I)
        if not (prop and content):
            continue
        meta_name = prop.group(2).lower()
        meta_value = html_lib.unescape(content.group(2)).replace("&amp;", "&")
        meta_entries.append((meta_name, meta_value))
        if meta_name in {"og:url", "twitter:url"}:
            canonical_urls.append(meta_value)

    source_parsed = urlparse(source_url or "")
    source_query = parse_qs(source_parsed.query)
    is_video_page = (
        source_parsed.path.lower().startswith(("/watch", "/video.php"))
        or "/videos/" in source_parsed.path.lower()
        or bool(source_query.get("v") or source_query.get("video_id"))
        or any(name in {"og:video", "og:video:url", "og:video:secure_url", "twitter:player"}
               for name, _value in meta_entries)
        or any(name == "og:type" and value.lower().startswith("video") for name, value in meta_entries)
    )
    for meta_name, meta_value in meta_entries:
        if meta_name in {"og:image", "og:image:url", "twitter:image"} and not is_video_page:
            candidates.append(meta_value)

    for canonical_url in canonical_urls:
        target_ids.update(_facebook_target_ids(canonical_url))

    # Search only JSON script payloads, then bind photo nodes to a post/photo object
    # that carries an identifier found in the requested URL. Do not scrape all URLs.
    script_pattern = re.compile(
        r"<script\b(?=[^>]*(?:\btype\s*=\s*[\"']application/json[\"']|\bdata-sjs\b))[^>]*>(.*?)</script>",
        re.I | re.S,
    )
    id_keys = ("id", "post_id", "postID", "story_id", "story_fbid", "legacy_story_id", "top_level_post_id", "fbid")
    for script in script_pattern.finditer(html_text):
        raw = script.group(1).strip()
        if raw.startswith("for (;;);"):
            raw = raw[len("for (;;);"):]
        try:
            root = json.loads(raw)
        except Exception:
            continue
        stack = [root]
        visited = 0
        while stack and visited < 200_000:
            value = stack.pop()
            visited += 1
            if isinstance(value, dict):
                values = {str(value.get(key)).strip() for key in id_keys if value.get(key) is not None}
                if target_ids and values.intersection(target_ids):
                    candidates.extend(_facebook_collect_target_attachment_photos(value))
                # Broad traversal is used only to locate the target's ID-bearing
                # node; actual media collection remains restricted to that node's
                # attachment subtree above.
                stack.extend(child for child in value.values() if isinstance(child, (dict, list)))
            elif isinstance(value, list):
                stack.extend(value)

    photos: list[dict] = []
    seen: set[str] = set()
    for value in candidates:
        value = str(value).replace("&amp;", "&").strip()
        if not _safe_social_media_url(value):
            continue
        suffix = _image_extension_from_url(value)
        if not suffix:
            continue
        parsed = urlparse(value)
        dedupe = f"{(parsed.hostname or '').lower()}{unquote(parsed.path).lower()}"
        if dedupe in seen:
            continue
        seen.add(dedupe)
        filename = Path(unquote(parsed.path)).name
        if not Path(filename).suffix:
            filename = f"foto-{len(photos) + 1:03d}{suffix}"
        photos.append({
            "id": len(photos) + 1, "url": value, "thumbnail": value,
            "extension": suffix.lstrip("."), "filename": filename[:160],
            "label": f"Foto {len(photos) + 1}", "kind": "image",
        })
        if len(photos) >= MAX_GALLERY_ITEMS:
            break
    return photos

def _facebook_public_gallery(url: str) -> list[dict]:
    """Best-effort logged-out Facebook post/photo page parser; no account cookies."""
    if not HAS_CURL_CFFI or curl_requests is None:
        return []
    session = None
    try:
        session = curl_requests.Session(impersonate="chrome")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        response = _curl_meta_page_get(session, url, headers=headers, timeout=16, platform="facebook")
        final_url = str(getattr(response, "url", url))
        if response.status_code != 200:
            print(f"[facebook-public-gallery] page HTTP {response.status_code}")
            return []
        page_html = str(getattr(response, "text", "") or "")
        if "login/?" in final_url.lower() or "login" in page_html[:5000].lower() and "og:image" not in page_html[:5000].lower():
            print("[facebook-public-gallery] Facebook returned a login wall")
            return []
        photos = _facebook_photo_items_from_html(page_html, url)
        if not photos:
            print("[facebook-public-gallery] no public CDN image URLs found")
        return photos
    except Exception as exc:
        print(f"[facebook-public-gallery] {str(exc)[:240]}")
        return []
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass

def _safe_threads_media_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        return bool(
            parsed.scheme == "https" and host and not parsed.username and not parsed.password
            and any(host.endswith(suffix) for suffix in THREADS_MEDIA_SUFFIXES)
            and (parsed.port is None or parsed.port == 443)
        )
    except Exception:
        return False


def _threads_meta_attributes(tag: str) -> dict[str, str]:
    """Parse quoted or unquoted HTML attributes without depending on their order."""
    attrs: dict[str, str] = {}
    pattern = r'''([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))'''
    for match in re.finditer(pattern, tag, re.I):
        key = match.group(1).lower()
        value = next((part for part in match.groups()[1:] if part is not None), "")
        attrs[key] = html_lib.unescape(value).strip()
    return attrs


def _threads_shortcode_from_url(value: str) -> str | None:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme and (parsed.scheme != "https" or not (host in THREADS_PAGE_HOSTS or any(host.endswith("." + base) for base in THREADS_PAGE_HOSTS))):
            return None
        match = re.search(r"(?:/@[^/]+/post/|/t/)([A-Za-z0-9_-]+)", parsed.path)
        return match.group(1) if match else None
    except Exception:
        return None


def _threads_page_shortcode(url: str, page_html: str, final_url: str | None = None) -> str | None:
    """Resolve a share URL to its canonical post shortcode.

    For /share/ links the short token is not the post shortcode. The canonical
    metadata and the actual final URL after redirects are the only safe keys
    for matching the target among the many posts embedded on a Threads page.
    """
    direct = _threads_shortcode_from_url(url)
    if direct:
        return direct

    metadata_urls: list[str] = []
    for tag in re.findall(r"<(?:meta|link)\b[^>]*>", page_html, re.I):
        attrs = _threads_meta_attributes(tag)
        if tag.lower().startswith("<meta"):
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key in {"og:url", "twitter:url", "url"} and attrs.get("content"):
                metadata_urls.append(attrs["content"])
        else:
            rel = {part.lower() for part in (attrs.get("rel") or "").split()}
            if "canonical" in rel and attrs.get("href"):
                metadata_urls.append(attrs["href"])

    # Page metadata is usually authoritative; the transport URL is the
    # fallback when a share page omits or misorders canonical metadata.
    for candidate in metadata_urls + ([final_url] if final_url else []):
        code = _threads_shortcode_from_url(candidate)
        if code:
            return code
    return None


def _threads_post_code(post: dict) -> str | None:
    for key in ("code", "shortcode", "short_code"):
        value = post.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _threads_collect_post_dicts(page_html: str) -> list[dict]:
    """Read media-bearing public post JSON nodes from application/json/data-sjs."""
    scripts = re.finditer(
        r"<script\b(?=[^>]*(?:\btype=['\"]application/json['\"]|\bdata-sjs(?:\s|=|>)))[^>]*>(.*?)</script>",
        page_html, re.I | re.S,
    )
    posts: list[dict] = []
    media_keys = {
        "video_versions", "video_dash_manifest", "image_versions2", "carousel_media",
        "edge_sidecar_to_children", "display_url", "display_resources", "thumbnail_src",
    }
    node_count = 0
    for script in scripts:
        try:
            root = json.loads(html_lib.unescape(script.group(1)))
        except Exception:
            continue
        stack = [root]
        while stack and node_count < 200_000:
            item = stack.pop()
            node_count += 1
            if isinstance(item, dict):
                if _threads_post_code(item) and media_keys.intersection(item):
                    posts.append(item)
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
    return posts


def _threads_media_entries(post: dict) -> list[dict]:
    """Return ordered slide records across native Threads and GraphQL shapes."""
    entries = post.get("carousel_media")
    if isinstance(entries, list) and entries:
        return [item for item in entries if isinstance(item, dict)]

    sidecar = post.get("edge_sidecar_to_children")
    if isinstance(sidecar, dict):
        edges = sidecar.get("edges")
        if isinstance(edges, list):
            output = []
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                node = edge.get("node")
                if isinstance(node, dict):
                    output.append(node)
            if output:
                return output
        children = sidecar.get("children")
        if isinstance(children, list):
            return [item.get("node", item) for item in children if isinstance(item, dict) and isinstance(item.get("node", item), dict)]

    for key in ("children", "items", "media_items"):
        values = post.get(key)
        if isinstance(values, list) and values and all(isinstance(item, dict) for item in values):
            return values

    media = post.get("media")
    if isinstance(media, dict):
        nested = _threads_media_entries(media) if media is not post else []
        if nested:
            return nested
        if any(key in media for key in ("video_versions", "video_url", "image_versions2", "display_url")):
            return [media]
    return [post]


def _threads_best_image(media: dict) -> str | None:
    versions = media.get("image_versions2")
    candidates = versions.get("candidates") if isinstance(versions, dict) else None
    valid: list[tuple[int, str]] = []
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            candidate_url = candidate.get("url")
            if not isinstance(candidate_url, str) or not _safe_threads_media_url(candidate_url):
                continue
            width = candidate.get("width") if isinstance(candidate.get("width"), (int, float)) else 0
            height = candidate.get("height") if isinstance(candidate.get("height"), (int, float)) else 0
            valid.append((int(width * height), candidate_url))

    for key in ("display_resources", "display_images"):
        resources = media.get(key)
        if isinstance(resources, list):
            for resource in resources:
                if not isinstance(resource, dict):
                    continue
                candidate_url = resource.get("src") or resource.get("url")
                if not isinstance(candidate_url, str) or not _safe_threads_media_url(candidate_url):
                    continue
                width = resource.get("config_width") or resource.get("width") or 0
                height = resource.get("config_height") or resource.get("height") or 0
                valid.append((int(width or 0) * int(height or 0), candidate_url))

    for key in ("display_url", "display_src", "thumbnail_src", "image_url"):
        candidate_url = media.get(key)
        if isinstance(candidate_url, str) and _safe_threads_media_url(candidate_url):
            valid.append((0, candidate_url))
    return max(valid, default=(0, None), key=lambda pair: pair[0])[1]


def _threads_is_profile_image_url(value: str | None) -> bool:
    """Reject recognizable Threads/Instagram profile-avatar image paths."""
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
        path = unquote(parsed.path).lower()
        query = parsed.query.lower()
        return bool(
            re.search(r"/t51\.2885-19(?:/|$)", path)
            or any(token in path for token in ("profile_pic", "profile-picture", "profile_photo", "/avatar/", "avatar_"))
            or ("s150x150" in query and "t51.2885-19" in path)
        )
    except Exception:
        return False


def _threads_open_graph_items(page_html: str) -> list[dict]:
    """Very conservative fallback for clearly direct, non-avatar OG media."""
    meta: dict[str, str] = {}
    for tag in re.findall(r"<meta\b[^>]*>", page_html, re.I):
        attrs = _threads_meta_attributes(tag)
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        value = attrs.get("content")
        if key and value and key not in meta:
            meta[key] = value
    video_url = meta.get("og:video") or meta.get("og:video:url") or meta.get("twitter:player:stream")
    image_url = meta.get("og:image") or meta.get("twitter:image")
    result: list[dict] = []
    if video_url and _safe_threads_media_url(video_url) and _is_direct_video_url(video_url):
        ext = _video_extension_from_url(video_url) or ".mp4"
        result.append({"id": 1, "sourceIndex": 1, "type": "video", "kind": "video", "url": video_url,
                       "directUrl": video_url, "thumbnail": image_url if image_url and _safe_threads_media_url(image_url) and not _threads_is_profile_image_url(image_url) else None,
                       "extension": ext.lstrip("."), "filename": f"video-001{ext}", "label": "Video 1"})
    elif image_url and _safe_threads_media_url(image_url) and not _threads_is_profile_image_url(image_url):
        ext = _image_extension_from_url(image_url) or ".jpg"
        result.append({"id": 1, "sourceIndex": 1, "type": "photo", "kind": "image", "url": image_url,
                       "directUrl": image_url, "thumbnail": image_url, "extension": ext.lstrip("."),
                       "filename": f"foto-001{ext}", "label": "Foto 1"})
    return result


def _threads_video_url(media: dict) -> str | None:
    versions = media.get("video_versions")
    candidates = [item for item in versions if isinstance(item, dict)] if isinstance(versions, list) else []
    valid = [item for item in candidates if isinstance(item.get("url"), str)
             and _safe_threads_media_url(item["url"]) and _is_direct_video_url(item["url"])]
    best = max(valid, key=lambda item: (
        int(item.get("width") or 0) * int(item.get("height") or 0), int(item.get("type") or 0)
    )) if valid else None
    value = best.get("url") if best else media.get("video_url")
    if isinstance(value, str) and _safe_threads_media_url(value) and _is_direct_video_url(value):
        return value
    return None


def _threads_media_items(url: str, page_html: str, final_url: str | None = None) -> list[dict]:
    """Return only the exact target Threads post's ordered photo/video slides."""
    posts = _threads_collect_post_dicts(page_html)
    target = _threads_page_shortcode(url, page_html, final_url=final_url)
    selected_candidates = [post for post in posts if _threads_post_code(post) == target] if target else []

    if selected_candidates:
        # Threads may repeat the same post JSON node in multiple payloads. Use
        # the copy with the most usable media entries rather than the first one.
        selected = max(selected_candidates, key=lambda post: len(_threads_media_entries(post)))
    elif not target and len(posts) == 1:
        selected = posts[0]
    else:
        # Never let og:image (often the account avatar) stand in for a post
        # when structured post data exists but the target could not be matched.
        if posts:
            return []
        return _normalise_media_items(_threads_open_graph_items(page_html))

    items: list[dict] = []
    seen: set[str] = set()
    media_entries = _threads_media_entries(selected)
    # Some mixed Threads payloads put the leading video rendition on the post
    # object itself while carousel_media contains only the image slides. Include
    # that post-level video once, before the child slides, if no child exposes a
    # usable direct video URL. URL-path dedupe below prevents duplicate slides.
    root_video_url = _threads_video_url(selected)
    child_video_urls = {
        _threads_video_url(entry.get("node") if isinstance(entry.get("node"), dict) else entry)
        for entry in media_entries if isinstance(entry, dict)
    }
    if root_video_url and root_video_url not in child_video_urls:
        media_entries = [selected] + media_entries
    for source_index, raw_media in enumerate(media_entries, 1):
        if not isinstance(raw_media, dict):
            continue
        media = raw_media.get("node") if isinstance(raw_media.get("node"), dict) else raw_media
        is_video = (
            str(media.get("media_type") or "") == "2"
            or media.get("is_video") is True
            or bool(media.get("video_versions"))
            or bool(media.get("video_url"))
        )
        if is_video:
            media_url = _threads_video_url(media)
            if not media_url:
                continue  # A poster/thumbnail is not a downloadable video.
            item_type = "video"
            extension = _video_extension_from_url(media_url) or ".mp4"
            thumbnail = _threads_best_image(media)
        else:
            media_url = _threads_best_image(media)
            item_type = "photo"
            extension = _image_extension_from_url(media_url) if media_url else None
            thumbnail = media_url
        if not media_url or not _safe_threads_media_url(media_url):
            continue
        if item_type == "photo" and _threads_is_profile_image_url(media_url):
            continue
        canonical = _media_url_key(media_url)
        if canonical in seen:
            continue
        seen.add(canonical)
        count = sum(1 for item in items if item["type"] == item_type) + 1
        prefix = "video" if item_type == "video" else "foto"
        extension = extension or (".mp4" if item_type == "video" else ".jpg")
        items.append({
            "id": len(items) + 1, "sourceIndex": source_index, "type": item_type,
            "kind": "video" if item_type == "video" else "image",
            "url": media_url, "directUrl": media_url,
            "thumbnail": thumbnail if isinstance(thumbnail, str) and _safe_threads_media_url(thumbnail) else None,
            "extension": extension.lstrip("."), "filename": f"{prefix}-{count:03d}{extension}",
            "label": f"{prefix.title()} {count}",
            "duration": media.get("video_duration") or media.get("duration") if item_type == "video" else None,
        })
        if len(items) >= MAX_GALLERY_ITEMS:
            break
    # An exact post was found. Do not substitute page-level OG metadata when
    # one or more individual slide URLs are missing.
    return _normalise_media_items(items)

def _threads_photo_items(url: str, page_html: str) -> list[dict]:
    """Backward-compatible photo-only view of the Threads media parser."""
    photos = [dict(item) for item in _threads_media_items(url, page_html) if item.get("type") == "photo"]
    for index, item in enumerate(photos, 1):
        item["id"] = index
        item["label"] = f"Foto {index}"
        item["filename"] = f"foto-{index:03d}.{item.get('extension') or 'jpg'}"
    return photos


@contextmanager
def _safe_threads_stream(client: httpx.Client, url: str, *, media: bool = False):
    """Follow only same-platform or approved CDN redirects; avoid open-redirect SSRF."""
    current = url
    for _ in range(5):
        parsed_current = urlparse(current)
        current_host = (parsed_current.hostname or "").lower()
        current_allowed = _safe_threads_media_url(current) if media else (
            parsed_current.scheme == "https" and not parsed_current.username and not parsed_current.password
            and (parsed_current.port is None or parsed_current.port == 443)
            and (current_host in THREADS_PAGE_HOSTS or any(current_host.endswith("." + base) for base in THREADS_PAGE_HOSTS))
        )
        if not current_allowed:
            raise RuntimeError("Alamat sumber berada di luar daftar host HTTPS yang diizinkan.")
        with client.stream("GET", current) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise RuntimeError("Platform mengirim pengalihan tanpa alamat tujuan.")
                target = urljoin(current, location)
                parsed = urlparse(target)
                host = (parsed.hostname or "").lower()
                allowed = _safe_threads_media_url(target) if media else (
                    parsed.scheme == "https" and any(host == base or host.endswith("." + base) for base in THREADS_PAGE_HOSTS)
                )
                if not allowed:
                    raise RuntimeError("Pengalihan ke host di luar daftar aman ditolak.")
                current = target
                continue
            final_url = str(response.url)
            allowed = _safe_threads_media_url(final_url) if media else (
                (urlparse(final_url).hostname or "").lower() in THREADS_PAGE_HOSTS
                or any((urlparse(final_url).hostname or "").lower().endswith("." + base) for base in THREADS_PAGE_HOSTS)
            )
            if not allowed:
                raise RuntimeError("Host tujuan tidak termasuk sumber Threads yang diizinkan.")
            yield response
            return
    raise RuntimeError("Terlalu banyak pengalihan dari sumber Threads.")


def _fetch_threads_page_with_url(url: str) -> tuple[str, str]:
    headers = {
        "User-Agent": THREADS_CRAWLER_UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    timeout = httpx.Timeout(12.0, connect=8.0)
    with httpx.Client(timeout=timeout, follow_redirects=False, headers=headers) as client:
        with _safe_threads_stream(client, url) as response:
            if response.status_code in (401, 403):
                raise RuntimeError("Postingan Threads membatasi akses publik atau meminta login.")
            if response.status_code == 404:
                raise RuntimeError("Postingan Threads tidak ditemukan atau sudah dihapus.")
            if response.status_code == 429:
                raise RuntimeError("Threads membatasi permintaan sementara. Coba lagi nanti.")
            if not response.is_success:
                raise RuntimeError(f"Halaman Threads gagal diakses (HTTP {response.status_code}).")
            final_url = str(response.url)
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > THREADS_MAX_PAGE_BYTES:
                    raise RuntimeError("Halaman Threads terlalu besar untuk diproses.")
                chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace"), final_url


def _fetch_threads_page(url: str) -> str:
    """Compatibility wrapper returning only the HTML body."""
    return _fetch_threads_page_with_url(url)[0]

def _threads_list_media(url: str) -> list[dict]:
    try:
        page_html, final_url = _fetch_threads_page_with_url(url)
        items = _threads_media_items(url, page_html, final_url=final_url)
        if not items:
            print("[threads-gallery] no public photo/video data matched the requested post")
        return items
    except Exception as exc:
        print(f"[threads-gallery] {str(exc)[:300]}")
        return []


def _threads_list_images(url: str) -> list[dict]:
    """Backward-compatible photo-only listing."""
    return [item for item in _threads_list_media(url) if item.get("type") == "photo"]


def _extension_from_mime(content_type: str) -> str | None:
    return {
        "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
        "image/webp": "webp", "image/gif": "gif", "image/avif": "avif",
        "image/heic": "heic", "image/heif": "heic",
    }.get(content_type.lower())


def _audio_extension_from_mime(content_type: str) -> str | None:
    return {
        "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/aac": "aac",
        "audio/wav": "wav", "audio/x-wav": "wav", "audio/flac": "flac", "audio/ogg": "ogg",
        "audio/opus": "opus", "audio/webm": "weba", "audio/x-ms-wma": "wma",
    }.get(content_type.lower())


def _looks_like_image(data: bytes, content_type: str) -> bool:
    if data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")) or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp" and (b"avif" in data[8:16] or b"heic" in data[8:16] or b"heix" in data[8:16] or b"mif1" in data[8:16]):
        return True
    return False



@contextmanager
def _safe_social_stream(client: httpx.Client, url: str):
    """Download a media URL while allowing redirects only to known Meta CDNs."""
    current = url
    for _ in range(5):
        if not _safe_social_media_url(current):
            raise RuntimeError("Alamat CDN media tidak lolos pemeriksaan keamanan.")
        with client.stream("GET", current) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise RuntimeError("CDN mengirim pengalihan tanpa alamat tujuan.")
                target = urljoin(current, location)
                if not _safe_social_media_url(target):
                    raise RuntimeError("Pengalihan CDN ke host di luar daftar aman ditolak.")
                current = target
                continue
            if not _safe_social_media_url(str(response.url)):
                raise RuntimeError("Host CDN tujuan tidak termasuk daftar aman.")
            yield response
            return
    raise RuntimeError("Terlalu banyak pengalihan dari CDN media.")


def _looks_like_video(data: bytes, content_type: str) -> bool:
    if content_type.startswith("video/"):
        return True
    # MP4/MOV family files carry an ISO-BMFF ftyp box near the start.
    return len(data) >= 12 and data[4:8] == b"ftyp"


def _video_extension_from_mime(content_type: str) -> str | None:
    return {
        "video/mp4": "mp4", "video/x-m4v": "m4v", "video/quicktime": "mov",
        "video/webm": "webm", "video/3gpp": "3gp", "video/x-msvideo": "avi",
    }.get(content_type.lower())


def _gallery_settings(payload: dict | None = None) -> dict:
    payload = payload or {}
    allowed = {
        "photoFormat": {"original", "jpg", "png", "webp"},
        "photoResolution": {"max", "1600", "1080", "720"},
        "videoFormat": {"original", "mp4"},
        "videoQuality": {"max", "1080", "720", "480"},
        "audioFormat": {"original", "mp3", "m4a", "wav", "flac"},
        "audioQuality": {"best", "320", "256", "192", "128"},
    }
    defaults = {"photoFormat": "original", "photoResolution": "max", "videoFormat": "original",
                "videoQuality": "max", "audioFormat": "original", "audioQuality": "best"}
    result = {}
    for key, choices in allowed.items():
        value = str(payload.get(key) or defaults[key]).lower().strip()
        result[key] = value if value in choices else defaults[key]
    return result


def _gallery_item_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    return "photo"


def _transcode_media_file(path: Path, media_type: str, settings: dict, max_bytes: int | None = None) -> Path:
    """Apply requested output format/quality. Defaults preserve source bytes."""
    ffmpeg = shutil.which("ffmpeg")
    suffix = path.suffix.lower()
    args = [ffmpeg or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-i", str(path)]
    output = path
    if media_type == "photo":
        requested_format = settings["photoFormat"]
        dimension = settings["photoResolution"]
        needs_scale = dimension != "max"
        if suffix == ".gif" and (requested_format != "original" or needs_scale):
            raise RuntimeError("GIF animasi dipertahankan dalam resolusi dan format asli agar animasinya tidak hilang.")
        target_ext = suffix if requested_format == "original" else f".{requested_format}"
        if target_ext == suffix and not needs_scale:
            return path
        output = path.with_name(path.stem + "-petik" + target_ext)
        if needs_scale:
            args += ["-vf", f"scale=w='min(iw,{dimension})':h='min(ih,{dimension})':force_original_aspect_ratio=decrease"]
        if target_ext == ".jpg":
            args += ["-frames:v", "1", "-q:v", "2"]
        elif target_ext == ".webp":
            args += ["-frames:v", "1", "-c:v", "libwebp", "-quality", "90"]
        elif target_ext == ".png":
            args += ["-frames:v", "1", "-c:v", "png"]
        args += [str(output)]
    elif media_type == "video":
        requested_format = settings["videoFormat"]
        quality = settings["videoQuality"]
        if requested_format == "original" and quality == "max":
            return path
        height = None if quality == "max" else int(quality)
        output_ext = ".mp4" if requested_format == "mp4" or height else suffix
        # Skip costly software libx264 re-encoding when yt-dlp already delivered a compliant MP4
        # at or below the requested height (saves minutes of CPU and avoids 512 MB OOM on Render Free).
        if output_ext == ".mp4" and suffix == ".mp4":
            try:
                probe = subprocess.run(
                    [
                        "ffprobe", "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name,height", "-of", "json", str(path),
                    ],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                if probe.returncode == 0 and probe.stdout:
                    streams = json.loads(probe.stdout).get("streams") or []
                    v_streams = [s for s in streams if s.get("codec_type") == "video"]
                    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
                    v_ok = bool(v_streams) and all(str(s.get("codec_name") or "").lower() in {"h264", "avc1"} for s in v_streams)
                    a_ok = all(str(s.get("codec_name") or "").lower() in {"aac", "mp3"} for s in a_streams)
                    max_h = max((int(s.get("height") or 0) for s in v_streams), default=0)
                    h_ok = (height is None) or (0 < max_h <= height)
                    if v_ok and a_ok and h_ok:
                        return path
            except Exception:
                pass
        output = path.with_name(path.stem + "-petik" + output_ext)
        if height:
            # Force even width/height so libx264 never fails on odd-dimension social videos.
            args += ["-vf", f"scale=w='trunc(min(iw,iw*{height}/ih)/2)*2':h='trunc(min(ih,{height})/2)*2':force_original_aspect_ratio=decrease"]
        else:
            args += ["-vf", "scale=w='trunc(iw/2)*2':h='trunc(ih/2)*2'"]
        if output_ext == ".mp4":
            args += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
        else:
            args += ["-c", "copy"]
        args += [str(output)]
    else:
        requested_format = settings["audioFormat"]
        quality = settings["audioQuality"]
        if requested_format == "original" and quality == "best":
            return path
        target_ext = suffix if requested_format == "original" else f".{requested_format}"
        output = path.with_name(path.stem + "-petik" + target_ext)
        if target_ext == ".mp3":
            args += ["-c:a", "libmp3lame"]
            args += (["-q:a", "0"] if quality == "best" else ["-b:a", f"{quality}k"])
        elif target_ext == ".m4a":
            args += ["-c:a", "aac", "-b:a", f"{quality if quality != 'best' else '256'}k"]
        elif target_ext == ".wav":
            args += ["-c:a", "pcm_s16le"]
        elif target_ext == ".flac":
            args += ["-c:a", "flac", "-compression_level", "0"]
        elif target_ext in {".ogg", ".opus", ".weba", ".webm"}:
            args += ["-c:a", "libopus"]
            if quality != "best": args += ["-b:a", f"{quality}k"]
        elif target_ext == ".aac":
            args += ["-c:a", "aac"]
            if quality != "best": args += ["-b:a", f"{quality}k"]
        elif target_ext == ".wma":
            args += ["-c:a", "wmav2"]
            if quality != "best": args += ["-b:a", f"{quality}k"]
        args += [str(output)]
    if not ffmpeg:
        raise RuntimeError("FFmpeg belum tersedia di server untuk mengubah format atau kualitas media.")
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=TRANSCODE_TIMEOUT_SECONDS, check=False)
        if result.returncode != 0 or not output.exists() or output.stat().st_size <= 0:
            detail = (result.stderr or "Konversi media gagal.").strip().splitlines()[-1][:220]
            raise RuntimeError(detail)
        limit = max_bytes or (MAX_GALLERY_VIDEO_BYTES if media_type == "video" else MAX_GALLERY_FILE_BYTES)
        out_size = output.stat().st_size
        if out_size > limit:
            output.unlink(missing_ok=True)
            raise RuntimeError(
                f"Hasil konversi ({max(1, out_size // (1024 * 1024))} MB) melebihi batas ukuran berkas Petik ({max(1, limit // (1024 * 1024))} MB)."
            )
        path.unlink(missing_ok=True)
        return output
    except subprocess.TimeoutExpired as exc:
        output.unlink(missing_ok=True)
        raise RuntimeError("Konversi media melewati batas waktu server.") from exc


def _extract_audio_from_video_file(path: Path, max_bytes: int | None = None) -> Path:
    """Extract the first real audio stream, copying its codec when a safe container is known."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg belum tersedia untuk mengekstrak audio dari video.")

    codec = ""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if probe.returncode == 0:
                codec = (probe.stdout or "").strip().splitlines()[0].lower() if (probe.stdout or "").strip() else ""
        except subprocess.TimeoutExpired:
            codec = ""
    if not codec:
        raise RuntimeError("Video ini tidak memiliki trek audio yang dapat diekstrak.")

    # For known formats, preserve the original audio bitstream instead of upsampling or
    # re-encoding it. Less common codecs use a compatible AAC/M4A fallback.
    source_containers = {
        "aac": ".m4a", "alac": ".m4a", "mp3": ".mp3", "opus": ".opus",
        "vorbis": ".ogg", "flac": ".flac", "pcm_s16le": ".wav",
        "pcm_s24le": ".wav", "pcm_s32le": ".wav",
    }
    copy_codec = codec in source_containers
    extension = source_containers.get(codec, ".m4a")
    output = path.with_name(path.stem + "-audio" + extension)
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-threads", "1",
            "-i", str(path), "-map", "0:a:0", "-vn"]
    if copy_codec:
        args += ["-c:a", "copy"]
    else:
        args += ["-c:a", "aac", "-b:a", "192k"]
    if extension == ".m4a":
        args += ["-movflags", "+faststart"]
    args += [str(output)]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=TRANSCODE_TIMEOUT_SECONDS, check=False)
        if result.returncode != 0 or not output.exists() or output.stat().st_size <= 0:
            detail = (result.stderr or "").strip().splitlines()
            reason = detail[-1][:180] if detail else "Video tidak memiliki trek audio yang dapat diekstrak."
            if any(term in reason.lower() for term in ("matches no streams", "stream map", "does not contain any stream", "no such file")):
                reason = "Video ini tidak memiliki trek audio yang dapat diekstrak."
            raise RuntimeError(reason)
        limit = max_bytes or MAX_GALLERY_FILE_BYTES
        if output.stat().st_size > limit:
            output.unlink(missing_ok=True)
            raise RuntimeError("Hasil audio melebihi batas ukuran berkas Petik.")
        path.unlink(missing_ok=True)
        return output
    except subprocess.TimeoutExpired as exc:
        output.unlink(missing_ok=True)
        raise RuntimeError("Ekstraksi audio melewati batas waktu server.") from exc


def _info_estimated_filesize(info: dict | None) -> int:
    """Return the largest reported filesize/filesize_approx in bytes from yt-dlp info."""
    if not isinstance(info, dict):
        return 0
    sizes: list[int] = []
    for key in ("filesize", "filesize_approx"):
        val = info.get(key)
        if isinstance(val, (int, float)) and val > 0:
            sizes.append(int(val))
    for fmt in (info.get("formats") or ()):
        if not isinstance(fmt, dict):
            continue
        for key in ("filesize", "filesize_approx"):
            val = fmt.get(key)
            if isinstance(val, (int, float)) and val > 0:
                sizes.append(int(val))
    return max(sizes) if sizes else 0


def _pick_remote_web_audio_source(info: dict | None, fallback_url: str = "") -> tuple[str, dict[str, str]]:
    """Select a direct HTTP(S) media URL and safe headers from yt-dlp web info."""
    if isinstance(info, dict):
        direct = info.get("url")
        if isinstance(direct, str) and direct.startswith(("http://", "https://")):
            return direct, dict(info.get("http_headers") or {})
        formats = [f for f in (info.get("formats") or ()) if isinstance(f, dict) and isinstance(f.get("url"), str) and f["url"].startswith(("http://", "https://"))]
        # Prefer audio-only stream if available, otherwise muxed stream with audio.
        audio_only = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
        with_audio = [f for f in formats if f.get("acodec") not in (None, "none")]
        pool = audio_only or with_audio or formats
        if pool:
            chosen = pool[-1]
            return chosen["url"], dict(chosen.get("http_headers") or info.get("http_headers") or {})
    if fallback_url and fallback_url.startswith(("http://", "https://")):
        return fallback_url, {}
    return "", {}


_NON_PROGRESSIVE_PROTOCOLS = {"m3u8", "m3u8_native", "http_dash_segments", "dash", "ism", "f4m"}


def _is_progressive_media_candidate(url: str, protocol: str = "") -> bool:
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    proto = str(protocol or "").strip().lower()
    if proto in _NON_PROGRESSIVE_PROTOCOLS:
        return False
    path = (urlparse(url).path or "").lower()
    if path.endswith((".m3u8", ".mpd", ".ism", ".f4m")):
        return False
    return True


def _sanitize_stream_headers(headers: dict | None) -> dict[str, str]:
    safe: dict[str, str] = {}
    if not isinstance(headers, dict):
        return safe
    allowed = {"user-agent", "referer", "origin", "accept", "accept-language"}
    for key, val in headers.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        if key.strip().lower() not in allowed:
            continue
        clean_v = val.replace("\r", "").replace("\n", "").strip()
        if clean_v:
            safe[key.strip()] = clean_v
    return safe


def _pick_remote_web_video_source(info: dict | None, fallback_url: str = "") -> tuple[str, dict[str, str]]:
    """Select a direct progressive HTTP(S) video URL (non-HLS/DASH) from yt-dlp web info."""
    if isinstance(info, dict):
        direct = info.get("url")
        if _is_progressive_media_candidate(direct or "", str(info.get("protocol") or "")):
            return str(direct), _sanitize_stream_headers(info.get("http_headers"))
        formats = [
            f for f in (info.get("formats") or ())
            if isinstance(f, dict) and _is_progressive_media_candidate(str(f.get("url") or ""), str(f.get("protocol") or ""))
        ]
        muxed = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")]
        with_video = [f for f in formats if f.get("vcodec") not in (None, "none")]
        pool = muxed or with_video or formats
        if pool:
            chosen = pool[-1]
            return str(chosen["url"]), _sanitize_stream_headers(chosen.get("http_headers") or info.get("http_headers"))
    if fallback_url and _is_progressive_media_candidate(fallback_url):
        return fallback_url, {}
    return "", {}


def _probe_remote_stream_head(stream_url: str, headers: dict[str, str] | None = None) -> dict | None:
    """Safely probe a public progressive media URL for Content-Type and Content-Length."""
    if not _is_progressive_media_candidate(stream_url):
        return None
    safe_url = _resolve_safe_web_url(stream_url)
    req_headers = _sanitize_stream_headers(headers)
    req_headers.setdefault("User-Agent", f"Mozilla/5.0 Petik-Stream-Probe/{APP_VERSION}")
    opener = urllib.request.build_opener(_SafeWebRedirectHandler())
    resp = None
    try:
        try:
            req = urllib.request.Request(safe_url, headers=req_headers, method="HEAD")
            resp = opener.open(req, timeout=15)
        except urllib.error.HTTPError as exc:
            if exc.code in (405, 501):
                range_headers = dict(req_headers)
                range_headers["Range"] = "bytes=0-0"
                req = urllib.request.Request(safe_url, headers=range_headers, method="GET")
                resp = opener.open(req, timeout=15)
            else:
                return None
        status = int(getattr(resp, "status", getattr(resp, "code", 200)) or 200)
        if status >= 400:
            return None
        raw_ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if raw_ct.startswith("text/") or raw_ct in ("application/json", "application/javascript", "application/xhtml+xml"):
            return None
        content_length = 0
        cr = resp.headers.get("Content-Range") or ""
        cr_match = re.search(r"/(\d+)\s*$", cr)
        if cr_match:
            content_length = int(cr_match.group(1))
        else:
            cl = (resp.headers.get("Content-Length") or "").strip()
            if cl.isdigit():
                content_length = int(cl)
        final_url = str(getattr(resp, "geturl", lambda: safe_url)() or safe_url)
        if final_url != safe_url:
            _assert_public_host_dns(final_url)
        media_path = (urlparse(final_url).path or "").lower()
        if not raw_ct or raw_ct in ("application/octet-stream", "binary/octet-stream"):
            if media_path.endswith(".webm"):
                content_type = "video/webm"
            elif media_path.endswith(".mov"):
                content_type = "video/quicktime"
            elif media_path.endswith(".mkv"):
                content_type = "video/x-matroska"
            else:
                content_type = "video/mp4"
        else:
            content_type = raw_ct
        return {
            "url": final_url,
            "headers": req_headers,
            "content_type": content_type,
            "content_length": content_length,
            "accept_ranges": resp.headers.get("Accept-Ranges") or "bytes",
        }
    except Exception:
        return None
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def _extract_audio_from_remote_web_url(
    stream_url: str,
    job_dir: Path,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int | None = None,
) -> Path | None:
    """Stream-extract only the audio track from a public web media URL via FFmpeg.

    This avoids downloading multi-hundred-MB full video files (such as Pixeldrain
    anime episodes) to disk when only the audio track is requested.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not stream_url or not stream_url.startswith(("http://", "https://")):
        return None
    safe_url = _resolve_safe_web_url(stream_url)
    limit = max_bytes or MAX_FILE_BYTES
    output = job_dir / "web-stream-audio.m4a"
    base_args = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-threads", "1",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
    ]
    if headers:
        safe_lines: list[str] = []
        allowed = {"user-agent", "referer", "origin", "accept", "accept-language"}
        for k, v in headers.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            if k.strip().lower() not in allowed:
                continue
            clean_v = v.replace("\r", "").replace("\n", "").strip()
            if clean_v:
                safe_lines.append(f"{k.strip()}: {clean_v}")
        if safe_lines:
            base_args += ["-headers", "\r\n".join(safe_lines) + "\r\n"]
    base_args += ["-i", safe_url, "-map", "0:a:0", "-vn"]

    # Try zero-CPU stream copy first (works for almost all MP4/AAC web videos like Pixeldrain);
    # fall back to AAC 192k only if the source audio codec cannot be muxed into .m4a as-is.
    attempts = (
        ["-c:a", "copy"],
        ["-c:a", "aac", "-b:a", "192k"],
    )
    try:
        for codec_args in attempts:
            output.unlink(missing_ok=True)
            args = base_args + codec_args + ["-movflags", "+faststart", "-fs", str(limit), str(output)]
            result = subprocess.run(args, capture_output=True, text=True, timeout=TRANSCODE_TIMEOUT_SECONDS, check=False)
            if result.returncode == 0 and output.exists() and output.stat().st_size > 0:
                if output.stat().st_size > limit:
                    output.unlink(missing_ok=True)
                    raise RuntimeError("Hasil audio melebihi batas ukuran berkas Petik.")
                return output
            output.unlink(missing_ok=True)
        return None
    except subprocess.TimeoutExpired as exc:
        output.unlink(missing_ok=True)
        raise RuntimeError("Ekstraksi audio melewati batas waktu server.") from exc


def _apply_gallery_mode(files: list[Path], mode: str = "all") -> tuple[list[Path], list[dict]]:
    """Select Carousel output type: video keeps photo/video; audio extracts video tracks and keeps standalone audio."""
    mode = mode if mode in {"video", "audio"} else "all"
    output: list[Path] = []
    failures: list[dict] = []
    for path in files:
        media_type = _gallery_item_type(path)
        if mode == "video" and media_type == "audio":
            path.unlink(missing_ok=True)
            continue
        if mode == "audio" and media_type == "photo":
            path.unlink(missing_ok=True)
            continue
        if mode == "audio" and media_type == "video":
            try:
                output.append(_extract_audio_from_video_file(path))
            except Exception as exc:
                path.unlink(missing_ok=True)
                failures.append({
                    "type": "video", "filename": path.name[:140],
                    "message": str(exc)[:180] or "Video tidak memiliki audio yang bisa diekstrak.",
                })
            continue
        output.append(path)
    return output, failures


def _apply_gallery_settings(files: list[Path], payload: dict | None = None) -> tuple[list[Path], list[dict]]:
    """Apply requested settings per file; keep successful items if one conversion fails."""
    settings = _gallery_settings(payload)
    result: list[Path] = []
    failures: list[dict] = []
    for path in files:
        media_type = _gallery_item_type(path)
        try:
            result.append(_transcode_media_file(path, media_type, settings))
        except Exception as exc:
            failures.append({
                "type": media_type,
                "filename": path.name[:140],
                "message": str(exc)[:180] or "Pengaturan media gagal diterapkan.",
            })
            path.unlink(missing_ok=True)
    return result, failures


def _download_meta_media_items(url: str, platform: str, items: list[dict], indices: list[int], settings: dict | None = None) -> tuple[Path, list[Path], list[dict]]:
    """Stream selected photo/video/audio items to disk independently; keep partial successes."""
    if not indices or len(indices) > MAX_GALLERY_ITEMS:
        raise ValueError(f"Pilih 1 sampai {MAX_GALLERY_ITEMS} media.")
    chosen_indices = set(indices)
    chosen = [item for item in items if item.get("id") in chosen_indices]
    if len(chosen) != len(indices):
        raise RuntimeError("Media tidak lagi tersedia atau urutan galeri berubah. Ambil ulang tautannya.")

    job_dir = Path(tempfile.mkdtemp(prefix=f"{platform}-media-", dir=TEMP_ROOT))
    downloaded: list[Path] = []
    failures: list[dict] = []
    total_bytes = 0
    referer = ("https://www.threads.net/" if platform == "threads" else
               "https://www.instagram.com/" if platform == "instagram" else
               "https://www.facebook.com/" if platform == "facebook" else
               "https://www.pinterest.com/" if platform == "pinterest" else "https://www.reddit.com/")
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
        "Referer": referer, "Accept": "*/*",
    }
    stream_context = _safe_threads_stream if platform == "threads" else _safe_social_stream
    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=12.0), follow_redirects=False, headers=headers) as client:
            for position, item in enumerate(chosen, 1):
                media_type = item.get("type") or ("video" if item.get("kind") == "video" else "photo")
                media_url = str(item.get("url") or "")
                prefix = {"video": "video", "audio": "audio", "photo": "foto"}.get(media_type, "foto")
                extension = str(item.get("extension") or {"video": "mp4", "audio": "m4a", "photo": "jpg"}.get(media_type, "jpg")).lower().lstrip(".")
                path = job_dir / f"{prefix}-{position:03d}.{extension}"
                source: Path | None = None
                try:
                    if item.get("downloadMethod") == "yt-dlp":
                        download_url = item.get("downloadUrl")
                        normalised_download_url, item_platform = _normalise_and_validate(str(download_url or ""))
                        if item_platform != platform:
                            raise RuntimeError("Item playlist tidak cocok dengan platform asal.")
                        if media_type == "video":
                            source, filename, _ = _download_media(normalised_download_url, "video", "max", output_format="original")
                        elif media_type == "audio":
                            source, filename, _ = _download_media(normalised_download_url, "audio", "best", output_format="original", audio_quality="best")
                        else:
                            raise RuntimeError("Jenis media yt-dlp tidak didukung.")
                        source_ext = Path(filename or source.name).suffix.lower() or path.suffix
                        target = job_dir / f"{prefix}-{position:03d}{source_ext}"
                        size = source.stat().st_size
                        limit = MAX_GALLERY_VIDEO_BYTES if media_type == "video" else MAX_GALLERY_FILE_BYTES
                        if size <= 0 or size > limit or total_bytes + size > MAX_GALLERY_TOTAL_BYTES:
                            raise RuntimeError("Ukuran media berada di luar batas unduhan Petik.")
                        shutil.copy2(source, target)
                        downloaded.append(target)
                        total_bytes += size
                        source.unlink(missing_ok=True)
                        if source.parent != job_dir:
                            shutil.rmtree(source.parent, ignore_errors=True)
                        continue
                    validator = (_safe_threads_media_url if platform == "threads" else
                                 _safe_pinterest_media_url if platform == "pinterest" else
                                 _safe_reddit_media_url if platform == "reddit" else _safe_social_media_url)
                    is_safe = validator(media_url)
                    if not is_safe:
                        raise RuntimeError("Alamat CDN media tidak lolos pemeriksaan keamanan.")
                    first_bytes = bytearray()
                    item_bytes = 0
                    if platform == "threads":
                        stream = _safe_threads_stream(client, media_url, media=True)
                    elif platform in {"pinterest", "reddit"}:
                        stream = _safe_hosted_media_stream(client, media_url, validator)
                    else:
                        stream = stream_context(client, media_url)
                    with stream as response:
                        if not response.is_success:
                            raise RuntimeError(f"CDN media gagal diakses (HTTP {response.status_code}).")
                        content_type = (response.headers.get("content-type") or "").split(";", 1)[0].lower()
                        max_bytes = MAX_GALLERY_VIDEO_BYTES if media_type == "video" else MAX_GALLERY_FILE_BYTES
                        with path.open("wb") as destination:
                            for chunk in response.iter_bytes():
                                item_bytes += len(chunk)
                                if item_bytes > max_bytes:
                                    label = {"video": "Video", "audio": "Audio", "photo": "Foto"}.get(media_type, "Media")
                                    raise RuntimeError(f"{label} melebihi batas ukuran per berkas.")
                                if len(first_bytes) < 32:
                                    first_bytes.extend(chunk[:32 - len(first_bytes)])
                                destination.write(chunk)
                    if media_type == "video":
                        if not content_type.startswith("video/") and not _looks_like_video(bytes(first_bytes), content_type):
                            raise RuntimeError("Isi berkas CDN bukan video yang valid.")
                        resolved_extension = _video_extension_from_mime(content_type) or extension
                    elif media_type == "audio":
                        if not content_type.startswith("audio/"):
                            raise RuntimeError("Isi berkas CDN bukan audio yang valid.")
                        resolved_extension = _audio_extension_from_mime(content_type) or extension
                    else:
                        if not content_type.startswith("image/") or not _looks_like_image(bytes(first_bytes), content_type):
                            raise RuntimeError("Isi berkas CDN bukan gambar yang valid.")
                        resolved_extension = _extension_from_mime(content_type) or extension
                    if item_bytes <= 0:
                        raise RuntimeError("CDN mengirim berkas kosong.")
                    if total_bytes + item_bytes > MAX_GALLERY_TOTAL_BYTES:
                        raise RuntimeError("Total media melebihi batas ukuran unduhan galeri.")
                    total_bytes += item_bytes
                    if resolved_extension != extension:
                        corrected = job_dir / f"{prefix}-{position:03d}.{resolved_extension}"
                        path.replace(corrected)
                        path = corrected
                    downloaded.append(path)
                except Exception as exc:
                    path.unlink(missing_ok=True)
                    if source is not None:
                        source.unlink(missing_ok=True)
                        if source.parent != job_dir:
                            shutil.rmtree(source.parent, ignore_errors=True)
                    failures.append({
                        "id": item.get("id"), "type": media_type,
                        "message": str(exc)[:180] or "Media gagal diunduh.",
                    })
        if not downloaded:
            detail = failures[0].get("message") if failures else "Tidak ada berkas yang berhasil diunduh."
            raise RuntimeError(f"Tidak ada media yang berhasil diunduh. {detail}")
        return job_dir, downloaded, failures
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

def _download_social_gallery_items(url: str, platform: str, items: list[dict], indices: list[int], settings: dict | None = None) -> tuple[Path, list[Path], list[dict]]:
    """Compatibility wrapper; supports photos, videos and audio media."""
    return _download_meta_media_items(url, platform, items, indices, settings=settings)

def _download_threads_gallery_files(url: str, indices: list[int]) -> tuple[Path, list[Path], list[dict]]:
    items = _threads_list_media(url)
    return _download_meta_media_items(url, "threads", items, indices)


def _ytdlp_gallery_media_items(info: dict | None, platform: str, source_index_offset: int = 0) -> list[dict]:
    """Expose ordered yt-dlp playlist entries as downloadable media items.

    The page URL is retained separately from the progressive preview URL. Downloads
    are re-extracted through yt-dlp so video-only and audio-only DASH streams are
    merged correctly instead of saving a silent video track.
    """
    if not isinstance(info, dict):
        return []
    entries = info.get("_petik_entries")
    if not isinstance(entries, list) or len(entries) < 2:
        return []
    items: list[dict] = []
    for entry_number, entry in enumerate(entries, 1):
        source_index = source_index_offset + entry_number
        if not isinstance(entry, dict):
            continue
        download_url = entry.get("webpage_url") or entry.get("original_url")
        if not isinstance(download_url, str):
            # A CDN URL alone cannot guarantee that separate video/audio tracks
            # will be merged, so it is intentionally not advertised as a gallery item.
            continue
        try:
            normalised_download_url, entry_platform = _normalise_and_validate(download_url)
        except Exception:
            continue
        if entry_platform != platform:
            continue

        raw_url = entry.get("url") if isinstance(entry.get("url"), str) else ""
        ext = str(entry.get("ext") or Path(urlparse(raw_url).path).suffix.lstrip(".") or "").lower().lstrip(".")
        audio_exts = {item.lstrip(".") for item in AUDIO_EXTENSIONS}
        video_exts = {item.lstrip(".") for item in DIRECT_VIDEO_EXTENSIONS}
        vcodec, acodec = entry.get("vcodec"), entry.get("acodec")
        audio_only = _is_none_codec(vcodec) and _codec_present(acodec)
        if ext in audio_exts and ext not in video_exts:
            audio_only = True
        media_type = "audio" if audio_only else "video"

        direct = None
        if media_type == "video":
            direct = _preview_url(entry, platform)
            if not direct:
                direct = _safe_preview_url(raw_url) if _is_direct_video_url(raw_url) else None
        else:
            direct = _direct_media_urls(entry, platform).get("audio")
            if not direct and _audio_extension_from_url(raw_url):
                direct = _safe_preview_url(raw_url)
        if not direct:
            continue

        extension = (
            (_video_extension_from_url(direct) or f".{ext or 'mp4'}").lstrip(".")
            if media_type == "video" else
            (_audio_extension_from_url(direct) or f".{ext or 'm4a'}").lstrip(".")
        )
        thumbnail = entry.get("thumbnail")
        if not isinstance(thumbnail, str) or not _safe_preview_url(thumbnail):
            thumbnail = None
        count = sum(1 for item in items if item["type"] == media_type) + 1
        prefix = "video" if media_type == "video" else "audio"
        items.append({
            "id": len(items) + 1, "sourceIndex": source_index,
            "type": media_type, "kind": media_type,
            "url": direct, "directUrl": direct, "downloadUrl": normalised_download_url,
            "downloadMethod": "yt-dlp", "thumbnail": thumbnail,
            "extension": extension, "filename": f"{prefix}-{count:03d}.{extension}",
            "label": f"{prefix.title()} {count}", "duration": entry.get("duration"),
        })
    return items


def _ytdlp_gallery_video_items(info: dict | None, source_index_offset: int = 0, platform: str = "youtube") -> list[dict]:
    """Backward-compatible alias for playlist video entries."""
    return [item for item in _ytdlp_gallery_media_items(info, platform, source_index_offset) if item.get("type") == "video"]


def _download_pinterest_media_items(url: str, items: list[dict], indices: list[int]) -> tuple[Path, list[Path], list[dict]]:
    """Download Pinterest Pin photos from pinimg CDN and videos via yt-dlp page extraction."""
    if not indices or len(indices) > MAX_GALLERY_ITEMS:
        raise ValueError(f"Pilih 1 sampai {MAX_GALLERY_ITEMS} media.")
    chosen = [item for item in items if int(item.get("id") or 0) in set(indices)]
    if len(chosen) != len(indices):
        raise RuntimeError("Media Pinterest tidak cocok dengan hasil pemeriksaan. Ambil ulang tautannya.")
    job_dir = Path(tempfile.mkdtemp(prefix="pinterest-media-", dir=TEMP_ROOT))
    downloaded: list[Path] = []
    failures: list[dict] = []
    total_bytes = 0
    try:
        with httpx.Client(timeout=httpx.Timeout(45.0, connect=12.0), follow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1",
                                   "Referer": "https://www.pinterest.com/", "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}) as client:
            for position, item in enumerate(chosen, 1):
                media_type = item.get("type") or "photo"
                source: Path | None = None
                try:
                    if media_type == "video":
                        page = item.get("downloadUrl") or url
                        page, page_platform = _normalise_and_validate(str(page))
                        if page_platform != "pinterest":
                            raise RuntimeError("URL halaman Pin tidak valid.")
                        source, filename, _ = _download_media(page, "video", "max", output_format="original")
                        suffix = Path(filename or source.name).suffix.lower() or ".mp4"
                        target = job_dir / f"video-{position:03d}{suffix}"
                        size = source.stat().st_size
                        if size <= 0 or size > MAX_GALLERY_VIDEO_BYTES or total_bytes + size > MAX_GALLERY_TOTAL_BYTES:
                            raise RuntimeError("Ukuran video Pinterest berada di luar batas Petik.")
                        shutil.copy2(source, target)
                        downloaded.append(target)
                        total_bytes += size
                        source.unlink(missing_ok=True)
                        if source.parent != job_dir:
                            shutil.rmtree(source.parent, ignore_errors=True)
                        continue
                    if media_type != "photo":
                        raise RuntimeError("Jenis media Pin tidak didukung.")
                    media_url = str(item.get("url") or "")
                    if not _safe_pinterest_media_url(media_url):
                        raise RuntimeError("URL gambar Pinterest bukan CDN publik yang diizinkan.")
                    suffix = "." + str(item.get("extension") or _image_extension_from_url(media_url) or ".jpg").lstrip(".")
                    target = job_dir / f"foto-{position:03d}{suffix}"
                    first = bytearray()
                    written = 0
                    with _safe_hosted_media_stream(client, media_url, _safe_pinterest_media_url) as response:
                        if not response.is_success:
                            raise RuntimeError(f"CDN gambar Pinterest gagal (HTTP {response.status_code}).")
                        content_type = (response.headers.get("content-type") or "").split(";", 1)[0].lower()
                        with target.open("wb") as out:
                            for chunk in response.iter_bytes():
                                written += len(chunk)
                                if written > MAX_GALLERY_FILE_BYTES or total_bytes + written > MAX_GALLERY_TOTAL_BYTES:
                                    raise RuntimeError("Ukuran foto Pinterest melebihi batas Petik.")
                                if len(first) < 32:
                                    first.extend(chunk[:32-len(first)])
                                out.write(chunk)
                    if not content_type.startswith("image/") or not _looks_like_image(bytes(first), content_type):
                        raise RuntimeError("URL Pin tidak mengembalikan berkas gambar yang valid.")
                    if not written:
                        raise RuntimeError("CDN Pinterest mengirim foto kosong.")
                    ext = _extension_from_mime(content_type) or suffix.lstrip(".")
                    if target.suffix.lower() != f".{ext}":
                        corrected = target.with_suffix(f".{ext}")
                        target.replace(corrected)
                        target = corrected
                    total_bytes += written
                    downloaded.append(target)
                except Exception as exc:
                    if source is not None:
                        source.unlink(missing_ok=True)
                        if source.parent != job_dir:
                            shutil.rmtree(source.parent, ignore_errors=True)
                    failures.append({"id": item.get("id"), "type": media_type, "message": str(exc)[:180]})
        if not downloaded:
            detail = failures[0]["message"] if failures else "Tidak ada media Pinterest yang berhasil diunduh."
            raise RuntimeError(detail)
        return job_dir, downloaded, failures
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise


def _download_ytdlp_gallery_items(url: str, platform: str, items: list[dict], indices: list[int], payload: dict | None = None) -> tuple[Path, list[Path], list[dict]]:
    """Download each selected playlist item through yt-dlp (video + audio merge)."""
    if not indices or len(indices) > MAX_GALLERY_ITEMS:
        raise ValueError(f"Pilih 1 sampai {MAX_GALLERY_ITEMS} media.")
    by_id = {int(item.get("id")): item for item in items if isinstance(item, dict) and item.get("id") is not None}
    if any(item_id not in by_id for item_id in indices):
        raise RuntimeError("Pilihan media tidak cocok dengan daftar sumber. Ambil ulang tautannya.")
    job_dir = Path(tempfile.mkdtemp(prefix=f"{platform}-ytdlp-gallery-", dir=TEMP_ROOT))
    downloaded: list[Path] = []
    failures: list[dict] = []
    total_bytes = 0
    for position, media_id in enumerate(indices, 1):
        item = by_id[media_id]
        media_type = item.get("type") or "video"
        download_url = item.get("downloadUrl")
        source: Path | None = None
        try:
            if not isinstance(download_url, str):
                raise RuntimeError("Alamat sumber item tidak tersedia.")
            normalised_download_url, item_platform = _normalise_and_validate(download_url)
            if item_platform != platform:
                raise RuntimeError("Item playlist tidak cocok dengan platform asal.")
            if media_type == "audio":
                source, filename, _ = _download_media(
                    normalised_download_url, "audio", "best", output_format="original", audio_quality="best",
                )
            elif media_type == "video":
                source, filename, _ = _download_media(
                    normalised_download_url, "video", "max", output_format="original", audio_quality="best",
                )
            else:
                raise RuntimeError("Jenis media playlist tidak didukung.")
            suffix = Path(filename or source.name).suffix.lower() or (".mp4" if media_type == "video" else ".m4a")
            limit = MAX_GALLERY_VIDEO_BYTES if media_type == "video" else MAX_GALLERY_FILE_BYTES
            size = source.stat().st_size
            if size <= 0 or size > limit:
                raise RuntimeError("Ukuran media berada di luar batas unduhan Petik.")
            if total_bytes + size > MAX_GALLERY_TOTAL_BYTES:
                raise RuntimeError("Total media melebihi batas ukuran unduhan galeri.")
            target = job_dir / f"{'video' if media_type == 'video' else 'audio'}-{position:03d}{suffix}"
            shutil.copy2(source, target)
            downloaded.append(target)
            total_bytes += size
            # _download_media owns a per-item temporary directory.
            source.unlink(missing_ok=True)
            if source.parent != job_dir:
                shutil.rmtree(source.parent, ignore_errors=True)
        except Exception as exc:
            if source is not None:
                source.unlink(missing_ok=True)
                if source.parent != job_dir:
                    shutil.rmtree(source.parent, ignore_errors=True)
            failures.append({"id": media_id, "type": media_type, "message": str(exc)[:180] or "Media gagal diunduh."})
    if not downloaded:
        shutil.rmtree(job_dir, ignore_errors=True)
        detail = failures[0].get("message") if failures else "Tidak ada media yang berhasil diunduh."
        raise RuntimeError(f"Tidak ada media playlist yang berhasil diunduh. {detail}")
    return job_dir, downloaded, failures


def _ytdlp_primary_video_item(info: dict | None, source_index: int = 999, platform: str = "instagram", page_url: str | None = None) -> dict | None:
    """Return one video attachment beside photos, preferring page re-extraction for audio muxing."""
    if not isinstance(info, dict):
        return None
    direct = _direct_media_urls(info, str(info.get("extractor_key") or platform).lower()).get("video")
    if not direct:
        direct = _preview_url(info, str(info.get("extractor_key") or platform).lower())
    if not isinstance(direct, str) or urlparse(direct).scheme != "https":
        return None
    download_page = page_url or info.get("webpage_url") or info.get("original_url")
    normalised_page = None
    try:
        normalised_page, page_platform = _normalise_and_validate(str(download_page or ""))
        if page_platform != platform:
            normalised_page = None
    except Exception:
        normalised_page = None
    ext = _video_extension_from_url(direct) or ".mp4"
    thumbnail = info.get("thumbnail")
    if not isinstance(thumbnail, str) or urlparse(thumbnail).scheme != "https":
        thumbnail = None
    item = {
        "id": 1, "sourceIndex": source_index, "type": "video", "kind": "video",
        "url": direct, "directUrl": direct, "thumbnail": thumbnail,
        "extension": ext.lstrip("."), "filename": f"video-001{ext}", "label": "Video 1",
        "duration": info.get("duration"),
    }
    if normalised_page:
        item.update({"downloadUrl": normalised_page, "downloadMethod": "yt-dlp"})
    return item


def _safe_pinterest_page_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        return bool(
            parsed.scheme == "https" and host
            and (host == "pin.it" or host == "pinterest.com" or host.endswith(".pinterest.com"))
            and not parsed.username and not parsed.password
            and (parsed.port is None or parsed.port == 443)
        )
    except Exception:
        return False


def _pinterest_public_pin_metadata(url: str) -> tuple[str, dict | None, str]:
    """Resolve a public Pin with PinResource, then its embedded page state.

    No user cookies or credentials are used. For canonical Pin URLs, try the
    public resource endpoint first to avoid an unnecessary page round-trip.
    """
    if not _safe_pinterest_page_url(url):
        return url, None, "invalid_url"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Pinterest-PWS-Handler": "www/[username].js",
    }
    session = None
    client = None
    try:
        if HAS_CURL_CFFI and curl_requests is not None:
            session = curl_requests.Session(impersonate="chrome")
            request = lambda target, params=None, referer=None: _capped_curl_get(
                session, target, params=params, headers={**headers, **({"Referer": referer} if referer else {})},
                timeout=12, max_bytes=MAX_PUBLIC_HTML_BYTES,
            )
        else:
            client = httpx.Client(timeout=httpx.Timeout(12.0, connect=7.0), follow_redirects=False, headers=headers)
            request = lambda target, params=None, referer=None: _capped_httpx_get(
                client, target, params=params, headers=({"Referer": referer} if referer else None),
                max_bytes=MAX_PUBLIC_HTML_BYTES,
            )

        current = url
        pin_match = re.search(r"/pin/(?:[^/?#]+--)?(\d+)", urlparse(current).path, re.I)
        pin_id = pin_match.group(1) if pin_match else None

        def fetch_pin_resource(candidate_id: str, referer: str):
            api_url = "https://www.pinterest.com/resource/PinResource/get/"
            params = {"data": json.dumps({"options": {"field_set_key": "unauth_react_main_pin", "id": candidate_id}}, separators=(",", ":"))}
            response = request(api_url, params=params, referer=referer)
            if int(response.status_code) != 200:
                return None
            payload = response.json()
            resource = payload.get("resource_response") if isinstance(payload, dict) else None
            data = resource.get("data") if isinstance(resource, dict) else None
            if isinstance(data, dict) and str(data.get("id") or candidate_id) == candidate_id:
                return data
            return None

        if pin_id:
            try:
                data = fetch_pin_resource(pin_id, current)
                if data:
                    return current, data, "pin_resource"
            except Exception:
                pass

        # Resolve pin.it and fetch embedded page state only when the resource
        # endpoint did not already provide the Pin object.
        page_html = ""
        for _ in range(6):
            if not _safe_pinterest_page_url(current):
                return url, None, "redirect_rejected"
            response = request(current)
            status = int(response.status_code)
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    break
                current = urljoin(current, location)
                continue
            if status == 200:
                page_html = str(response.text or "")[:3 * 1024 * 1024]
            break

        pin_match = re.search(r"/pin/(?:[^/?#]+--)?(\d+)", urlparse(current).path, re.I)
        resolved_pin_id = pin_match.group(1) if pin_match else None
        if resolved_pin_id and resolved_pin_id != pin_id:
            try:
                data = fetch_pin_resource(resolved_pin_id, current)
                if data:
                    return current, data, "pin_resource"
            except Exception:
                pass

        if page_html and resolved_pin_id:
            for match in re.finditer(
                r'<script\b[^>]*\bid=["\']__PWS_INITIAL_PROPS__["\'][^>]*>(.*?)</script\s*>',
                page_html, re.I | re.S,
            ):
                raw = html_lib.unescape(match.group(1)).strip()
                try:
                    state = json.loads(raw)
                except Exception:
                    continue
                redux = state.get("initialReduxState") if isinstance(state, dict) else None
                pins = redux.get("pins") if isinstance(redux, dict) else None
                candidate = pins.get(resolved_pin_id) if isinstance(pins, dict) else None
                if isinstance(candidate, dict) and str(candidate.get("id") or resolved_pin_id) == resolved_pin_id:
                    return current, candidate, "embedded_pin_state"
                found = _pinterest_find_pin_record(state, resolved_pin_id)
                if found:
                    return current, found, "embedded_resource_state"
        return current, None, "metadata_unavailable"
    except Exception:
        return url, None, "request_failed"
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass
        try:
            if client is not None:
                client.close()
        except Exception:
            pass

def _pinterest_find_pin_record(value, pin_id: str, depth: int = 0, seen: list | None = None) -> dict | None:
    """Bounded recursive search for a PinResource record in embedded page JSON."""
    if depth > 24:
        return None
    if seen is None:
        seen = [0]
    seen[0] += 1
    if seen[0] > 50000:
        return None
    if isinstance(value, dict):
        if str(value.get("id") or "") == pin_id and isinstance(value.get("images"), dict):
            return value
        for child in value.values():
            found = _pinterest_find_pin_record(child, pin_id, depth + 1, seen)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _pinterest_find_pin_record(child, pin_id, depth + 1, seen)
            if found:
                return found
    return None


def _pinterest_pin_data_items(data: dict, page_url: str) -> list[dict]:
    """Convert Pinterest PinResource image/video renditions to typed media items."""
    video_candidates: list[tuple[int, str, dict]] = []
    def walk_video_lists(value, depth=0):
        if depth > 20:
            return
        if isinstance(value, dict):
            video_list = value.get("video_list")
            if isinstance(video_list, dict):
                for key, item in video_list.items():
                    if isinstance(item, dict) and isinstance(item.get("url"), str):
                        candidate = item["url"].replace("\\u0026", "&")
                        if _safe_pinterest_media_url(candidate) and (_video_extension_from_url(candidate) or ".m3u8" in candidate.lower()):
                            video_candidates.append((int(item.get("height") or 0), str(key), item))
            for child in value.values():
                walk_video_lists(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                walk_video_lists(child, depth + 1)
    walk_video_lists(data)
    if video_candidates:
        video_candidates.sort(key=lambda item: (item[0], "mp4" in str(item[2].get("url") or "").lower()), reverse=True)
        best = video_candidates[0][2]
        direct = str(best.get("url") or "")
        ext = _video_extension_from_url(direct) or ".mp4"
        return [{
            "id": 1, "sourceIndex": 1, "type": "video", "kind": "video",
            "url": direct, "directUrl": direct, "downloadUrl": page_url,
            "downloadMethod": "yt-dlp", "thumbnail": None,
            "extension": ext.lstrip("."), "filename": f"video-001{ext}",
            "label": "Video 1", "duration": best.get("duration"),
        }]

    images = data.get("images") if isinstance(data.get("images"), dict) else {}
    candidates = []
    for key, rendition in images.items():
        if not isinstance(rendition, dict) or not isinstance(rendition.get("url"), str):
            continue
        candidate = rendition["url"].replace("\\u0026", "&")
        ext = _image_extension_from_url(candidate)
        if not ext or not _safe_pinterest_media_url(candidate):
            continue
        width = int(rendition.get("width") or 0)
        height = int(rendition.get("height") or 0)
        area = width * height
        candidates.append((area, 1 if str(key).lower() == "orig" else 0, candidate, ext))
    if not candidates:
        return []
    _area, _orig, image_url, ext = max(candidates, key=lambda item: (item[0], item[1]))
    return [{
        "id": 1, "sourceIndex": 1, "type": "photo", "kind": "image",
        "url": image_url, "directUrl": image_url, "downloadMethod": "direct",
        "thumbnail": image_url, "extension": ext.lstrip("."),
        "filename": f"foto-001{ext}", "label": "Foto 1",
    }]


def _pinterest_media_items(url: str, info: dict | None) -> list[dict]:
    """Resolve Pinterest Pins with gallery-dl, yt-dlp and a public PinResource fallback."""
    items = _gallery_list_media(url, "pinterest")
    if len(items) > 1:
        page_url = url
        for item in items:
            if item.get("type") == "video":
                item.setdefault("downloadUrl", page_url)
                item.setdefault("downloadMethod", "yt-dlp")
        return _normalise_media_items(items)

    page_url = url
    if isinstance(info, dict):
        candidate_page = info.get("webpage_url") or info.get("original_url") or url
        try:
            candidate_page, page_platform = _normalise_and_validate(str(candidate_page))
            if page_platform == "pinterest":
                page_url = candidate_page
        except Exception:
            pass

    if isinstance(info, dict):
        formats = _media_formats(info)
        has_video_format = any(
            isinstance(fmt, dict) and _codec_present(fmt.get("vcodec"))
            and (_safe_preview_url(fmt.get("url")) or fmt.get("manifest_url"))
            for fmt in formats
        )
        direct_video = _preview_url(info, "pinterest")
        root_url = info.get("url") if isinstance(info.get("url"), str) else ""
        if not direct_video and _is_direct_video_url(root_url):
            direct_video = _safe_preview_url(root_url)
        info_ext = str(info.get("ext") or Path(urlparse(root_url).path).suffix.lstrip(".") or "").lower()
        if has_video_format or direct_video or info_ext in {item.lstrip(".") for item in DIRECT_VIDEO_EXTENSIONS}:
            direct_video = direct_video or next((
                _safe_preview_url(fmt.get("url")) for fmt in formats
                if isinstance(fmt, dict) and _codec_present(fmt.get("vcodec")) and _safe_preview_url(fmt.get("url"))
            ), None)
            if direct_video:
                ext = _video_extension_from_url(direct_video) or ".mp4"
                video = {
                    "id": 1, "sourceIndex": 1, "type": "video", "kind": "video",
                    "url": direct_video, "directUrl": direct_video, "downloadUrl": page_url,
                    "downloadMethod": "yt-dlp", "thumbnail": _safe_preview_url(info.get("thumbnail")),
                    "extension": ext.lstrip("."), "filename": f"video-001{ext}",
                    "label": "Video 1", "duration": info.get("duration"),
                }
                return _normalise_media_items([video])

        # Typed image metadata from yt-dlp remains the fast path when present.
        image_candidates: list[str] = []
        if root_url and (_image_extension_from_url(root_url) or info_ext in {x.lstrip(".") for x in IMAGE_EXTENSIONS}):
            image_candidates.append(root_url)
        thumbnails = info.get("thumbnails") if isinstance(info.get("thumbnails"), list) else []
        thumbnails = sorted(
            (item for item in thumbnails if isinstance(item, dict) and isinstance(item.get("url"), str)),
            key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0), reverse=True,
        )
        image_candidates.extend(item["url"] for item in thumbnails)
        if info.get("thumbnail"):
            image_candidates.append(str(info["thumbnail"]))
        for candidate in image_candidates:
            ext = _image_extension_from_url(candidate)
            if ext and _safe_pinterest_media_url(candidate):
                photo = {
                    "id": 1, "sourceIndex": 1, "type": "photo", "kind": "image",
                    "url": candidate, "directUrl": candidate, "downloadMethod": "direct",
                    "thumbnail": candidate, "extension": ext.lstrip("."),
                    "filename": f"foto-001{ext}", "label": "Foto 1",
                }
                # Use PinResource/embedded state to upgrade thumbnail-only results
                # to the largest source rendition when the public resolver responds.
                canonical, pin_data, _source = _pinterest_public_pin_metadata(page_url)
                resolved = _pinterest_pin_data_items(pin_data, canonical) if isinstance(pin_data, dict) else []
                if resolved:
                    # PinResource can prove that the apparent image is only a
                    # video's poster; trust its typed media classification.
                    return _normalise_media_items(resolved)
                return _normalise_media_items([photo])

    # Important: the resolver also runs when yt-dlp returns no info object, which
    # is the exact path used by image-only Pins on some extractor versions.
    canonical, pin_data, _source = _pinterest_public_pin_metadata(page_url)
    resolved = _pinterest_pin_data_items(pin_data, canonical) if isinstance(pin_data, dict) else []
    if resolved:
        return _normalise_media_items(resolved)

    # Keep gallery-dl as last public fallback; preserve its single typed item.
    return _normalise_media_items(items)

def _reddit_public_page(url: str) -> tuple[str, str]:
    """Fetch a public Reddit page without user login/cookies; report safe diagnostics."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    current = url
    session = None
    client = None
    tried_old_reddit = False
    try:
        if HAS_CURL_CFFI and curl_requests is not None:
            session = curl_requests.Session(impersonate="chrome")
            request = lambda target: _capped_curl_get(session, target, headers=headers, timeout=18, max_bytes=MAX_PUBLIC_HTML_BYTES)
        else:
            client = httpx.Client(timeout=httpx.Timeout(18.0, connect=8.0), follow_redirects=False, headers=headers)
            request = lambda target: _capped_httpx_get(client, target, max_bytes=MAX_PUBLIC_HTML_BYTES)
        for _ in range(6):
            parsed = urlparse(current)
            host = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme != "https" or not (host == "reddit.com" or host.endswith(".reddit.com") or host == "redd.it"):
                _set_reddit_public_diagnostics(lastOutcome="redirect_rejected", lastStage="page_redirect", lastBlockType="unsafe_redirect")
                return current, ""
            response = request(current)
            status = int(response.status_code)
            content_type = response.headers.get("content-type") or ""
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    _set_reddit_public_diagnostics(lastOutcome="redirect_error", lastHttpStatus=status, lastStage="page_redirect", lastContentType=content_type)
                    break
                current = urljoin(current, location)
                continue
            if status != 200:
                # Best-effort first-party HTML fallback only. This does not add
                # credentials or attempt to circumvent Reddit's access controls.
                if not tried_old_reddit and status in (403, 404, 429, 500, 502, 503, 504) and host in {"www.reddit.com", "reddit.com"}:
                    tried_old_reddit = True
                    current = parsed._replace(netloc="old.reddit.com").geturl()
                    continue
                outcome = "rate_limited" if status == 429 else "blocked" if status == 403 else "upstream_error" if status >= 500 else "http_error"
                _set_reddit_public_diagnostics(lastOutcome=outcome, lastHttpStatus=status, lastStage="page_fetch", lastContentType=content_type,
                                               lastBlockType="http_403" if status == 403 else "http_429" if status == 429 else None)
                break
            page_html = str(response.text or "")[:MAX_PUBLIC_HTML_BYTES]
            lowered = page_html[:200000].lower()
            block_type = None
            if "captcha" in lowered or "verify you are human" in lowered:
                block_type = "captcha"
            elif "js_challenge" in lowered or "javascript challenge" in lowered or "challenge-platform" in lowered:
                block_type = "javascript_challenge"
            elif "robot check" in lowered or "blocked by network security" in lowered:
                block_type = "anti_bot_block"
            _set_reddit_public_diagnostics(lastOutcome="page_received", lastHttpStatus=200, lastStage="page_fetch", lastContentType=content_type, lastBlockType=block_type)
            return current, page_html
    except Exception:
        _set_reddit_public_diagnostics(lastOutcome="request_failed", lastStage="page_fetch", lastBlockType="network_error")
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass
        try:
            if client is not None:
                client.close()
        except Exception:
            pass
    return current, ""


def _reddit_json_media_items_from_data(data: dict) -> list[dict]:
    """Extract post-scoped image/video/gallery media from Reddit's public JSON shape."""
    if not isinstance(data, dict):
        return []
    video_urls: list[str] = []
    image_urls: list[str] = []
    for container in (data.get("secure_media"), data.get("media")):
        if isinstance(container, dict):
            reddit_video = container.get("reddit_video")
            if isinstance(reddit_video, dict):
                for key in ("fallback_url", "dash_url", "hls_url"):
                    value = reddit_video.get(key)
                    if isinstance(value, str):
                        video_urls.append(html_lib.unescape(value).replace("&amp;", "&"))
    preview = data.get("preview")
    images = preview.get("images") if isinstance(preview, dict) else None
    # Reddit preview images for a video are thumbnails, not extra photo attachments.
    if not video_urls and isinstance(images, list):
        for image in images:
            if not isinstance(image, dict):
                continue
            for source in [image.get("source"), *(image.get("resolutions") or [])]:
                if isinstance(source, dict) and isinstance(source.get("url"), str):
                    image_urls.append(html_lib.unescape(source["url"]).replace("&amp;", "&"))
    metadata = data.get("media_metadata")
    gallery_data = data.get("gallery_data")
    if isinstance(metadata, dict):
        gallery_items = gallery_data.get("items") if isinstance(gallery_data, dict) else []
        ordered = [str(item.get("media_id")) for item in gallery_items if isinstance(item, dict)] if isinstance(gallery_items, list) else []
        for media_id in ordered + [key for key in metadata if key not in ordered]:
            media = metadata.get(media_id)
            source = media.get("s") if isinstance(media, dict) else None
            if isinstance(source, dict):
                value = source.get("u") or source.get("gif")
                if isinstance(value, str):
                    image_urls.append(html_lib.unescape(value).replace("&amp;", "&"))
    if not video_urls:
        for key in ("url_overridden_by_dest", "url"):
            value = data.get(key)
            if isinstance(value, str):
                ext = _image_extension_from_url(value)
                if ext:
                    image_urls.append(value)
    items: list[dict] = []
    seen: set[str] = set()
    video_urls.sort(key=lambda value: (0 if re.search(r"DASH_\d+\.mp4", value, re.I) or _video_extension_from_url(value) == ".mp4" else 1))
    for value in video_urls:
        if not _safe_reddit_media_url(value) or not (_video_extension_from_url(value) or "DASH_" in value or "HLSPlaylist" in value):
            continue
        key = _media_url_key(value)
        if key in seen:
            continue
        seen.add(key)
        ext = _video_extension_from_url(value) or ".mp4"
        items.append({"id": 1, "sourceIndex": 1, "type": "video", "kind": "video", "url": value,
                      "directUrl": value, "downloadMethod": "direct", "extension": ext.lstrip("."),
                      "filename": f"video-001{ext}", "label": "Video 1"})
        break
    for value in image_urls:
        if not _safe_reddit_media_url(value):
            continue
        ext = _image_extension_from_url(value)
        if not ext:
            continue
        key = _media_url_key(value)
        if key in seen:
            continue
        seen.add(key)
        items.append({"id": len(items) + 1, "sourceIndex": len(items) + 1, "type": "photo", "kind": "image",
                      "url": value, "directUrl": value, "downloadMethod": "direct", "thumbnail": value,
                      "extension": ext.lstrip("."), "filename": f"foto-{len(items)+1:03d}{ext}",
                      "label": f"Foto {len(items)+1}"})
        if len(items) >= MAX_GALLERY_ITEMS:
            break
    return _normalise_media_items(items)


def _reddit_public_media_items_from_html(page_html: str, page_url: str) -> list[dict]:
    """Parse public Reddit OG tags, Shreddit player attributes and embedded JSON."""
    if not page_html:
        return []
    text = html_lib.unescape(page_html).replace(r"\/", "/").replace(r"\u0026", "&").replace(r"\u003d", "=")
    video_urls: list[str] = []
    image_urls: list[str] = []
    for tag in re.findall(r"<meta\b[^>]*>", text, re.I):
        prop = re.search(r"\b(?:property|name)\s*=\s*([\"'])(.*?)\1", tag, re.I)
        content = re.search(r"\bcontent\s*=\s*([\"'])(.*?)\1", tag, re.I)
        if not prop or not content:
            continue
        key = prop.group(2).lower()
        value = html_lib.unescape(content.group(2)).replace("&amp;", "&")
        if key in {"og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"}:
            video_urls.append(value)
        elif key in {"og:image", "og:image:url", "twitter:image"}:
            image_urls.append(value)
    # Shreddit can include signed streams on a custom player element.
    for tag in re.findall(r"<shreddit-player\b[^>]*>", text, re.I):
        for attr, _quote, value in re.findall(r"([\w:-]+)\s*=\s*([\"'])(.*?)\2", tag, re.I):
            attr = attr.lower()
            value = html_lib.unescape(value).replace("&amp;", "&")
            if attr in {"src", "src-hls", "hls-url", "dash-url", "video-url", "playback-url", "playback-hls-url"}:
                video_urls.append(value)
            elif attr in {"poster", "thumbnail", "preview"}:
                image_urls.append(value)
    for raw in re.findall(r'"(?:fallback_url|dash_url|hls_url|scrubber_media_url|playbackHlsUrl|playbackDashUrl)"\s*:\s*"((?:\\.|[^"\\])*)"', text):
        try:
            value = json.loads('"' + raw + '"')
        except Exception:
            value = raw.replace(r"\/", "/").replace(r"\u0026", "&")
        if value:
            video_urls.append(value)
    for raw in re.findall(r'https?[^\s"<>\\]+', text):
        value = raw.replace(r"\/", "/").replace(r"\u0026", "&").replace("&amp;", "&")
        host = (urlparse(value).hostname or "").lower()
        if host == "v.redd.it" and (_video_extension_from_url(value) or "DASH_" in value or "HLSPlaylist" in value):
            video_urls.append(value)
        elif host in {"i.redd.it", "preview.redd.it", "external-preview.redd.it"} and _image_extension_from_url(value):
            image_urls.append(value)
    # Search known application/json payloads for the same post-scoped objects.
    for match in re.finditer(r"<script\b[^>]*type=[\"']application/(?:ld\+)?json[\"'][^>]*>(.*?)</script\s*>", text, re.I | re.S):
        raw = match.group(1).strip()
        if not raw or len(raw) > 3 * 1024 * 1024:
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        stack = [payload]
        visited = 0
        while stack and visited < 30000:
            node = stack.pop()
            visited += 1
            if isinstance(node, dict):
                media = _reddit_json_media_items_from_data(node)
                if media:
                    return media
                stack.extend(value for value in node.values() if isinstance(value, (dict, list)))
            elif isinstance(node, list):
                stack.extend(value for value in node if isinstance(value, (dict, list)))
    items: list[dict] = []
    seen: set[str] = set()
    video_urls.sort(key=lambda value: (0 if re.search(r"DASH_\d+\.mp4", value, re.I) or _video_extension_from_url(value) == ".mp4" else 1))
    for value in video_urls:
        value = value.replace(r"\u0026", "&").replace("&amp;", "&")
        if not _safe_reddit_media_url(value) or not (_video_extension_from_url(value) or "DASH_" in value or "HLSPlaylist" in value):
            continue
        key = _media_url_key(value)
        if key in seen:
            continue
        seen.add(key)
        ext = _video_extension_from_url(value) or ".mp4"
        items.append({"id": 1, "sourceIndex": 1, "type": "video", "kind": "video", "url": value,
                      "directUrl": value, "downloadMethod": "direct", "extension": ext.lstrip("."),
                      "filename": f"video-001{ext}", "label": "Video 1"})
        break
    if not items:
        for value in image_urls:
            if not _safe_reddit_media_url(value):
                continue
            ext = _image_extension_from_url(value)
            if not ext:
                continue
            key = _media_url_key(value)
            if key in seen:
                continue
            seen.add(key)
            items.append({"id": len(items) + 1, "sourceIndex": len(items) + 1, "type": "photo", "kind": "image",
                          "url": value, "directUrl": value, "downloadMethod": "direct", "thumbnail": value,
                          "extension": ext.lstrip("."), "filename": f"foto-{len(items)+1:03d}{ext}",
                          "label": f"Foto {len(items)+1}"})
            if len(items) >= MAX_GALLERY_ITEMS:
                break
    return _normalise_media_items(items)


def _reddit_public_json_fallback(url: str) -> list[dict]:
    """Try Reddit's post JSON endpoint separately after the public HTML attempt."""
    try:
        final_url = url
        parsed = urlparse(final_url)
        # The HTML fetch already followed shortlinks. If it could not resolve
        # a /s/ route, the JSON endpoint has no canonical post ID to query.
        if parsed.hostname == "redd.it" or re.search(r"/s/[^/]+/?$", parsed.path):
            return []
        if parsed.scheme != "https" or not (parsed.hostname == "reddit.com" or (parsed.hostname or "").endswith(".reddit.com")):
            return []
        path = parsed.path.rstrip("/")
        if not path or path.endswith("/s"):
            return []
        json_url = f"https://www.reddit.com{path}/.json?raw_json=1"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                   "Accept": "application/json,text/plain,*/*", "Referer": final_url}
        if HAS_CURL_CFFI and curl_requests is not None:
            with curl_requests.Session(impersonate="chrome") as session:
                response = _capped_curl_get(session, json_url, headers=headers, timeout=12, max_bytes=MAX_PUBLIC_HTML_BYTES)
                status = int(response.status_code)
                content_type = response.headers.get("content-type") or ""
                if status != 200:
                    _set_reddit_public_diagnostics(lastOutcome="rate_limited" if status == 429 else "blocked" if status == 403 else "json_http_error",
                                                   lastHttpStatus=status, lastStage="json_fetch", lastContentType=content_type,
                                                   lastBlockType="http_403" if status == 403 else "http_429" if status == 429 else None)
                    return []
                payload = response.json()
        else:
            with httpx.Client(timeout=httpx.Timeout(12.0, connect=8.0), headers=headers, follow_redirects=False) as client:
                response = _capped_httpx_get(client, json_url, max_bytes=MAX_PUBLIC_HTML_BYTES)
                status = int(response.status_code)
                content_type = response.headers.get("content-type") or ""
                if status != 200:
                    _set_reddit_public_diagnostics(lastOutcome="rate_limited" if status == 429 else "blocked" if status == 403 else "json_http_error",
                                                   lastHttpStatus=status, lastStage="json_fetch", lastContentType=content_type,
                                                   lastBlockType="http_403" if status == 403 else "http_429" if status == 429 else None)
                    return []
                payload = response.json()
        # Reddit's classic endpoint returns a listing array; crossposts are
        # inspected in their displayed order, then the primary post.
        posts = []
        if isinstance(payload, list):
            for listing in payload:
                children = ((listing or {}).get("data") or {}).get("children") or [] if isinstance(listing, dict) else []
                posts.extend(child.get("data") for child in children if isinstance(child, dict) and isinstance(child.get("data"), dict))
        elif isinstance(payload, dict):
            posts = [payload]
        for post in posts:
            if not isinstance(post, dict):
                continue
            result = _reddit_json_media_items_from_data(post)
            if result:
                _set_reddit_public_diagnostics(lastOutcome="json_media_found", lastHttpStatus=200, lastStage="json_parse", lastContentType="application/json", lastBlockType=None)
                return result
            crossposts = post.get("crosspost_parent_list")
            if isinstance(crossposts, list):
                for parent in crossposts:
                    result = _reddit_json_media_items_from_data(parent)
                    if result:
                        return result
        _set_reddit_public_diagnostics(lastOutcome="no_media", lastHttpStatus=200, lastStage="json_parse", lastContentType="application/json")
    except Exception:
        _set_reddit_public_diagnostics(lastOutcome="request_failed", lastStage="json_fetch", lastBlockType="json_error")
    return []


def _reddit_public_media_items(url: str) -> list[dict]:
    _reset_reddit_request_diagnostics()
    _set_reddit_public_diagnostics(lastOutcome="running", lastHttpStatus=None, lastStage="start", lastContentType=None, lastBlockType=None)
    try:
        final_url, page_html = _reddit_public_page(url)
        items = _reddit_public_media_items_from_html(page_html, final_url)
        if items:
            _set_reddit_public_diagnostics(lastOutcome="html_media_found", lastStage="html_parse", lastBlockType=None)
            return items
        items = _reddit_public_json_fallback(final_url or url)
        if items:
            return items
        if _get_reddit_request_diagnostics().get("lastOutcome") in {"page_received", "no_media"}:
            _set_reddit_public_diagnostics(lastOutcome="no_media", lastStage="html_parse")
        return []
    except Exception:
        _set_reddit_public_diagnostics(lastOutcome="request_failed", lastStage="public_fallback", lastBlockType="parser_error")
        return []

def _gallery_media_for_post(url: str, platform: str, info: dict | None) -> list[dict]:
    """Collect mixed media from platform-specific public resolvers and gallery-dl."""
    items: list[dict] = []
    if platform == "threads":
        items.extend(_threads_list_media(url))
    elif platform == "instagram":
        items.extend(_instagram_public_media(url))
        if not items:
            items.extend(_gallery_list_media(url, platform))
    elif platform == "facebook":
        # Prefer gallery-dl's single ordered post manifest when available. If it
        # cannot enumerate the post, use the stricter ID-scoped Meta photo parser.
        items.extend(_gallery_list_media(url, platform))
        if not items:
            for item in _facebook_public_gallery(url):
                item = dict(item)
                item.setdefault("type", "photo")
                item.setdefault("sourceIndex", item.get("id"))
                items.append(item)
    elif platform == "pinterest":
        items.extend(_pinterest_media_items(url, info))
    elif platform == "reddit":
        items.extend(_gallery_list_media(url, platform))
        if not items:
            items.extend(_reddit_public_media_items(url))
    # Add playlist items only when the platform extractor returned a validated
    # page URL for each entry. yt-dlp then merges separate audio/video streams.
    if platform not in GALLERY_PLATFORMS and not any(item.get("type") in {"video", "audio"} for item in items):
        source_offset = max((int(item.get("sourceIndex") or item.get("id") or 0) for item in items), default=0)
        items.extend(_ytdlp_gallery_media_items(info, platform, source_offset))
    elif platform in {"instagram", "facebook"} and any(item.get("type") == "photo" for item in items) and not any(item.get("type") == "video" for item in items):
        source_offset = max((int(item.get("sourceIndex") or item.get("id") or 0) for item in items), default=0)
        items.extend(_ytdlp_gallery_media_items(info, platform, source_offset))
        if not any(item.get("type") == "video" for item in items):
            primary_video = _ytdlp_primary_video_item(info, source_offset + 1, platform, url)
            if primary_video:
                items.append(primary_video)
    return _normalise_media_items(items)


MUSIC_LINK_PLATFORMS = {"spotify", "applemusic"}
SPOTIFY_LINK_HOSTS = {"spotify.com", "open.spotify.com", "spotify.link"}
APPLE_MUSIC_LINK_HOSTS = {"music.apple.com", "itunes.apple.com", "apple.co"}


def _host_matches(host: str, allowed: set[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == item or host.endswith("." + item) for item in allowed)


def _music_page_metadata(html_text: str) -> dict:
    """Read only public Open Graph metadata; do not inspect authenticated app state."""
    result: dict[str, str] = {}
    for tag in re.findall(r"<meta\b[^>]*>", html_text or "", re.I):
        attrs = {}
        for key, _quote, value in re.findall(r"([\w:-]+)\s*=\s*([\"'])(.*?)\2", tag, re.I):
            attrs[key.lower()] = html_lib.unescape(value).replace("&amp;", "&")
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        value = attrs.get("content")
        if key and value:
            result[key] = value
    title = result.get("og:title") or result.get("twitter:title")
    if not title:
        match = re.search(r"<title[^>]*>(.*?)</title>", html_text or "", re.I | re.S)
        if match:
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
    return {
        "title": title or "",
        "author": result.get("music:musician") or result.get("og:site_name") or "",
        "thumbnail": result.get("og:image") or result.get("twitter:image") or "",
        "description": result.get("og:description") or result.get("description") or "",
    }


def _fetch_apple_music_page(url: str) -> tuple[str, str]:
    """Follow only first-party Apple Music short links, validating every redirect."""
    current = url
    headers = {"User-Agent": "Mozilla/5.0 (compatible; Petik/1.27; +https://taupik15.github.io/petik/)",
               "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"}
    with httpx.Client(timeout=httpx.Timeout(12.0, connect=6.0), follow_redirects=False, headers=headers) as client:
        for _ in range(6):
            parsed = urlparse(current)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not _host_matches(host, APPLE_MUSIC_LINK_HOSTS):
                raise RuntimeError("Tautan Apple Music mengarah ke alamat yang tidak diizinkan.")
            response = client.get(current)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    break
                current = urljoin(current, location)
                continue
            response.raise_for_status()
            if "html" not in (response.headers.get("content-type") or "").lower():
                raise RuntimeError("Halaman Apple Music tidak mengembalikan metadata HTML.")
            return current, str(response.text or "")[:3 * 1024 * 1024]
    raise RuntimeError("Tautan Apple Music tidak dapat diarahkan ke halaman katalog publik.")


def _apple_music_lookup(url: str) -> dict | None:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    track_ids = query.get("i") or []
    if not track_ids and re.search(r"/song/", parsed.path, re.I):
        match = re.search(r"/(\d+)(?:/)?$", parsed.path)
        if match:
            track_ids = [match.group(1)]
    if not track_ids or not str(track_ids[0]).isdigit():
        return None
    response = httpx.get("https://itunes.apple.com/lookup", params={"id": str(track_ids[0]), "country": (parsed.path.split("/")[1] if len(parsed.path.split("/")) > 1 and len(parsed.path.split("/")[1]) == 2 else "us")}, timeout=httpx.Timeout(10.0, connect=5.0), headers={"User-Agent": "Petik/1.27"})
    response.raise_for_status()
    payload = response.json()
    results = payload.get("results") if isinstance(payload, dict) else None
    return next((item for item in results or [] if isinstance(item, dict) and item.get("kind") == "song"), None)


def _resolve_spotify_url(url: str) -> str:
    """Resolve Spotify short/share links only through Spotify-owned HTTPS hosts."""
    current = url
    parsed = urlparse(current)
    host = (parsed.hostname or "").lower()
    if host == "open.spotify.com":
        return current
    if not _host_matches(host, SPOTIFY_LINK_HOSTS):
        raise RuntimeError("Tautan Spotify tidak valid.")
    with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), follow_redirects=False,
                      headers={"User-Agent": "Petik/1.27", "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"}) as client:
        for _ in range(6):
            parsed = urlparse(current)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not _host_matches(host, SPOTIFY_LINK_HOSTS):
                raise RuntimeError("Tautan Spotify mengarah ke alamat yang tidak diizinkan.")
            response = client.get(current)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    break
                current = urljoin(current, location)
                continue
            response.raise_for_status()
            if host == "open.spotify.com":
                return current
            canonical = re.search(r"<link\b[^>]*rel=[\"']canonical[\"'][^>]*href=[\"'](https://open\.spotify\.com/[^\"']+)", str(response.text or ""), re.I)
            candidate = html_lib.unescape(canonical.group(1)) if canonical else ""
            candidate_host = (urlparse(candidate).hostname or "").lower()
            if candidate and candidate_host == "open.spotify.com":
                return candidate
            raise RuntimeError("Tautan singkat Spotify tidak mengarah ke halaman lagu yang didukung.")
    raise RuntimeError("Tautan Spotify tidak dapat diarahkan ke halaman katalog.")


def _inspect_music_link(url: str, platform: str) -> dict:
    """Resolve safe catalog metadata. Music-service catalog streams are never exposed as download files."""
    if platform == "spotify":
        canonical_url = _resolve_spotify_url(url)
        response = httpx.get("https://open.spotify.com/oembed", params={"url": canonical_url}, timeout=httpx.Timeout(10.0, connect=5.0), headers={"Accept": "application/json", "User-Agent": "Petik/1.27"})
        response.raise_for_status()
        payload = response.json()
        embed_url = ""
        iframe_src = re.search(r"<iframe\b[^>]*\bsrc=[\"']([^\"']+)", str(payload.get("html") or ""), re.I)
        if iframe_src:
            candidate = html_lib.unescape(iframe_src.group(1))
            parsed_embed = urlparse(candidate)
            if parsed_embed.scheme == "https" and parsed_embed.hostname == "open.spotify.com" and parsed_embed.path.startswith("/embed/"):
                embed_url = candidate
        title = str(payload.get("title") or "Spotify")[:300]
        author = str(payload.get("author_name") or "")[:180]
        thumbnail = str(payload.get("thumbnail_url") or "")
        description = "Metadata katalog dari Spotify oEmbed. Pemutaran tersedia melalui pemutar resmi Spotify bila disediakan."
        preview_url = None
    else:
        final_url, page = _fetch_apple_music_page(url)
        meta = _music_page_metadata(page)
        try:
            item = _apple_music_lookup(final_url)
        except Exception:
            item = None
        title = str((item or {}).get("trackName") or meta.get("title") or "Apple Music")[:300]
        author = str((item or {}).get("artistName") or meta.get("author") or "")[:180]
        thumbnail = str((item or {}).get("artworkUrl600") or (item or {}).get("artworkUrl100") or meta.get("thumbnail") or "")
        preview_url = str((item or {}).get("previewUrl") or "")
        if preview_url and (urlparse(preview_url).scheme != "https" or not _host_matches(urlparse(preview_url).hostname or "", {"itunes.apple.com"})):
            preview_url = ""
        description = "Metadata katalog Apple Music. Pratinjau resmi ditampilkan bila Apple menyediakannya; file lagu penuh tidak diambil dari katalog."
    return {
        "success": True, "status": "ready", "service": platform,
        "title": title, "author": author or None, "thumbnail": thumbnail or None,
        "duration": None, "previewUrl": None,
        "directUrls": {"audio": preview_url or None},
        "videoOptions": [], "audioOptions": [], "mediaItems": [], "photoItems": [],
        "mediaCounts": {"total": 0, "photos": 0, "videos": 0, "audios": 0},
        "galleryAvailable": False, "downloadAvailable": False,
        "downloadUnavailable": True, "previewOnly": bool(preview_url),
        "sourceUrl": url, "description": description,
        "embedUrl": embed_url if platform == "spotify" else None,
    }


def _inspect_payload(url: str, platform: str) -> dict:
    if platform in MUSIC_LINK_PLATFORMS:
        return _inspect_music_link(url, platform)
    info: dict | None = None
    extraction_error: Exception | None = None
    try:
        info = _extract_info(url)
    except Exception as exc:
        extraction_error = exc

    media_items = _gallery_media_for_post(url, platform, info)
    photo_items = _media_photo_alias(media_items)
    if info is None and not media_items:
        if extraction_error:
            raise extraction_error
        raise RuntimeError("Tidak ada media yang bisa diambil dari tautan ini.")

    videos, audios = _available_options(info, platform) if info else ([], [])
    video_count = sum(1 for item in media_items if item.get("type") == "video")
    photo_count = sum(1 for item in media_items if item.get("type") == "photo")
    audio_count = sum(1 for item in media_items if item.get("type") == "audio")
    # A post is either one standalone media item, or one multi-item carousel.
    # Embedded audio belongs to its video and is never exposed as a second Save Audio action.
    if len(media_items) > 1:
        videos, audios = [], []
        # Audio mode is a download action, not a separately attached post item.
        if video_count or audio_count:
            audios = [{"id": "extract" if video_count else "original", "label": "Ekstrak audio dari video" if video_count else "Audio asli"}]
    elif len(media_items) == 1:
        item_type = media_items[0].get("type")
        if item_type == "photo":
            videos, audios = [], []
        elif item_type == "video":
            # Keep the video as one post item while exposing an audio-extraction action.
            audios = [{"id": "extract", "label": "Ekstrak audio dari video"}]
        elif item_type == "audio":
            videos = []
            if not audios:
                audios = [{"id": "original", "label": "Audio asli"}]
    elif info:
        # A single video commonly exposes a separate audio-only format internally.
        # That format is the video's sound track, not a separate post attachment.
        direct_audio = _direct_media_urls(info, platform).get("audio")
        if videos or _preview_url(info, platform):
            # The audio-only stream is an extraction option for this same video.
            audios = [{"id": "extract", "label": "Ekstrak audio dari video"}]
        elif audios and direct_audio:
            videos = []
    title = str((info or {}).get("title") or (f"Media · {platform.title()}" if media_items else "Media"))[:300]
    return {
        "success": True,
        "status": "ready",
        "service": platform,
        "title": title,
        "author": str((info or {}).get("uploader") or (info or {}).get("channel") or (info or {}).get("artist") or "")[:180] or None,
        "duration": (info or {}).get("duration"),
        "thumbnail": _safe_thumbnail(info or {}) or next((item.get("thumbnail") for item in media_items if item.get("thumbnail")), None),
        "previewUrl": _preview_url(info, platform) if info else None,
        "previewDirectUrl": _preview_direct_url(info, platform) if info else None,
        "previewHlsUrl": _preview_hls_url(info, platform) if info else None,
        "directUrls": _direct_media_urls(info, platform),
        "videoOptions": videos,
        "audioOptions": audios,
        "mediaItems": media_items,
        "photoItems": photo_items,
        "mediaCounts": {"total": len(media_items), "photos": photo_count, "videos": video_count, "audios": audio_count},
        "galleryAvailable": bool(media_items),
        "galleryLimit": MAX_GALLERY_ITEMS,
        "mediaLimit": MAX_GALLERY_ITEMS,
        "defaultVideoQuality": "max",
        "defaultAudioQuality": "best",
    }


def _download_gallery_files(url: str, indices: list[int]) -> tuple[Path, list[Path]]:
    executable = _gallery_command()
    if not executable:
        raise RuntimeError("Mesin galeri belum terpasang pada server. Pastikan gallery-dl selesai dipasang saat deployment.")
    if not indices or len(indices) > MAX_GALLERY_ITEMS:
        raise ValueError(f"Pilih 1 sampai {MAX_GALLERY_ITEMS} media.")
    if any(type(index) is not int or index < 1 or index > MAX_GALLERY_SOURCE_ITEMS for index in indices):
        raise ValueError("Nomor media yang dipilih tidak valid.")
    job_dir = Path(tempfile.mkdtemp(prefix="gallery-", dir=TEMP_ROOT))
    command = [executable, "--config-ignore", "--no-input", "--no-colors", "--quiet",
               "--no-mtime", "--no-skip", "--filesize-max", f"{max(1, max(MAX_GALLERY_FILE_BYTES, MAX_GALLERY_VIDEO_BYTES) // (1024 * 1024))}M",
               "--range", f"1-{MAX_GALLERY_SOURCE_ITEMS}", "--filter",
               "num in (" + ",".join(str(i) for i in indices) + ")",
               "--directory", str(job_dir), "--filename", "{num:>03}.{extension}", "--", url]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=150, check=False)
        files = sorted(path for path in job_dir.rglob("*") if path.is_file() and path.suffix.lower() in (IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS))
        if result.returncode not in (0, 1) or not files:
            detail = (result.stderr or result.stdout or "Extractor galeri tidak menemukan media yang dipilih.").strip().splitlines()[-1][:240]
            raise RuntimeError(detail or "Gagal mengunduh media dari sumber.")
        if len(files) > len(indices):
            files = files[:len(indices)]
        total = 0
        for file_path in files:
            size = file_path.stat().st_size
            total += size
            limit = MAX_GALLERY_VIDEO_BYTES if file_path.suffix.lower() in VIDEO_EXTENSIONS else MAX_GALLERY_FILE_BYTES
            if size <= 0 or size > limit:
                raise RuntimeError("Ada media yang melebihi batas ukuran per berkas.")
            if total > MAX_GALLERY_TOTAL_BYTES:
                raise RuntimeError("Total media melebihi batas ukuran unduhan galeri.")
        return job_dir, files
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise



DOWNLOAD_PROGRESS: dict[str, dict] = {}
DOWNLOAD_PROGRESS_LABELS = {
    "queued": "Menunggu antrean server",
    "preparing": "Menyiapkan sumber media",
    "downloading": "Mengunduh dari sumber",
    "merging": "Menggabungkan video dan audio",
    "finalizing": "Merapikan berkas",
    "ready": "Siap diunduh",
}


def _progress_key(url: str, mode: str) -> str:
    return f"{mode}|{url}"


def _set_download_progress(url: str, mode: str, stage: str, percent: float | None = None) -> None:
    now = time.time()
    with state_lock:
        for key, value in list(DOWNLOAD_PROGRESS.items()):
            if now - value.get("updatedAt", 0) > 300:
                DOWNLOAD_PROGRESS.pop(key, None)
        entry = DOWNLOAD_PROGRESS.setdefault(_progress_key(url, mode), {})
        entry["stage"] = stage
        entry["label"] = DOWNLOAD_PROGRESS_LABELS.get(stage, stage)
        if percent is not None:
            entry["percent"] = max(0.0, min(100.0, round(float(percent), 1)))
        elif stage != "downloading":
            entry.pop("percent", None)
        entry["updatedAt"] = now
        while len(DOWNLOAD_PROGRESS) > DOWNLOAD_PROGRESS_MAX_ENTRIES:
            DOWNLOAD_PROGRESS.pop(next(iter(DOWNLOAD_PROGRESS)), None)


def _download_progress_hooks(url: str, mode: str) -> dict:
    """yt-dlp hooks that report coarse, non-sensitive stages (no URLs or tokens)."""
    def progress_hook(data: dict) -> None:
        try:
            status = data.get("status")
            if status == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes") or 0
                percent = (done / total * 100.0) if total else None
                _set_download_progress(url, mode, "downloading", percent)
            elif status == "finished":
                _set_download_progress(url, mode, "merging" if mode == "video" else "finalizing")
        except Exception:
            pass

    def postprocessor_hook(data: dict) -> None:
        try:
            if data.get("status") == "started":
                _set_download_progress(url, mode, "merging" if mode == "video" else "finalizing")
            elif data.get("status") == "finished":
                _set_download_progress(url, mode, "finalizing")
        except Exception:
            pass

    return {"progress_hooks": [progress_hook], "postprocessor_hooks": [postprocessor_hook]}


def _download_format_selector(platform: str, mode: str, quality: str) -> str:
    """Choose a stable yt-dlp selector, preferring combined Dailymotion HLS streams.

    Dailymotion often exposes each quality as a muxed stream. Prefer that single
    format first, then fall back to separate video+audio formats when available.
    Audio mode still prefers audio-only and falls back to a muxed stream that
    Petik can extract with FFmpeg after download.
    """
    if mode == "audio":
        return "bestaudio/best"
    bounded = str(quality or "max").strip().lower()
    if platform == "dailymotion":
        if bounded not in {"max", "best"}:
            try:
                height = int(bounded)
                if not 144 <= height <= 4320:
                    height = 4320
            except (TypeError, ValueError):
                height = 4320
            return f"best[height<={height}]/bestvideo[height<={height}]+bestaudio/best[height<={height}]"
        return "best/bestvideo+bestaudio"
    if bounded in {"max", "best"}:
        return "bestvideo+bestaudio/best"
    try:
        height = int(bounded)
        if not 144 <= height <= 4320:
            height = 4320
    except (TypeError, ValueError):
        height = 4320
    return f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"


def _download_media_impl(url: str, mode: str, quality: str, reuse_info: dict | None = None, output_format: str = "original", audio_quality: str = "best") -> tuple[Path, str, dict]:
    quality = str(quality or "max").strip().lower()
    output_format = str(output_format or "original").strip().lower()
    audio_quality = str(audio_quality or "best").strip().lower()
    if quality not in {"max", "best"}:
        try:
            height_limit = int(quality)
            if not 144 <= height_limit <= 4320:
                quality = "max"
        except ValueError:
            quality = "max"
    platform = _normalise_and_validate(url)[1]
    if mode == "audio":
        if output_format not in {"original", "mp3", "m4a", "wav", "flac"}:
            output_format = "original"
        if audio_quality not in {"best", "320", "256", "192", "128"}:
            audio_quality = "best"
        fmt = _download_format_selector("", "audio", quality)
        postprocessors = []
    else:
        if output_format not in {"original", "mp4"}:
            output_format = "original"
        fmt = _download_format_selector(platform, "video", quality)
        postprocessors = []

    _enforce_temp_disk_quota()
    if platform == "web":
        url = _resolve_safe_web_url(url)

    def duration_filter(info: dict, *, incomplete: bool) -> str | None:
        if platform == "web" and (info.get("is_live") or info.get("live_status") == "is_live"):
            return "Siaran langsung (live stream) dari web umum tidak didukung untuk diunduh."
        duration = info.get("duration")
        if not incomplete and duration and duration > MAX_DURATION_SECONDS:
            return f"Durasi melebihi batas {MAX_DURATION_SECONDS // 60} menit."
        return None

    clients = ["__reuse__", None] if (platform != "youtube" and reuse_info) else [None]
    if platform == "youtube":
        provider = _youtube_provider_status()
        _refresh_youtube_provider_diagnostics(provider)
        preferred = _get_cached_youtube_client(url)
        wpc_ready = bool(
            _wpc_status().get("runtimeEnabled")
            and os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower() == "wpc"
        )
        clients = _youtube_client_candidates(bool(provider.get("ready")), preferred, wpc_ready)
        if mode == "audio":
            clients = [item for item in clients if item != "web_safari_hls"]
        if reuse_info:
            # Download straight from the inspected info (no second watch-page hit);
            # a failure here falls through to a fresh extraction below.
            clients = ["__reuse__"] + clients
        _begin_youtube_diagnostics_attempt(provider, "attempting-download")

    last_error = None
    previous_client = None
    previous_error_code = None
    failure_codes: list[str] = []
    recoveries_used = 0
    for index, client in enumerate(clients):
        if client == "web_safari_hls" and _youtube_should_skip_hls_retry(previous_client, previous_error_code):
            continue
        reuse_attempt = client == "__reuse__"
        if reuse_attempt:
            client = (reuse_info or {}).get("_petik_youtube_client") or next(
                (item for item in clients if item != "__reuse__"), "mweb")
        job_dir = Path(tempfile.mkdtemp(prefix="job-", dir=TEMP_ROOT))
        outtmpl = str(job_dir / "%(id)s.%(ext)s")
        use_yt_cookies = not bool((reuse_info or {}).get("_petik_youtube_cookieless"))
        options = _yt_common_options(platform, client, use_cookies=use_yt_cookies) if platform == "youtube" else _yt_common_options(platform)
        diagnostic_logger = options.get("logger") if platform == "youtube" else None
        if platform == "youtube" and client == "web_safari_hls" and mode == "video":
            # Keep the user's requested height and avoid silent video-only streams.
            fmt_for_attempt = _youtube_hls_format_selector(quality)
        else:
            fmt_for_attempt = fmt
        effective_max_bytes = min(MAX_FILE_BYTES, MAX_AUDIO_BYTES) if mode == "audio" else MAX_FILE_BYTES
        effective_max_mb = max(1, effective_max_bytes // (1024 * 1024))
        options.update(_download_progress_hooks(url, mode))
        options.update({
            "format": fmt_for_attempt,
            "outtmpl": outtmpl,
            "match_filter": duration_filter,
            "max_filesize": effective_max_bytes,
            "postprocessors": postprocessors,
            "restrictfilenames": True,
            "windowsfilenames": True,
            "overwrites": True,
            "noprogress": True,
            "concurrent_fragment_downloads": 3,
            "fragment_retries": 2,
        })
        if mode == "video" and output_format == "mp4":
            options["merge_output_format"] = "mp4"
        elif mode == "video" and output_format == "original":
            options.pop("merge_output_format", None)
        if platform == "youtube":
            options.update(YOUTUBE_RETRY_OPTIONS)
        try:
            if platform == "youtube":
                _record_youtube_attempt(str(client), "attempting-download")
                _update_youtube_diagnostics(lastStrategy=str(client))
            with YoutubeDL(options) as ydl:
                if reuse_attempt:
                    info = ydl.process_ie_result(_prepare_reuse_info(reuse_info), download=True)
                else:
                    try:
                        info = ydl.extract_info(url, download=True)
                    except Exception:
                        if platform != "web":
                            raise
                        web_fallback = _try_web_html_extract(url)
                        if not web_fallback:
                            raise
                        info = ydl.process_ie_result(_prepare_reuse_info(web_fallback), download=True)
                if not info:
                    raise RuntimeError("Platform tidak mengembalikan media.")
                if info.get("_type") == "playlist":
                    entries = [item for item in (info.get("entries") or []) if item]
                    if not entries:
                        raise RuntimeError("Postingan tidak memiliki media yang bisa diunduh.")
                    info = entries[0]

            candidates = [
                path for path in job_dir.rglob("*")
                if path.is_file() and path.suffix.lower() not in (
                    IMAGE_EXTENSIONS | {".json", ".description", ".vtt", ".srt", ".part", ".ass", ".lrc", ".txt"}
                )
            ]
            if not candidates and mode == "audio" and platform in ("web", "youtube"):
                stream_url, stream_headers = _pick_remote_web_audio_source(info, fallback_url=url if platform == "web" else "")
                if stream_url:
                    extracted_remote = _extract_audio_from_remote_web_url(
                        stream_url, job_dir, headers=stream_headers, max_bytes=effective_max_bytes
                    )
                    if extracted_remote:
                        candidates = [extracted_remote]
            probed_stream = None
            if not candidates and mode == "video" and platform == "web":
                video_stream_url, video_stream_headers = _pick_remote_web_video_source(info, fallback_url=url)
                if video_stream_url:
                    probed_stream = _probe_remote_stream_head(video_stream_url, headers=video_stream_headers)
                    if (
                        probed_stream
                        and output_format == "original"
                        and quality in {"max", "best"}
                    ):
                        stream_len = int(probed_stream.get("content_length") or 0)
                        if stream_len > DIRECT_STREAM_MAX_BYTES:
                            raise RuntimeError(
                                f"Ukuran berkas sumber ({stream_len // (1024 * 1024)} MB) melebihi batas streaming langsung ({DIRECT_STREAM_MAX_MB} MB)."
                            )
                        ct = str(probed_stream.get("content_type") or "video/mp4").lower()
                        ext_map = {
                            "video/webm": "webm",
                            "video/quicktime": "mov",
                            "video/x-matroska": "mkv",
                            "video/mp4": "mp4",
                        }
                        inferred_ext = ext_map.get(ct) or str(info.get("ext") or "mp4").lstrip(".") or "mp4"
                        stream_filename = _safe_filename(info, inferred_ext)
                        shutil.rmtree(job_dir, ignore_errors=True)
                        stream_info = dict(info) if isinstance(info, dict) else {}
                        stream_info["_petik_direct_stream"] = probed_stream
                        return None, stream_filename, stream_info
            if not candidates:
                est_size = _info_estimated_filesize(info)
                if not est_size and probed_stream:
                    est_size = int(probed_stream.get("content_length") or 0)
                if est_size and est_size > effective_max_bytes:
                    raise RuntimeError(
                        f"Ukuran berkas sumber ({est_size // (1024 * 1024)} MB) melebihi batas server ({effective_max_mb} MB)."
                    )
                raise RuntimeError("Extractor membaca tautan, tetapi berkas media tidak terbentuk.")
            file_path = max(candidates, key=lambda path: path.stat().st_size)
            if mode == "audio" and file_path.suffix.lower() in VIDEO_EXTENSIONS:
                # Several social extractors (notably Pinterest/X) expose one
                # muxed video URL instead of a distinct audio-only format.
                # Extract its real audio stream before validating the result.
                file_path = _extract_audio_from_video_file(file_path, max_bytes=effective_max_bytes)
            if mode == "audio" and (output_format != "original" or audio_quality != "best"):
                file_path = _transcode_media_file(
                    file_path, "audio",
                    _gallery_settings({"audioFormat": output_format, "audioQuality": audio_quality}),
                    max_bytes=effective_max_bytes,
                )
            elif mode == "video" and (output_format == "mp4" or quality not in {"max", "best"}):
                file_path = _transcode_media_file(
                    file_path, "video",
                    _gallery_settings({"videoFormat": output_format, "videoQuality": quality}),
                    max_bytes=effective_max_bytes,
                )
            size = file_path.stat().st_size
            if size <= 0 or size > effective_max_bytes:
                raise RuntimeError(f"Ukuran berkas di luar batas Petik (maksimal {effective_max_mb} MB).")
            if mode == "audio" and file_path.suffix.lower() not in (AUDIO_EXTENSIONS | {".webm"}):
                raise RuntimeError("Extractor tidak menghasilkan format audio yang didukung.")
            if mode == "video" and file_path.suffix.lower() not in {".mp4", ".m4v", ".mov", ".webm", ".mkv"}:
                raise RuntimeError("Format video hasil ekstraksi tidak didukung.")
            if platform == "youtube":
                _record_youtube_attempt(str(client), "download-success")
                _cache_youtube_client(url, str(client))
            return file_path, _safe_filename(info, file_path.suffix.lstrip(".") or ("mp3" if mode == "audio" else "mp4")), info
        except Exception as exc:
            last_error = exc
            shutil.rmtree(job_dir, ignore_errors=True)
            is_size_limit_error = any(
                term in str(exc or "").lower()
                for term in ("melebihi batas server", "di luar batas petik", "melebihi batas ukuran")
            )
            if platform != "youtube":
                if reuse_attempt and not is_size_limit_error:
                    time.sleep(1.0)
                    continue  # cached inspect info failed (e.g. expired URL); fall back to fresh extract_info
                raise
            observed_429 = bool(getattr(diagnostic_logger, "http_429_seen", False))
            code = "http_429" if observed_429 else _youtube_error_code(exc)
            stage = "http_429" if observed_429 else getattr(diagnostic_logger, "last_stage", None)
            is_rate_limited = observed_429 or code == "http_429"
            if is_rate_limited:
                _activate_youtube_cooldown(str(client), stage or "http_429")
                last_error = RuntimeError(f"YouTube HTTP Error 429: permintaan dari server Petik dibatasi sementara. Detail extractor: {str(exc)[:180]}")
            previous_client, previous_error_code = str(client), code
            failure_codes.append(code)
            _record_youtube_attempt(str(client), "download-failed", code, stage=stage)
            if is_size_limit_error:
                break
            # Bounded token recovery: only for a GVS 403 after a token was actually handed over.
            if (
                _youtube_is_gvs_403(code, stage) and recoveries_used < YOUTUBE_TOKEN_RECOVERY_MAX
                and not reuse_attempt
                and bool(YOUTUBE_DIAGNOSTICS.get("tokenGenerationObserved"))
            ):
                recoveries_used += 1
                if _bgutil_invalidate_tokens() == "ok":
                    clients.insert(index + 1, client)  # one extra try of the same client
                    _update_youtube_diagnostics(tokenRecoveryAttemptedThisJob=True)
                    continue
            if reuse_attempt and not is_rate_limited:
                continue  # reused info failed (expired URL etc.): extract fresh next
            if _youtube_botcheck_exhausted(failure_codes):
                break
            if is_rate_limited or index >= len(clients) - 1 or not _youtube_should_fallback(exc):
                break
            _youtube_fallback_pause()

    if platform == "youtube":
        _finish_youtube_diagnostics("download-failed", _youtube_error_code(last_error))
    if last_error:
        raise last_error
    raise RuntimeError("Unduhan tidak berhasil.")


def _download_media(url: str, mode: str, quality: str, output_format: str = "original", audio_quality: str = "best") -> tuple[Path, str, dict]:
    platform = _normalise_and_validate(url)[1]
    if platform != "youtube":
        reuse = _get_social_info(url)
        return _download_media_impl(url, mode, quality, reuse_info=reuse, output_format=output_format, audio_quality=audio_quality)
    try:
        with _youtube_job("download"):
            with YOUTUBE_PACING_LOCK:
                followup = _consume_youtube_inspect_cache(url)
                _youtube_request_gate(allow_recent_inspect_followup=followup)
            _log_memory("download-start")
            reuse = _take_youtube_download_info(url)
            holder = {"info": reuse}

            def _run_download():
                first = holder.pop("info", None)
                if first:
                    return _download_media_impl(url, mode, quality, reuse_info=first, output_format=output_format, audio_quality=audio_quality)
                return _download_media_impl(url, mode, quality, output_format=output_format, audio_quality=audio_quality)

            return _with_youtube_rotation(_run_download, prefer_proxy=(reuse or {}).get("_petik_proxy"))
    finally:
        _cleanup_youtube_cookie_file()


def _store_file(path: Path, filename: str) -> str:
    _enforce_temp_disk_quota()
    token = secrets.token_urlsafe(24)
    expiry = time.time() + FILE_TTL_SECONDS
    with state_lock:
        active_files[token] = (path, filename, expiry)
    return token


def _store_stream(stream_meta: dict, filename: str) -> str:
    token = secrets.token_urlsafe(24)
    expiry = time.time() + FILE_TTL_SECONDS
    entry = {
        "url": str(stream_meta.get("url") or ""),
        "headers": _sanitize_stream_headers(stream_meta.get("headers")),
        "content_type": str(stream_meta.get("content_type") or "video/mp4"),
        "content_length": int(stream_meta.get("content_length") or 0),
        "accept_ranges": str(stream_meta.get("accept_ranges") or "bytes"),
        "filename": str(filename or "video.mp4"),
        "expiry": expiry,
    }
    with state_lock:
        if len(active_streams) >= 128:
            oldest = min(active_streams.items(), key=lambda item: float(item[1].get("expiry") or 0))[0]
            active_streams.pop(oldest, None)
        active_streams[token] = entry
    return token


def _truncate_message(message: str, limit: int = 350) -> str:
    text = " ".join(str(message or "").split()).strip()
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    cut = text[: limit - 1]
    last_space = cut.rfind(" ")
    if last_space >= int((limit - 1) * 0.6):
        cut = cut[:last_space]
    return cut.rstrip(" ,;:-") + "…"


def _sanitize_log_text(text: str) -> str:
    cleaned = str(text or "")
    cleaned = re.sub(r"https?://[^\s\"'<>]+", "[url]", cleaned)
    cleaned = re.sub(r"/tmp/[^\s\"'<>]+", "[tmp-path]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:260]


def _log_sanitized_error(context_label: str, exc: BaseException) -> None:
    try:
        logging.getLogger("uvicorn.error").warning(
            "[Petik %s] %s: %s",
            context_label,
            type(exc).__name__,
            _sanitize_log_text(str(exc)),
        )
    except Exception:
        pass


_RAW_INTERNAL_ERROR_MARKERS = (
    "/tmp/", "/app/", "/usr/", "/var/", "/home/", "petik-media", "traceback",
    "error:", "warning:", "yt-dlp", "yt_dlp", "ffmpeg", "ffprobe", "gallery-dl",
    "curl:", "urllib", "httpx", "ssl:", "errno", "http error", "unable to ",
    "failed to ", "cannot ", "could not ", "no such file", "permission denied",
    "connection reset", "name or service not known", "certificate verify",
    "returned non-zero exit status", "broken pipe", "read timed out", "eof occurred",
)


def _is_safe_indonesian_user_message(text: str) -> bool:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned or len(cleaned) > 350:
        return False
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _RAW_INTERNAL_ERROR_MARKERS):
        return False
    if re.search(r"https?://|\b[a-z]:\\", lowered):
        return False
    return True


def _error(
    code: str,
    message: str,
    status_code: int = 502,
    service: str | None = None,
    headers: dict[str, str] | None = None,
    reason: str | None = None,
):
    context = {"message": _truncate_message(message, 350)}
    if reason:
        context["reason"] = reason
    if service:
        context["service"] = service
    return JSONResponse(
        {"status": "error", "error": {"code": code, "context": context}},
        status_code=status_code,
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(_request: Request, _exc: RequestValidationError):
    return _error(
        "error.api.request.invalid",
        "Format permintaan tidak valid. Periksa parameter yang dikirim lalu coba lagi.",
        422,
        headers={"Cross-Origin-Resource-Policy": "cross-origin"},
    )


@app.exception_handler(Exception)
async def _handle_unhandled_exception(_request: Request, exc: Exception):
    _log_sanitized_error("unhandled", exc)
    return _error(
        "error.api.internal",
        "Terjadi kesalahan internal pada server. Silakan coba lagi beberapa saat.",
        500,
        headers={"Cross-Origin-Resource-Policy": "cross-origin"},
    )


def _extract_error(exc: Exception, platform: str):
    _log_sanitized_error(platform or "extract", exc)
    original = str(exc)[:500] or "Media tidak tersedia."
    lowered = original.lower()
    code = "error.api.content.video.unavailable"
    if platform == "reddit":
        reddit_diag = getattr(exc, "_reddit_diagnostics", None)
        if not isinstance(reddit_diag, dict):
            reddit_diag = _get_reddit_request_diagnostics()
        if "http error 429" in lowered or "rate limit" in lowered or reddit_diag.get("lastOutcome") == "rate_limited":
            return _error("error.api.reddit.rate_limit", "Reddit membatasi permintaan dari server Petik (HTTP 429). Petik menghentikan percobaan ulang otomatis; coba lagi setelah beberapa saat.", 429, platform, {"Retry-After": "60"})
        if "captcha" in lowered or "challenge" in lowered or reddit_diag.get("lastBlockType") in {"captcha", "javascript_challenge", "anti_bot_block"}:
            return _error("error.api.reddit.challenge", "Reddit menampilkan pemeriksaan anti-bot atau JavaScript challenge kepada server Petik. Tautan masih dapat dibuka di browser, tetapi media belum bisa diambil secara anonim dari server.", 502, platform)
        if "account authentication is required" in lowered or "login required" in lowered or "403" in lowered or reddit_diag.get("lastOutcome") == "blocked":
            return _error("error.api.reddit.public_access", "Reddit menolak akses publik dari alamat server Petik (HTTP 403 atau autentikasi diperlukan). Petik tidak meminta password atau cookie akun; postingan ini belum bisa diekstrak secara anonim dari server.", 502, platform)
    status_code = 502
    response_headers = None
    if "there is no video in this post" in lowered or "no video in this post" in lowered:
        code = "error.api.gallery.unavailable"
        message = "Postingan Instagram ini tidak menyediakan stream video. Petik sudah mencoba extractor foto, tetapi server belum menerima data foto publik. Pastikan postingan bisa dibuka tanpa login; Instagram juga dapat membatasi akses dari server."
    elif platform == "facebook" and any(term in lowered for term in ("unsupported url", "no formats", "no media", "not supported")):
        code = "error.api.gallery.unavailable"
        message = "Facebook tidak mengembalikan data media publik yang bisa dibaca Petik. Periksa apakah tautan dapat dibuka tanpa login; beberapa postingan atau album membatasi akses anonim dari server."
    elif platform == "youtube" and any(term in lowered for term in (
        "sign in to confirm you're not a bot", "confirm you're not a bot", "confirm you’re not a bot",
        "po token", "bgutil", "botguard", "http error 403", "403: forbidden",
        "youtube gagal pada client yang diuji", "no downloadable formats", "http error 429", "http_429",
        "age_restricted", "age restricted", "members only", "video unavailable", "this video is not available",
        "too many requests", "http error 500", "http error 502", "http error 503", "http error 504",
        "login_required",
        "n challenge", "challenge solving failed", "js challenge",
    )):
        code = "error.api.youtube.restricted"
        # 429 wins over any later bot-check text from the same extraction attempt.
        if any(term in lowered for term in ("http error 429", "http_429", "too many requests")):
            code = "error.api.rate.limit"
            status_code = 429
            retry_after = max(1, _youtube_rate_control_snapshot().get("cooldownRemainingSeconds") or YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS)
            message = f"YouTube membatasi permintaan sementara dari server (HTTP 429). Coba lagi dalam sekitar {retry_after} detik."
            response_headers = {"Retry-After": str(retry_after)}
        elif "sign in to confirm" in lowered or "confirm you're not a bot" in lowered or "confirm you’re not a bot" in lowered:
            message = "YouTube menolak permintaan publik dengan pemeriksaan anti-bot. Coba lagi beberapa saat lagi."
        elif any(term in lowered for term in ("http error 500", "http error 502", "http error 503", "http error 504")):
            message = "Server YouTube sedang mengalami gangguan atau gagal merespons. Coba lagi beberapa saat."
        elif any(term in lowered for term in ("n challenge", "challenge solving failed", "js challenge")):
            message = "Layanan sedang mengalami kendala teknis saat memproses halaman YouTube. Silakan coba lagi beberapa saat."
        elif "po token" in lowered or "bgutil" in lowered or "botguard" in lowered:
            message = "Verifikasi sesi YouTube belum berhasil diproses oleh server. Silakan coba lagi beberapa saat."
        elif any(term in lowered for term in ("login_required", "age_restricted", "private", "members only", "video unavailable", "this video is not available")):
            message = "Video YouTube ini kemungkinan privat, dibatasi usia/wilayah, khusus anggota, atau memerlukan login. Petik tidak menggunakan cookie atau login akun secara otomatis."
        else:
            message = "Client YouTube yang tersedia tidak memberikan format media yang dapat diunduh. Video mungkin dibatasi atau YouTube hanya memberikan format streaming yang tidak kompatibel."
    elif platform == "web" and any(term in lowered for term in ("cloudflare", "anti-bot challenge", "impersonate")):
        code = "error.api.web.cloudflare"
        message = "Halaman web ini dilindungi pemeriksaan anti-bot Cloudflare yang memblokir server (HTTP 403). Coba tempel tautan mirror/direct video-nya langsung (mis. Pixeldrain) atau unduh berkasnya ke perangkat lalu pilih lewat File Lokal."
    elif platform == "web" and any(term in lowered for term in ("unsupported url", "not supported", "no video formats", "unable to extract", "no media", "belum didukung")):
        code = "error.api.content.video.unavailable"
        message = "Tidak ditemukan video publik yang dapat diambil pada halaman web ini (mungkin tidak ada video tertanam, butuh login, atau berproteksi DRM)."
    elif "unsupported url" in lowered or "not supported" in lowered or "belum didukung" in lowered:
        code = "error.api.link.unsupported"
        message = "Jenis tautan ini belum didukung oleh extractor yang tersedia."
    elif "too many requests" in lowered or "429" in lowered or "rate limit" in lowered:
        code = "error.api.rate.limit"
        message = "Platform membatasi permintaan sementara. Coba lagi beberapa saat."
    elif any(term in lowered for term in ("private", "login", "sign in", "not available", "deleted", "403: forbidden", "401: unauthorized")):
        message = "Konten tidak dapat diakses secara publik tanpa login, atau platform sedang membatasi server Petik."
    elif "timed out" in lowered or "timeout" in lowered:
        message = "Platform terlalu lama merespons. Coba lagi beberapa saat."
    elif "gallery" in lowered and ("not installed" in lowered or "missing" in lowered):
        message = "Fitur unduhan galeri sedang tidak tersedia untuk sementara waktu. Silakan coba lagi nanti."
    elif _is_safe_indonesian_user_message(original):
        message = original
    else:
        message = "Media tidak dapat diproses saat ini. Pastikan tautan valid dan bersifat publik, lalu coba lagi beberapa saat."
    return _error(code, message, status_code, platform, response_headers)


def _acquire(request: Request, slots=None, busy_message: str | None = None):
    """Acquire an operation-specific slot after applying the shared request rate limit."""
    _cleanup_expired()
    if _rate_limited(_client_key(request)):
        return _error("error.api.rate.limit", "Terlalu banyak permintaan. Tunggu sebentar, lalu coba lagi.", 429)
    semaphore = slots or download_slots
    if not semaphore.acquire(blocking=False):
        return _error(
            "error.api.rate.limit",
            busy_message or "Server sedang memproses unduhan lain. Coba lagi sebentar.",
            429,
            headers={"Retry-After": "5"},
            reason="queue_full",
        )
    return None


def _normalise_request(payload: dict):
    try:
        return _normalise_and_validate(str(payload.get("url") or "")), None
    except ValueError as exc:
        return None, _error("error.api.link.unsupported", str(exc), 400)


def _run_download(url: str, platform: str, mode: str, quality: str, request: Request, output_format: str = "original", audio_quality: str = "best"):
    _set_download_progress(url, mode, "preparing")
    try:
        path, filename, info = _download_media(url, mode, quality, output_format=output_format, audio_quality=audio_quality)
        if path is None and isinstance(info, dict) and info.get("_petik_direct_stream"):
            stream_meta = info["_petik_direct_stream"]
            token = _store_stream(stream_meta, filename)
            _set_download_progress(url, mode, "ready", 100.0)
            return {
                "status": "tunnel",
                "url": f"{_base_url(request)}/api/file/{token}",
                "filename": filename,
                "service": platform,
                "title": info.get("title"),
                "quality": quality,
                "streamed": True,
                "sizeBytes": int(stream_meta.get("content_length") or 0),
                "maxBytes": DIRECT_STREAM_MAX_BYTES,
            }
        token = _store_file(path, filename)
        _set_download_progress(url, mode, "ready", 100.0)
        return {
            "status": "tunnel",
            "url": f"{_base_url(request)}/api/file/{token}",
            "filename": filename,
            "service": platform,
            "title": info.get("title"),
            "quality": quality,
        }
    except Exception as exc:
        return _extract_error(exc, platform)


@app.get("/")
def server_info(request: Request):
    features = ["inspect", "quality-picker", "audio-format-quality", "photo-format-resolution", "video-format-resolution", "original-quality-default"]
    if SERVICE_ROLE != "social":
        features.append("youtube-po-token-provider")
    if SERVICE_ROLE != "youtube":
        features += ["mixed-media-gallery", "single-media-actions", "multi-media-selection", "mixed-media-zip-download", "threads-public-photo-video-gallery", "audio-video-mux-preservation", "multi-format-per-media-type", "single-video-audio-extraction", "carousel-audio-mode", "pinterest-photo-video-resolver", "reddit-public-html-fallback", "tiktok-video-only-preview", "x-single-video-audio", "spotify-oembed-metadata", "apple-music-catalog-metadata", "apple-music-official-preview", "generic-web-video"]
    features.append("temporary-tunnel")
    return {
        "cobalt": {
            "version": f"petik-universal-{APP_VERSION}",
            "url": _base_url(request),
            "role": SERVICE_ROLE,
            "services": SERVICES,
            "durationLimit": MAX_DURATION_SECONDS,
            "maxFileMB": MAX_FILE_MB,
            "features": features,
        },
        "git": {"remote": "Petik Universal Extractor"},
    }


def _package_available(package_name: str) -> bool:
    try:
        from importlib.metadata import version as package_version
        return bool(package_version(package_name))
    except Exception:
        return False


def _ytdlp_version() -> str:
    try:
        from yt_dlp.version import __version__
        return str(__version__)
    except Exception:
        return "unknown"


def _gallery_version() -> str:
    if not _gallery_command():
        return "missing"
    try:
        from importlib.metadata import version as package_version, PackageNotFoundError
        try:
            return package_version("gallery-dl")[:40]
        except PackageNotFoundError:
            pass
    except Exception:
        pass
    try:
        result = subprocess.run([_gallery_command(), "--version"], capture_output=True, text=True, timeout=5, check=False)
        return (result.stdout or result.stderr or "unknown").strip()[:40]
    except Exception:
        return "unknown"


# --- v1.21: restart server YouTube dari web Petik --------------------------------
BOOT_ID = secrets.token_hex(4)
APP_STARTED_MONOTONIC = time.monotonic()
RESTART_MIN_UPTIME_SECONDS = _bounded_env_int("YOUTUBE_RESTART_MIN_UPTIME_SECONDS", 300, 60, 3600)
RESTART_FAILURE_WINDOW_SECONDS = _bounded_env_int("YOUTUBE_RESTART_FAILURE_WINDOW_SECONDS", 1200, 60, 7200)
RESTART_DELAY_SECONDS = 1.5
_restart_lock = threading.Lock()
_restart_scheduled = False


def _terminate_process() -> None:
    """Hentikan proses; Render menjalankan ulang instans (dan start.sh membuat identitas WARP baru)."""
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except OSError:
        pass
    time.sleep(8)
    os._exit(0)


def _youtube_recent_block_state() -> bool:
    """True bila percobaan YouTube terakhir gagal karena bot-check/429 dalam jendela waktu terakhir."""
    snap = _youtube_diagnostics_snapshot()
    if snap.get("lastOutcome") not in {"failed", "cooldown-blocked"}:
        return False
    if snap.get("lastErrorCode") not in {"bot_check", "http_429"}:
        return False
    try:
        updated = calendar.timegm(time.strptime(str(snap.get("updatedAt") or ""), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return False
    return time.time() - updated <= RESTART_FAILURE_WINDOW_SECONDS


def _restart_error(status_code: int, code: str, message: str, retry_after: int | None = None) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    body = {"success": False, "status": "error", "error": {"code": code, "context": {"message": message}}}
    if retry_after:
        body["retryAfter"] = retry_after
    return JSONResponse(body, status_code=status_code, headers=headers)


def _admin_token_expected() -> str:
    return (os.getenv("YOUTUBE_RESTART_TOKEN") or "").strip()


def _has_valid_admin_token(request: Request | None) -> bool:
    expected = _admin_token_expected()
    if not expected or request is None:
        return False
    supplied = (
        request.headers.get("x-petik-admin-token")
        or request.headers.get("x-petik-restart-token")
        or ""
    ).strip()
    return bool(supplied) and secrets.compare_digest(expected, supplied)


def _require_admin_token(request: Request | None, disabled_message: str) -> JSONResponse | None:
    expected = _admin_token_expected()
    if not expected:
        return _error(
            "error.api.auth.disabled",
            disabled_message,
            503,
            headers={"Cross-Origin-Resource-Policy": "cross-origin"},
        )
    if not _has_valid_admin_token(request):
        return _error(
            "error.api.auth.forbidden",
            "Token administrasi wajib dan harus cocok.",
            403,
            headers={"Cross-Origin-Resource-Policy": "cross-origin"},
        )
    return None


@app.post("/api/youtube/restart")
def restart_youtube_service(request: Request):
    """Restart instans ini (fail-closed: wajib YOUTUBE_RESTART_TOKEN)."""
    global _restart_scheduled
    if SERVICE_ROLE == "social":
        return _restart_error(400, "restart.wrong_role", "Server ini khusus sosmed. Restart hanya tersedia di server YouTube.")
    origin = request.headers.get("origin", "").strip()
    if origin and origin not in allowed_origins:
        return _restart_error(403, "restart.origin_denied", "Asal permintaan tidak diizinkan.")
    if _rate_limited(_client_key(request)):
        return _restart_error(429, "restart.rate_limited", "Terlalu banyak permintaan. Coba lagi nanti.", 60)
    expected = _admin_token_expected()
    if not expected:
        return _restart_error(
            503,
            "restart.disabled",
            "Endpoint restart dinonaktifkan karena token administrasi belum dikonfigurasi.",
        )
    if not _has_valid_admin_token(request):
        return _restart_error(403, "restart.bad_token", "Kode restart wajib dan harus cocok.")
    uptime = time.monotonic() - APP_STARTED_MONOTONIC
    min_uptime = 60
    if uptime < min_uptime:
        wait = int(min_uptime - uptime) + 1
        return _restart_error(409, "restart.too_soon", f"Server baru saja menyala. Tunggu sekitar {wait} detik sebelum restart lagi.", wait)
    busy = (
        getattr(download_slots, "_value", MAX_CONCURRENT) < MAX_CONCURRENT
        or getattr(inspect_slots, "_value", INSPECT_MAX_CONCURRENT) < INSPECT_MAX_CONCURRENT
        or getattr(preview_slots, "_value", PREVIEW_MAX_CONCURRENT) < PREVIEW_MAX_CONCURRENT
    )
    if busy:
        return _restart_error(409, "restart.busy", "Server sedang memproses unduhan atau pemeriksaan. Coba lagi sebentar lagi.", 15)
    with _restart_lock:
        if _restart_scheduled:
            return JSONResponse({"success": True, "status": "restarting", "bootId": BOOT_ID, "estimatedSeconds": 60})
        _restart_scheduled = True
    threading.Timer(RESTART_DELAY_SECONDS, _terminate_process).start()
    return JSONResponse({"success": True, "status": "restarting", "bootId": BOOT_ID, "estimatedSeconds": 60},
                        headers={"Cache-Control": "no-store"})


def _public_health_payload() -> dict:
    """Fast, lightweight, zero-probe public health payload safe for Render healthchecks."""
    return {
        "bootId": BOOT_ID,
        "uptimeSeconds": int(time.monotonic() - APP_STARTED_MONOTONIC),
        "restartTokenConfigured": bool(_admin_token_expected()),
        "success": True,
        "status": "healthy",
        "version": APP_VERSION,
        "role": SERVICE_ROLE,
        "services": SERVICES,
        "genericWebEnabled": SERVICE_ROLE != "youtube",
        "previewDelivery": {
            "directWhenSafe": True,
            "youtubeUsesProxy": True,
            "proxyFallback": True,
            "note": "Social video preview uses its public CDN directly only when extractor metadata does not require server-only auth headers; otherwise it uses the byte-range proxy.",
        },
        "downloadLimits": {
            "maxFileMB": MAX_FILE_MB,
            "maxFileBytes": MAX_FILE_BYTES,
            "fileLimitUnit": "MiB (1 MB pada label = 1.048.576 byte)",
            "maxDurationSeconds": MAX_DURATION_SECONDS,
            "maxDurationMinutes": MAX_DURATION_SECONDS // 60,
            "maxConcurrentDownloads": MAX_CONCURRENT,
            "transcodeTimeoutSeconds": TRANSCODE_TIMEOUT_SECONDS,
            "scope": "youtube-only" if SERVICE_ROLE == "youtube" else "social-only" if SERVICE_ROLE == "social" else "all-services",
        },
        "requestCapacity": {
            "downloadSlots": MAX_CONCURRENT,
            "downloadSlotsAvailable": max(0, int(getattr(download_slots, "_value", MAX_CONCURRENT))),
            "inspectSlots": INSPECT_MAX_CONCURRENT,
            "inspectSlotsAvailable": max(0, int(getattr(inspect_slots, "_value", INSPECT_MAX_CONCURRENT))),
            "previewSlots": PREVIEW_MAX_CONCURRENT,
            "capacityState": (
                "high_memory"
                if _memory_pressure_high()
                else ("busy" if max(0, int(getattr(download_slots, "_value", MAX_CONCURRENT))) <= 0 else "ok")
            ),
            "note": "Inspeksi metadata memakai slot terpisah dan tidak mengurangi kapasitas unduhan.",
        },
        "engine": "yt-dlp+gallery-dl+ffmpeg+pot-providers",
        "ffmpegAvailable": bool(shutil.which("ffmpeg")),
        "mediaOutputOptions": {
            "photoFormats": ["original", "jpg", "png", "webp"],
            "photoMaxSidePixels": ["max", 1600, 1080, 720],
            "videoFormats": ["original", "mp4"],
            "videoMaxHeight": ["max", 1080, 720, 480],
            "audioFormats": ["original", "mp3", "m4a", "wav", "flac"],
            "audioBitrateKbps": ["best", 320, 256, 192, 128],
            "default": {"photoFormat": "original", "photoResolution": "max", "videoFormat": "original", "videoQuality": "max", "audioFormat": "original", "audioQuality": "best"},
        },
        "galleryDlAvailable": bool(_gallery_command()),
        "galleryPlatforms": sorted(GALLERY_PLATFORMS | {"threads"}),
        "musicLinkMetadata": {"spotify": "official-oembed-no-direct-audio-download", "appleMusic": "public-catalog-metadata-optional-preview-no-drm-bypass"},
        "mixedMediaAvailable": True,
        "redditAnonymousAccessPolicy": "no login/cookie bypass; Reddit may restrict anonymous JSON and HTML access",
        "tiktokVideoOnlyPreview": True,
        "singleVideoAudioExtraction": True,
        "carouselAudioMode": True,
        "maxGalleryItems": MAX_GALLERY_ITEMS,
        "maxGalleryFileMB": MAX_GALLERY_FILE_BYTES // (1024 * 1024),
        "maxGalleryVideoMB": MAX_GALLERY_VIDEO_BYTES // (1024 * 1024),
        "maxGalleryTotalMB": MAX_GALLERY_TOTAL_BYTES // (1024 * 1024),
    }


def _full_health_payload() -> dict:
    """Detailed internal health diagnostics (admin-only)."""
    pot_provider = _bgutil_provider_status()
    wpc_status = _wpc_status()
    _refresh_youtube_provider_diagnostics(pot_provider)
    youtube_diagnostics = _youtube_diagnostics_snapshot()
    provider_mode = os.getenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil").strip().lower()
    youtube_diagnostics["providerMode"] = provider_mode
    youtube_diagnostics["rootCauseHint"] = _youtube_root_cause_hint(youtube_diagnostics)
    wpc_ready = bool(wpc_status["runtimeEnabled"] and provider_mode == "wpc")
    effective_provider = "wpc" if wpc_ready else "bgutil-http" if pot_provider["ready"] or pot_provider["enabled"] else "unavailable"
    base = _public_health_payload()
    base.update({
        "youtubePoTokenProvider": effective_provider,
        "youtubePoTokenProviderMode": provider_mode,
        "youtubePoTokenProviderEnabled": bool(wpc_ready or pot_provider["enabled"]),
        "youtubePoTokenProviderReady": bool(wpc_ready or pot_provider["ready"]),
        "youtubeBgutilProviderEnabled": pot_provider["enabled"],
        "youtubeBgutilProviderReady": pot_provider["ready"],
        "youtubePoTokenServerAvailable": pot_provider["serverAvailable"],
        "youtubePoTokenPluginVersion": pot_provider["pluginVersion"],
        "youtubePoTokenServerVersion": pot_provider["serverVersion"],
        "youtubePoTokenServerUptimeSeconds": pot_provider["serverUptimeSeconds"],
        "youtubePoTokenExpectedVersion": pot_provider["expectedVersion"],
        "youtubePoTokenClient": "mweb" if (pot_provider["ready"] or wpc_ready) else None,
        "youtubePoTokenTelemetryAvailable": pot_provider["telemetryAvailable"],
        "youtubeForceIPv4": os.getenv("YOUTUBE_FORCE_IPV4", "1").strip() == "1",
        "youtubeWpc": {
            **wpc_status,
            "note": (
                "WPC hanya aktif bila YOUTUBE_WPC_ENABLED=1, mode provider=wpc, plugin 1.1.2, dan Chrome/Chromium tersedia. "
                "Paket Docker standar tidak memasang browser; profil Dockerfile.wpc adalah opsi eksperimen "
                "dan tidak direkomendasikan untuk Render Free karena batas RAM/CPU."
            ),
            "recommendedForFreePlan": False,
        },
        "youtubeCookiesConfigured": _youtube_cookie_configured(),
        "youtubeProxy": {"configured": bool(_youtube_proxy_pool()), "kind": _youtube_proxy_kind(), **_youtube_proxy_health()},
        "youtubeWarpRotation": _warp_rotation_status(),
        "youtubeWarpPool": _warp_pool_states(),
        "youtubeJobs": _youtube_jobs_snapshot(),
        "youtubeTokenRecovery": {**YOUTUBE_TOKEN_RECOVERY, "maxPerDownload": YOUTUBE_TOKEN_RECOVERY_MAX},
        "runtime": _runtime_dependency_status(),
        "youtubeBotcheckClientLimit": YOUTUBE_BOTCHECK_CLIENT_LIMIT,
        "memory": _memory_snapshot(),
        "youtubeRateControl": _youtube_rate_control_snapshot(),
        "youtubeRequestPolicy": {
            "retries": YOUTUBE_RETRY_OPTIONS["retries"],
            "extractorRetries": YOUTUBE_RETRY_OPTIONS["extractor_retries"],
            "fragmentRetries": YOUTUBE_RETRY_OPTIONS["fragment_retries"],
            "fileAccessRetries": YOUTUBE_RETRY_OPTIONS["file_access_retries"],
            "concurrentFragments": YOUTUBE_RETRY_OPTIONS["concurrent_fragment_downloads"],
            "scope": "youtube-only; other extractors unchanged",
        },
        "youtubeHttpImpersonation": {
            "available": HAS_CURL_CFFI,
            "enabled": bool(_youtube_impersonate_target()),
            "target": _youtube_impersonate_target(),
        },
        "youtubeExperimentalOptions": {
            "playerSkip": _youtube_safe_extractor_overrides().get("player_skip", []),
            "innertubeHostConfigured": "innertube_host" in _youtube_safe_extractor_overrides(),
            "innertubeKeyConfigured": "innertube_key" in _youtube_safe_extractor_overrides(),
            "visitorDataConfigured": "visitor_data" in _youtube_safe_extractor_overrides(),
            "extraClients": _youtube_extra_clients(),
        },
        "renderRuntime": {"detected": os.getenv("RENDER", "").lower() == "true"},
        "youtubeClientFallbacks": _youtube_client_candidates(bool(pot_provider["ready"]), wpc_ready=wpc_ready),
        "youtubeDownloadFallbacks": _youtube_client_candidates(bool(pot_provider["ready"]), wpc_ready=wpc_ready),
        "youtubeDiagnostics": youtube_diagnostics,
        "ytdlpVersion": _ytdlp_version(),
        "galleryDlVersion": _gallery_version(),
        "threadsMediaResolver": "public-page-json-exact-shortcode-final-redirect-mixed-carousel",
        "threadsPhotoResolver": "public-page-json",
        "instagramMediaResolver": "gallery-dl+logged-out-graphql+page-json-photo-video",
        "instagramPhotoResolver": "gallery-dl+logged-out-graphql+page-json",
        "facebookPhotoResolver": "gallery-dl+og-image+post-scoped-json",
        "socialPublicFallbackAvailable": HAS_CURL_CFFI,
        "instagramPublicFallbackAvailable": HAS_CURL_CFFI,
        "pinterestMediaResolver": "gallery-dl+yt-dlp+pin-resource+embedded-redux+pinimg-direct",
        "redditPublicMediaResolver": "gallery-dl+anonymous-page-html+old-reddit-html-best-effort+shreddit-player+post-json-best-effort+reddit-cdn",
        "redditPublicDiagnostics": dict(REDDIT_PUBLIC_DIAGNOSTICS),
        "javascriptRuntime": "deno" if shutil.which("deno") else "missing",
        "tempDiskQuotaMB": MAX_TEMP_TOTAL_MB,
    })
    return base


@app.get("/health")
def health(request: Request = None, detail: int = 0):
    if detail:
        denied = _require_admin_token(
            request,
            "Diagnostik detail dinonaktifkan karena token administrasi belum dikonfigurasi.",
        )
        if denied:
            return denied
        return _full_health_payload()
    return _public_health_payload()


@app.get("/api/diagnostics/health")
def diagnostics_health(request: Request):
    denied = _require_admin_token(
        request,
        "Endpoint diagnostik detail dinonaktifkan karena token administrasi belum dikonfigurasi.",
    )
    if denied:
        return denied
    return _full_health_payload()


def _is_direct_preview_stream_url(url: str, platform: str) -> bool:
    """True for direct media files or Cobalt /tunnel URLs on public hosts passed to /api/preview
    so Safari under COEP: require-corp receives Cross-Origin-Resource-Policy: cross-origin."""
    if platform != "web":
        return False
    if not _safe_preview_url(url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed_env = [h.strip().lower() for h in (os.getenv("PREVIEW_DIRECT_ALLOWED_HOSTS") or "").split(",") if h.strip()]
    if allowed_env and not any(host == a or host.endswith("." + a) for a in allowed_env):
        return False
    path = (parsed.path or "").lower()
    if path.endswith((".mp4", ".m4v", ".mov", ".webm")):
        return True
    if path.rstrip("/").endswith("/tunnel") and bool(parsed.query):
        return True
    return False


def _preview_source(url: str) -> tuple[str, dict]:
    """Resolve and briefly cache a browser-playable progressive media URL."""
    now = time.time()
    with state_lock:
        cached = preview_cache.get(url)
        if cached and cached[2] > now:
            return cached[0], cached[1]
    platform = _normalise_and_validate(url)[1]
    if _is_direct_preview_stream_url(url, platform):
        _assert_public_host_dns(url)
        headers = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1"}
        return url, headers
    info = _extract_info(url)
    media_url = _preview_url(info, platform)
    if info.get("_petik_proxy"):
        with state_lock:
            youtube_preview_proxy[url] = info["_petik_proxy"]
            if len(youtube_preview_proxy) > 256:
                youtube_preview_proxy.pop(next(iter(youtube_preview_proxy)), None)
    if not media_url:
        raise RuntimeError("Sumber tidak menyediakan stream video langsung untuk pratinjau.")
    headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
    for fmt in _media_formats(info):
        if fmt.get("url") == media_url and isinstance(fmt.get("http_headers"), dict):
            for k, v in fmt["http_headers"].items():
                headers[str(k)] = str(v)
            break
    headers.setdefault("User-Agent", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Version/17.0 Mobile/15E148 Safari/604.1")
    with state_lock:
        preview_cache[url] = (media_url, headers, now + 240)
        for key, value in list(preview_cache.items()):
            if value[2] <= now:
                preview_cache.pop(key, None)
        while len(preview_cache) > PREVIEW_CACHE_MAX_ENTRIES:
            preview_cache.pop(next(iter(preview_cache)), None)
    return media_url, headers


@app.get("/api/preview")
def preview_media(request: Request, url: str):
    """Range-aware media proxy so Safari can play, pause and seek inline previews."""
    if _preview_rate_limited(_client_key(request)):
        return _error("error.api.rate.limit", "Terlalu banyak permintaan pratinjau.", 429)
    if not preview_slots.acquire(blocking=False):
        return _error("error.api.rate.limit", "Pratinjau sedang sibuk. Coba lagi sebentar.", 429)
    upstream = None
    slot_released = False
    slot_lock = threading.Lock()
    source_url: str | None = None

    def release_slot() -> None:
        nonlocal slot_released
        with slot_lock:
            if slot_released:
                return
            slot_released = True
        try:
            if upstream is not None:
                upstream.close()
        except Exception:
            pass
        preview_slots.release()

    try:
        normalised, error = _normalise_request({"url": url})
        if error:
            release_slot()
            return error
        source_url, _platform = normalised
        media_url, upstream_headers = _preview_source(source_url)
        headers = dict(upstream_headers)
        range_header = request.headers.get("range")
        if range_header:
            headers["Range"] = range_header
        yt_proxy = (youtube_preview_proxy.get(source_url) or _youtube_proxy()) if _platform == "youtube" else None
        if yt_proxy:
            upstream = _HttpxUpstream(media_url, headers, yt_proxy)
        else:
            _assert_public_host_dns(media_url)
            req = urllib.request.Request(media_url, headers=headers, method="GET")
            opener = urllib.request.build_opener(_SafeWebRedirectHandler())
            try:
                upstream = opener.open(req, timeout=30)
            except urllib.error.HTTPError as exc:
                upstream = exc
        status = int(getattr(upstream, "status", getattr(upstream, "code", 200)) or 200)
        if status >= 400:
            with state_lock:
                preview_cache.pop(source_url, None)
            release_slot()
            return _error(
                "error.api.preview.upstream",
                "Pratinjau tidak dapat dimuat dari sumber media. Muat ulang tautan lalu coba lagi.",
                502,
                _platform,
                headers={"Cross-Origin-Resource-Policy": "cross-origin"},
            )
        raw_ct = (upstream.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if _is_direct_preview_stream_url(source_url, _platform) and (
            raw_ct.startswith("text/") or raw_ct in ("application/json", "application/javascript", "application/xhtml+xml")
        ):
            raise RuntimeError("URL pratinjau langsung tidak mengembalikan stream media.")
        if not raw_ct or raw_ct in ("application/octet-stream", "binary/octet-stream"):
            media_path = (urlparse(media_url).path or "").lower()
            if media_path.endswith(".webm"):
                content_type = "video/webm"
            elif media_path.endswith(".mov"):
                content_type = "video/quicktime"
            elif media_path.endswith(".mkv"):
                content_type = "video/x-matroska"
            else:
                content_type = "video/mp4"
        else:
            content_type = upstream.headers.get("Content-Type", "video/mp4")
        response_headers = {
            "Accept-Ranges": upstream.headers.get("Accept-Ranges", "bytes"),
            "Content-Type": content_type,
            "Cache-Control": "private, max-age=60",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        for key in ("Content-Length", "Content-Range"):
            value = upstream.headers.get(key)
            if value:
                response_headers[key] = value
        def stream():
            sent_bytes = 0
            started_at = time.monotonic()
            try:
                while True:
                    if sent_bytes >= PREVIEW_MAX_STREAM_BYTES or (time.monotonic() - started_at) >= PREVIEW_MAX_STREAM_SECONDS:
                        break
                    chunk = upstream.read(256 * 1024)
                    if not chunk:
                        break
                    remaining = PREVIEW_MAX_STREAM_BYTES - sent_bytes
                    if len(chunk) > remaining:
                        chunk = chunk[:remaining]
                    sent_bytes += len(chunk)
                    yield chunk
            finally:
                release_slot()
        bg_task = None
        try:
            from starlette.background import BackgroundTask
            bg_task = BackgroundTask(release_slot)
        except Exception:
            bg_task = None
        if bg_task is not None:
            return StreamingResponse(stream(), status_code=status, headers=response_headers, media_type=None, background=bg_task)
        return StreamingResponse(stream(), status_code=status, headers=response_headers, media_type=None)
    except Exception as exc:
        if source_url:
            with state_lock:
                preview_cache.pop(source_url, None)
        release_slot()
        _log_sanitized_error("preview", exc)
        safe_msg = str(exc) if _is_safe_indonesian_user_message(str(exc)) else "Pratinjau media tidak tersedia saat ini. Coba lagi beberapa saat."
        return _error(
            "error.api.preview.unavailable",
            safe_msg,
            502,
            headers={"Cross-Origin-Resource-Policy": "cross-origin"},
        )

@app.get("/api/diagnostics/youtube-network")
def youtube_network_diagnostics(request: Request):
    """On-demand, read-only reachability probe; never mutates global YouTube cooldown."""
    global youtube_network_probe_last_monotonic
    denied = _require_admin_token(
        request,
        "Endpoint diagnostik jaringan dinonaktifkan karena token administrasi belum dikonfigurasi.",
    )
    if denied:
        return denied
    if _rate_limited(_client_key(request)):
        return _error("error.api.rate.limit", "Terlalu banyak permintaan diagnostik.", 429)
    now = time.monotonic()
    with YOUTUBE_NETWORK_PROBE_LOCK:
        remaining = 120 - (now - youtube_network_probe_last_monotonic)
        if remaining > 0:
            return JSONResponse({
                "success": False, "status": "cooldown",
                "retryAfterSeconds": max(1, int(round(remaining))),
                "message": "Tes jaringan YouTube dibatasi maksimal sekali setiap 120 detik.",
            }, status_code=429)
        youtube_network_probe_last_monotonic = now

    checks = []
    for label, target in (
        ("youtube_watch", "https://www.youtube.com/generate_204"),
        ("innertube_host", "https://youtubei.googleapis.com/"),
    ):
        started = time.monotonic()
        status = None
        outcome = "network_error"
        try:
            req = urllib.request.Request(
                target,
                headers={"User-Agent": f"Mozilla/5.0 Petik-Network-Diagnostic/{APP_VERSION}", "Accept": "*/*"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=8) as response:
                status = int(response.status)
                outcome = "rate_limited" if status == 429 else "reachable"
                response.read(1)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            outcome = "rate_limited" if status == 429 else "reachable"
            try:
                exc.close()
            except Exception:
                pass
        except Exception:
            outcome = "network_error"
        checks.append({
            "endpoint": label, "statusCode": status, "outcome": outcome,
            "elapsedMs": max(0, int((time.monotonic() - started) * 1000)),
        })
        # A probe that receives 429 stops immediately; do not hit another
        # YouTube endpoint after the upstream has already asked us to slow down.
        if outcome == "rate_limited":
            break
    rate_limited = any(item["outcome"] == "rate_limited" for item in checks)
    reachable = all(item["outcome"] != "network_error" for item in checks)
    return JSONResponse({
        "success": reachable and not rate_limited,
        "status": "rate_limited" if rate_limited else "reachable" if reachable else "network_error",
        "checks": checks,
        "note": "Status 4xx selain 429 hanya membuktikan host merespons; bukan bukti Player API dapat mengekstrak video.",
    }, status_code=200 if reachable and not rate_limited else 503)


@app.post("/api/inspect")
def inspect_media(payload: dict, request: Request):
    limited = _acquire(request, slots=inspect_slots, busy_message="Server sedang memeriksa tautan lain. Coba lagi sebentar.")
    if limited:
        return limited
    _reset_reddit_request_diagnostics()
    try:
        normalised, error = _normalise_request(payload)
        if error:
            return error
        url, platform = normalised
        try:
            return _inspect_payload(url, platform)
        except Exception as exc:
            return _extract_error(exc, platform)
    finally:
        inspect_slots.release()


@app.post("/api/gallery/download")
def download_gallery(payload: dict, request: Request):
    limited = _acquire(request)
    if limited:
        return limited
    _reset_reddit_request_diagnostics()
    _enforce_temp_disk_quota()
    job_dir: Path | None = None
    failures: list[dict] = []
    try:
        normalised, error = _normalise_request(payload)
        if error:
            return error
        url, platform = normalised
        if platform in MUSIC_LINK_PLATFORMS:
            return _error("error.api.gallery.music_metadata_only", "Tautan katalog musik hanya menyediakan metadata dan pratinjau yang diizinkan; bukan file unduhan katalog.", 400, platform)
        if platform not in ALL_SERVICES:
            return _error("error.api.gallery.unsupported", "Platform ini belum memiliki extractor galeri campuran Petik.", 400, platform)
        raw_indices = payload.get("indices")
        if not isinstance(raw_indices, list) or not raw_indices or len(raw_indices) > MAX_GALLERY_ITEMS:
            return _error("error.api.gallery.selection", f"Pilih 1 sampai {MAX_GALLERY_ITEMS} media.", 400, platform)
        if any(type(value) is not int or value < 1 or value > MAX_GALLERY_SOURCE_ITEMS for value in raw_indices) or len(set(raw_indices)) != len(raw_indices):
            return _error("error.api.gallery.selection", "Daftar pilihan media tidak valid.", 400, platform)

        if platform == "threads":
            items = _threads_list_media(url)
            if not items:
                raise RuntimeError("Media Threads tidak lagi tersedia secara publik. Ambil ulang tautannya.")
            job_dir, files, failures = _download_meta_media_items(url, platform, items, raw_indices, settings=payload)
        elif platform in {"instagram", "facebook"}:
            try:
                info = _extract_info(url)
            except Exception:
                info = None
            items = _gallery_media_for_post(url, platform, info)
            if not items:
                raise RuntimeError("Extractor tidak menemukan item foto/video/audio publik pada postingan ini.")
            try:
                job_dir, files, failures = _download_social_gallery_items(url, platform, items, raw_indices, settings=payload)
            except Exception as direct_error:
                # Only gallery-dl items can be mapped by sourceIndex; never pass UI IDs blindly.
                selected_items = [item for item in items if int(item.get("id") or 0) in set(raw_indices)]
                if any(item.get("downloadMethod") == "yt-dlp" for item in selected_items):
                    raise direct_error
                source_indices = _gallery_dl_indices_for_items(url, platform, selected_items)
                try:
                    job_dir, files = _download_gallery_files(url, source_indices)
                    failures = _gallery_download_failures(items, raw_indices, source_indices, files)
                except Exception as fallback_error:
                    raise RuntimeError(
                        f"Unduhan media langsung gagal ({str(direct_error)[:140]}). Fallback gallery-dl juga gagal ({str(fallback_error)[:140]})."
                    ) from fallback_error
        elif platform == "pinterest":
            try:
                info = _extract_info(url)
            except Exception:
                info = None
            items = _gallery_media_for_post(url, platform, info)
            if not items:
                raise RuntimeError("Pinterest tidak mengembalikan URL foto/video publik yang dapat diverifikasi.")
            job_dir, files, failures = _download_pinterest_media_items(url, items, raw_indices)
        elif platform == "reddit":
            gallery_items = _gallery_list_media(url, platform)
            if gallery_items:
                source_indices = _gallery_source_indices(gallery_items, raw_indices)
                job_dir, files = _download_gallery_files(url, source_indices)
                failures = _gallery_download_failures(gallery_items, raw_indices, source_indices, files)
            else:
                items = _reddit_public_media_items(url)
                if not items:
                    raise RuntimeError("Reddit membatasi metadata/media untuk akses anonim. Petik tidak meminta cookie atau login; coba lagi nanti jika halaman publik dapat diakses server.")
                job_dir, files, failures = _download_meta_media_items(url, platform, items, raw_indices, settings=payload)
        elif platform in GALLERY_PLATFORMS:
            items = _gallery_list_media(url, platform)
            if not items:
                raise RuntimeError("Extractor tidak menemukan daftar media publik untuk tautan ini.")
            source_indices = _gallery_source_indices(items, raw_indices)
            job_dir, files = _download_gallery_files(url, source_indices)
            failures = _gallery_download_failures(items, raw_indices, source_indices, files)
        else:
            info = _extract_info(url)
            items = _ytdlp_gallery_media_items(info, platform)
            if not items:
                raise RuntimeError("Extractor tidak menemukan daftar media publik yang dapat diunduh satu per satu.")
            job_dir, files, failures = _download_ytdlp_gallery_items(url, platform, items, raw_indices, payload)

        # The selected mode is independent from the Carousel media count.
        requested_mode = str(payload.get("mode") or "all").strip().lower()
        if requested_mode not in {"all", "video", "audio"}:
            requested_mode = "all"
        files, mode_failures = _apply_gallery_mode(files, requested_mode)
        failures.extend(mode_failures)
        if not files:
            detail = failures[0].get("message") if failures else ("Tidak ada foto/video yang cocok untuk mode Video." if requested_mode == "video" else "Tidak ada audio atau video dengan trek audio untuk mode Audio." if requested_mode == "audio" else "Tidak ada media yang berhasil diunduh.")
            raise RuntimeError(f"Tidak ada media yang berhasil diproses untuk mode {requested_mode}. {detail}")

        # Apply format/resolution/bitrate settings exactly once per selected file.
        files, setting_failures = _apply_gallery_settings(files, payload)
        failures.extend(setting_failures)
        if not files:
            detail = failures[0].get("message") if failures else "Tidak ada media yang berhasil diproses."
            raise RuntimeError(f"Tidak ada media yang berhasil diproses dengan pengaturan ini. {detail}")

        zip_requested = bool(payload.get("zip"))
        if zip_requested:
            archive = job_dir / "petik-media.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
                for index, file_path in enumerate(files, 1):
                    suffix = file_path.suffix.lower()
                    prefix = "video" if suffix in VIDEO_EXTENSIONS else "audio" if suffix in AUDIO_EXTENSIONS else "foto"
                    bundle.write(file_path, arcname=f"{prefix}-{index:03d}{suffix}")
            for file_path in files:
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass
            token = _store_file(archive, "petik-media.zip")
            job_dir = None
            return {"status": "tunnel", "url": f"{_base_url(request)}/api/file/{token}",
                    "filename": "petik-media.zip", "count": len(files), "service": platform, "mode": requested_mode,
                    "failedCount": len(failures), "failures": failures}

        file_results = []
        for index, file_path in enumerate(files, 1):
            single_dir = Path(tempfile.mkdtemp(prefix="gallery-file-", dir=TEMP_ROOT))
            suffix = file_path.suffix.lower()
            prefix = "video" if suffix in VIDEO_EXTENSIONS else "audio" if suffix in AUDIO_EXTENSIONS else "foto"
            target = single_dir / (file_path.name[:140] or f"{prefix}-{index:03d}{suffix}")
            shutil.move(str(file_path), str(target))
            token = _store_file(target, target.name)
            file_results.append({"url": f"{_base_url(request)}/api/file/{token}", "filename": target.name})
        shutil.rmtree(job_dir, ignore_errors=True)
        job_dir = None
        return {"status": "ready", "files": file_results, "count": len(file_results), "service": platform, "mode": requested_mode,
                "failedCount": len(failures), "failures": failures}
    except ValueError as exc:
        return _error("error.api.gallery.selection", str(exc), 400)
    except Exception as exc:
        return _extract_error(exc, platform if "platform" in locals() else "gallery")
    finally:
        if job_dir is not None:
            shutil.rmtree(job_dir, ignore_errors=True)
        download_slots.release()


@app.post("/api/download")
def download_media(payload: dict, request: Request):
    limited = _acquire(request)
    if limited:
        return limited
    _reset_reddit_request_diagnostics()
    try:
        normalised, error = _normalise_request(payload)
        if error:
            return error
        url, platform = normalised
        if platform in MUSIC_LINK_PLATFORMS:
            return _error("error.api.music.metadata_only", "Petik hanya menampilkan metadata dan pratinjau resmi untuk tautan katalog ini; file penuh tidak tersedia untuk diunduh.", 400, platform)
        mode = "audio" if payload.get("mode") == "audio" else "video"
        if mode == "audio" and platform == "soundcloud":
            mode = "audio"
        quality = str(payload.get("quality") or ("best" if mode == "audio" else "max"))
        output_format = str(payload.get("format") or "original")
        audio_quality = str(payload.get("audioQuality") or "best")
        return _run_download(url, platform, mode, quality, request, output_format, audio_quality)
    finally:
        download_slots.release()


@app.post("/")
def cobalt_compatible_extract(payload: dict, request: Request):
    limited = _acquire(request)
    if limited:
        return limited
    _reset_reddit_request_diagnostics()
    try:
        normalised, error = _normalise_request(payload)
        if error:
            return error
        url, platform = normalised
        if platform in MUSIC_LINK_PLATFORMS:
            return _error(
                "error.api.music.metadata_only",
                "Petik hanya menampilkan metadata dan pratinjau resmi untuk tautan katalog ini; file penuh tidak tersedia untuk diunduh.",
                400,
                platform,
            )
        mode = "audio" if payload.get("downloadMode") == "audio" or platform == "soundcloud" else "video"
        quality = str(payload.get("videoQuality") or "max")
        output_format = str(payload.get("format") or "original")
        audio_quality = str(payload.get("audioQuality") or "best")
        return _run_download(url, platform, mode, quality, request, output_format, audio_quality)
    finally:
        download_slots.release()


@app.get("/api/progress")
def download_progress(request: Request, url: str, mode: str = "video"):
    """Coarse stage of an in-flight download for this URL (polled by the web app)."""
    if _progress_rate_limited(_client_key(request)):
        return _error(
            "error.api.rate.limit",
            "Terlalu banyak permintaan status progres. Coba lagi sebentar.",
            429,
            headers={"Retry-After": "10"},
        )
    mode = "audio" if mode == "audio" else "video"
    try:
        normalised = _normalise_and_validate(url)[0]
    except Exception:
        return JSONResponse({"stage": "idle"}, headers={"Cache-Control": "no-store"})
    with state_lock:
        entry = dict(DOWNLOAD_PROGRESS.get(_progress_key(normalised, mode)) or {})
    if not entry or time.time() - entry.get("updatedAt", 0) > 240:
        return JSONResponse({"stage": "idle"}, headers={"Cache-Control": "no-store"})
    return JSONResponse(
        {"stage": entry.get("stage", "idle"), "label": entry.get("label"), "percent": entry.get("percent")},
        headers={"Cache-Control": "no-store"},
    )


_FILE_MEDIA_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".aac": "audio/aac",
    ".weba": "audio/webm",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".zip": "application/zip",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _expired_file_response(request: Request, message: str, status_code: int):
    # A browser tapping the Unduh link should see a readable page, not raw JSON.
    if "text/html" in (request.headers.get("accept") or ""):
        safe_msg = html_lib.escape(str(message or ""))
        page = (
            "<!doctype html><html lang=id><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Petik</title><body style=\"font-family:system-ui,sans-serif;background:#f5f1ea;"
            "color:#3b2a1d;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;text-align:center\">"
            f"<div><h2>Berkas tidak tersedia</h2><p>{safe_msg}</p>"
            "<p>Kembali ke Petik, tekan Simpan lagi, lalu unduh sebelum link kedaluwarsa.</p></div></body></html>"
        )
        return HTMLResponse(
            page,
            status_code=status_code,
            headers={"Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "cross-origin"},
        )
    return JSONResponse(
        {"success": False, "error": message},
        status_code=status_code,
        headers={"Cross-Origin-Resource-Policy": "cross-origin"},
    )


def _build_content_disposition(filename: str, fallback: str = "petik-media") -> str:
    safe_name = re.sub(r'[\\/\r\n";]+', "_", str(filename or fallback)).strip(" .") or fallback
    ascii_name = safe_name.encode("ascii", "ignore").decode("ascii") or fallback
    quoted_ascii = ascii_name.replace("\\", "_").replace('"', "_")
    encoded_name = urllib.parse.quote(safe_name, safe="")
    return "attachment; filename=\"" + quoted_ascii + "\"; filename*=UTF-8''" + encoded_name


@app.get("/api/file/{token}")
def download_file(token: str, request: Request):
    with state_lock:
        item = active_files.get(token)
        stream_item = None if item else active_streams.get(token)
    if stream_item:
        if float(stream_item.get("expiry") or 0) <= time.time():
            with state_lock:
                active_streams.pop(token, None)
            return _expired_file_response(request, "Berkas sudah kedaluwarsa.", 410)
        stream_url = str(stream_item.get("url") or "")
        headers = dict(stream_item.get("headers") or {})
        range_header = request.headers.get("range")
        if range_header:
            headers["Range"] = range_header
        upstream = None
        closed_lock = threading.Lock()
        upstream_closed = False

        def close_upstream() -> None:
            nonlocal upstream_closed
            with closed_lock:
                if upstream_closed:
                    return
                upstream_closed = True
            try:
                if upstream is not None:
                    upstream.close()
            except Exception:
                pass

        try:
            _assert_public_host_dns(stream_url)
            req = urllib.request.Request(stream_url, headers=headers, method="GET")
            opener = urllib.request.build_opener(_SafeWebRedirectHandler())
            try:
                upstream = opener.open(req, timeout=30)
            except urllib.error.HTTPError as exc:
                upstream = exc
            status = int(getattr(upstream, "status", getattr(upstream, "code", 200)) or 200)
            if status >= 400:
                close_upstream()
                return _expired_file_response(request, "Sumber media tidak dapat diakses saat streaming unduhan.", 502)
            raw_ct = (upstream.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if raw_ct.startswith("text/") or raw_ct in ("application/json", "application/javascript", "application/xhtml+xml"):
                close_upstream()
                return _expired_file_response(request, "Sumber media mengembalikan respons bukan video.", 502)
            content_type = raw_ct if (raw_ct and raw_ct not in ("application/octet-stream", "binary/octet-stream")) else str(stream_item.get("content_type") or "video/mp4")
            disposition = _build_content_disposition(str(stream_item.get("filename") or "video.mp4"))
            response_headers = {
                "Content-Disposition": disposition,
                "Content-Type": content_type,
                "Accept-Ranges": upstream.headers.get("Accept-Ranges") or str(stream_item.get("accept_ranges") or "bytes"),
                "Cache-Control": "private, no-store, max-age=0",
                "X-Content-Type-Options": "nosniff",
                "Pragma": "no-cache",
                "Cross-Origin-Resource-Policy": "cross-origin",
                "X-Petik-Streamed": "1",
            }
            for key in ("Content-Length", "Content-Range"):
                val = upstream.headers.get(key)
                if val:
                    response_headers[key] = val

            def stream_chunks():
                sent_bytes = 0
                started_at = time.monotonic()
                try:
                    while True:
                        if sent_bytes >= DIRECT_STREAM_MAX_BYTES or (time.monotonic() - started_at) >= DIRECT_STREAM_MAX_SECONDS:
                            break
                        chunk = upstream.read(256 * 1024)
                        if not chunk:
                            break
                        remaining = DIRECT_STREAM_MAX_BYTES - sent_bytes
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        sent_bytes += len(chunk)
                        yield chunk
                finally:
                    close_upstream()

            bg_task = None
            try:
                from starlette.background import BackgroundTask
                bg_task = BackgroundTask(close_upstream)
            except Exception:
                bg_task = None
            if bg_task is not None:
                return StreamingResponse(stream_chunks(), status_code=status, headers=response_headers, media_type=None, background=bg_task)
            return StreamingResponse(stream_chunks(), status_code=status, headers=response_headers, media_type=None)
        except Exception as exc:
            close_upstream()
            _log_sanitized_error("stream-file", exc)
            return _expired_file_response(request, "Gagal mengalirkan berkas dari sumber media.", 502)

    if not item:
        return _expired_file_response(request, "Berkas sudah kedaluwarsa atau tautan tidak valid.", 404)
    path, filename, expiry = item
    if expiry <= time.time() or not path.is_file():
        with state_lock:
            active_files.pop(token, None)
        shutil.rmtree(path.parent, ignore_errors=True)
        return _expired_file_response(request, "Berkas sudah kedaluwarsa.", 410)
    suffix = path.suffix.lower()
    media_type = _FILE_MEDIA_TYPES.get(suffix, "application/octet-stream")
    # Explicit attachment header is important for cross-origin links on iOS:
    # the HTML download attribute may be ignored for a different origin, while
    # Content-Disposition remains the browser's authoritative download signal.
    disposition = _build_content_disposition(str(filename or path.name), path.name)
    return FileResponse(
        path,
        media_type=media_type,
        filename=None,
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "private, no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "Pragma": "no-cache",
            "Cross-Origin-Resource-Policy": "cross-origin",
        },
        content_disposition_type="attachment",
    )
