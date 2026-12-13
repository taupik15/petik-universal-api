"""Offline API contract tests. They do not claim live extraction success."""
from __future__ import annotations

import importlib
import sys
import types
import json
import pytest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import yt_dlp  # noqa: F401
except ModuleNotFoundError:
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = object
    sys.modules["yt_dlp"] = fake

api = importlib.import_module("app")
from fastapi.testclient import TestClient

client = TestClient(api.app)


@pytest.fixture(autouse=True)
def reset_youtube_transient_state():
    # Keep offline tests deterministic and avoid carrying a cooldown/cache
    # from one test into another. Live defaults remain configured in app.py.
    api.YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS = 0.0
    api.YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS = 0.0
    with api.YOUTUBE_RATE_LOCK:
        api.youtube_last_attempt_monotonic = 0.0
        api.youtube_cooldown_until_monotonic = 0.0
        api.youtube_429_count = 0
    with api.state_lock:
        api.YOUTUBE_INFO_CACHE.clear()
        api.youtube_client_cache.clear()
        api.rate_events.clear()
        api.preview_rate_events.clear()
    yield


def no_rate_limit(monkeypatch):
    monkeypatch.setattr(api, "_rate_limited", lambda _key: False)


def test_render_file_urls_use_the_current_service_host(monkeypatch):
    from starlette.requests import Request

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://petik-yt-api.onrender.com")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://petik-universal-api-masx.onrender.com")
    request = Request({
        "type": "http", "method": "GET", "scheme": "https", "path": "/",
        "query_string": b"", "headers": [(b"host", b"petik-yt-api.onrender.com")],
        "server": ("petik-yt-api.onrender.com", 443), "client": ("127.0.0.1", 12345),
    })
    assert api._base_url(request) == "https://petik-yt-api.onrender.com"


def test_health_endpoint_and_version(monkeypatch):
    response = client.get("/health")
    assert response.status_code == 200
    pub = response.json()
    assert pub["status"] == "healthy"
    assert pub["version"] == api.APP_VERSION
    limits = pub["downloadLimits"]
    assert limits["maxFileMB"] == api.MAX_FILE_MB
    assert limits["maxDurationSeconds"] == api.MAX_DURATION_SECONDS
    assert limits["maxConcurrentDownloads"] == api.MAX_CONCURRENT
    assert pub["mixedMediaAvailable"] is True
    assert isinstance(pub["ffmpegAvailable"], bool)
    assert pub["mediaOutputOptions"]["default"]["photoResolution"] == "max"
    assert "flac" in pub["mediaOutputOptions"]["audioFormats"]
    assert pub["maxGalleryVideoMB"] >= 1
    assert "youtubeWarpPool" not in pub and "runtime" not in pub and "memory" not in pub

    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    detail = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"})
    assert detail.status_code == 200
    full = detail.json()
    assert "javascriptRuntime" in full
    assert full["youtubePoTokenProvider"] == "bgutil-http"
    assert isinstance(full["youtubePoTokenProviderReady"], bool)
    policy = full["youtubeRequestPolicy"]
    assert policy["retries"] == 0
    assert policy["extractorRetries"] == 0
    assert policy["fragmentRetries"] == 0
    assert policy["concurrentFragments"] == 1


def test_root_advertises_all_expected_platforms():
    response = client.get("/")
    assert response.status_code == 200
    assert set(api.SERVICES).issubset(set(response.json()["cobalt"]["services"]))
    assert "snapchat" in api.SERVICES


def test_twelve_platforms_are_recognised():
    samples = {
        "https://www.youtube.com/watch?v=abc12345678": "youtube",
        "https://www.instagram.com/reel/ABC123/": "instagram",
        "https://www.facebook.com/watch/?v=123": "facebook",
        "https://www.tiktok.com/@user/video/123": "tiktok",
        "https://x.com/user/status/123": "twitter",
        "https://www.reddit.com/r/videos/comments/abc/title/": "reddit",
        "https://vimeo.com/123456": "vimeo",
        "https://www.pinterest.com/pin/123456/": "pinterest",
        "https://soundcloud.com/artist/track": "soundcloud",
        "https://t.me/sample_channel/123": "telegram",
        "https://www.threads.net/@sample/post/ABC123": "threads",
        "https://www.dailymotion.com/video/x123abc": "dailymotion",
        "https://www.linkedin.com/posts/example_123": "linkedin",
        "https://www.snapchat.com/spotlight/abc123": "snapchat",
    }
    for url, expected in samples.items():
        _, actual = api._normalise_and_validate(url)
        assert actual == expected


def test_short_domains_are_recognised():
    assert api._normalise_and_validate("https://youtu.be/abc12345678")[1] == "youtube"
    assert api._normalise_and_validate("https://pin.it/abc123")[1] == "pinterest"
    assert api._normalise_and_validate("https://threads.com/t/abc123")[1] == "threads"
    assert api._normalise_and_validate("https://t.me/s/sample_channel/123")[1] == "telegram"
    assert api._normalise_and_validate("https://redd.it/abc123")[1] == "reddit"


def test_private_telegram_links_are_rejected():
    try:
        api._normalise_and_validate("https://t.me/c/123456/987")
    except ValueError:
        pass
    else:
        raise AssertionError("Private Telegram /c/ links must be rejected")


def test_untrusted_hosts_are_rejected():
    for url in (
        "http://127.0.0.1/video",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/video.mp4",
        "http://192.168.1.5/video.mp4",
        "http://localhost/video",
        "https://internal.local/video",
        "https://example.com:8443/video",
        "javascript:alert(1)",
    ):
        try:
            api._normalise_and_validate(url)
        except ValueError:
            continue
        raise AssertionError(f"Unexpectedly accepted URL: {url}")
    assert api._normalise_and_validate("https://example.com/video")[1] == "web"


def test_inspect_returns_actual_format_choices(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "demo", "title": "Demo video", "uploader": "Demo channel", "duration": 84,
        "thumbnail": "https://img.example/thumb.jpg",
        "formats": [
            {"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "mp4a"},
            {"format_id": "22", "height": 720, "vcodec": "avc1", "acodec": "mp4a"},
            {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none"},
            {"format_id": "140", "vcodec": "none", "acodec": "mp4a"},
        ],
    })
    response = client.post("/api/inspect", json={"url": "https://vimeo.com/123456"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["title"] == "Demo video"
    assert body["previewUrl"] is None
    assert body["videoOptions"][0]["id"] == "max"
    assert {item["id"] for item in body["videoOptions"]} >= {"720", "1080", "360"}
    assert body["audioOptions"][0]["id"] == "extract"  # mode ekstraksi, bukan lampiran audio terpisah



def test_inspect_exposes_progressive_video_preview_url(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "demo", "title": "Demo video", "duration": 84,
        "thumbnail": "https://img.example/thumb.jpg",
        "formats": [
            {"format_id": "137", "height": 1080, "vcodec": "avc1", "acodec": "none", "ext": "mp4", "url": "https://cdn.example/video-only.mp4"},
            {"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "url": "https://cdn.example/progressive-360.mp4"},
            {"format_id": "22", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "url": "https://cdn.example/progressive-720.mp4"},
        ],
    })
    response = client.post("/api/inspect", json={"url": "https://vimeo.com/123456"})
    assert response.status_code == 200
    assert response.json()["previewUrl"] == "https://cdn.example/progressive-720.mp4"
    assert response.json()["previewDirectUrl"] == "https://cdn.example/progressive-720.mp4"


def test_preview_direct_url_is_disabled_when_server_auth_headers_are_required():
    info = {
        "formats": [{"url": "https://cdn.example/video.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}],
        "http_headers": {"Referer": "https://www.example.com/", "User-Agent": "server-agent"},
    }
    assert api._preview_direct_url(info, "instagram") is None


def test_youtube_preview_stays_on_range_proxy_even_with_public_progressive_url():
    info = {
        "formats": [{"url": "https://cdn.example/video.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}],
    }
    assert api._preview_direct_url(info, "youtube") is None


def test_social_preview_can_use_public_cdn_directly_when_no_auth_headers_are_needed():
    info = {
        "formats": [{"url": "https://cdn.example/video.mp4", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}],
        "http_headers": {"User-Agent": "yt-dlp"},
    }
    assert api._preview_direct_url(info, "instagram") == "https://cdn.example/video.mp4"


def test_inspect_supports_direct_social_video_url_without_formats(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "thread", "title": "Threads clip", "ext": "mp4",
        "url": "https://cdn.example/thread-video.mp4", "thumbnail": "https://img.example/thread.jpg",
    })
    response = client.post("/api/inspect", json={"url": "https://threads.net/@sample/post/ABC123"})
    assert response.status_code == 200
    body = response.json()
    assert body["videoOptions"]
    assert body["previewUrl"] == "https://cdn.example/thread-video.mp4"


def test_inspect_audio_only_media_disables_video(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "audio", "title": "Audio only", "formats": [
            {"acodec": "opus", "vcodec": "none"},
        ],
    })
    response = client.post("/api/inspect", json={"url": "https://vimeo.com/123456"})
    body = response.json()
    assert response.status_code == 200
    assert body["videoOptions"] == []
    assert body["audioOptions"]


def test_soundcloud_inspect_is_audio_only(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "track", "title": "Demo track", "formats": [{"acodec": "mp3", "vcodec": "none"}],
    })
    response = client.post("/api/inspect", json={"url": "https://soundcloud.com/artist/track"})
    body = response.json()
    assert response.status_code == 200
    assert body["videoOptions"] == []
    assert body["audioOptions"][0]["id"] == "best"


def test_inspect_rejects_bad_url(monkeypatch):
    no_rate_limit(monkeypatch)
    response = client.post("/api/inspect", json={"url": "http://127.0.0.1/private"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "error.api.link.unsupported"


def test_cobalt_compatible_tunnel_and_file_download(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    media = tmp_path / "demo.mp4"
    media.write_bytes(b"fake-video-data")

    def fake_download(url, mode, quality, **_kwargs):
        assert mode == "video"
        assert quality == "720"
        return media, "demo.mp4", {"title": "Demo", "id": "demo"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    response = client.post("/", json={"url": "https://vimeo.com/123456", "downloadMode": "auto", "videoQuality": "720"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "tunnel"
    assert body["service"] == "vimeo"
    token = body["url"].rsplit("/", 1)[-1]
    file_response = client.get(f"/api/file/{token}")
    assert file_response.status_code == 200
    assert file_response.content == b"fake-video-data"


def test_native_download_uses_selected_quality(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    media = tmp_path / "video.mp4"
    media.write_bytes(b"native-video")
    calls = []

    def fake_download(url, mode, quality, **_kwargs):
        calls.append((mode, quality))
        return media, "video.mp4", {"title": "Video"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    response = client.post("/api/download", json={
        "url": "https://vimeo.com/123456", "mode": "video", "quality": "1080"
    })
    assert response.status_code == 200
    assert response.json()["status"] == "tunnel"
    assert calls == [("video", "1080")]


def test_soundcloud_auto_mode_is_mp3(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    media = tmp_path / "track.mp3"
    media.write_bytes(b"fake-mp3-data")
    calls = []

    def fake_download(url, mode, quality, **_kwargs):
        calls.append((mode, quality))
        return media, "track.mp3", {"title": "Track", "id": "track"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    response = client.post("/", json={"url": "https://soundcloud.com/artist/track", "downloadMode": "auto"})
    assert response.status_code == 200
    assert calls == [("audio", "max")]
    assert response.json()["filename"].endswith(".mp3")


def test_telegram_and_threads_reach_extractor(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    media = tmp_path / "public.mp4"
    media.write_bytes(b"video")
    called = []

    def fake_download(url, mode, quality, **_kwargs):
        called.append(url)
        return media, "public.mp4", {"title": "Public", "id": "public"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    for url, service in (
        ("https://t.me/sample_channel/123", "telegram"),
        ("https://threads.net/@sample/post/ABC123", "threads"),
    ):
        result = client.post("/", json={"url": url, "downloadMode": "auto"})
        assert result.status_code == 200
        assert result.json()["service"] == service
    assert len(called) == 2


def test_download_options_preserve_original_audio_by_default(monkeypatch, tmp_path):
    captured = {}

    class FakeYDL:
        def __init__(self, options): captured.update(options)
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def extract_info(self, _url, download=True):
            assert download is True
            out = Path(captured["outtmpl"].replace("%(id)s.%(ext)s", "track.mp3"))
            out.write_bytes(b"fake-mp3-data")
            return {"id": "track", "title": "Track", "duration": 90}

    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    path, filename, _info = api._download_media("https://soundcloud.com/a/b", "audio", "best")
    assert path.suffix == ".mp3"
    assert filename == "Track.mp3"
    assert captured["format"] == "bestaudio/best"
    assert captured["postprocessors"] == []
    assert callable(captured["match_filter"])
    assert captured["match_filter"]({"duration": api.MAX_DURATION_SECONDS + 1}, incomplete=False)
    assert captured["match_filter"]({"duration": 10}, incomplete=False) is None


def test_download_options_respect_quality_limit(monkeypatch, tmp_path):
    captured = {}

    class FakeYDL:
        def __init__(self, options): captured.update(options)
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def extract_info(self, _url, download=True):
            out = Path(captured["outtmpl"].replace("%(id)s.%(ext)s", "video.mp4"))
            out.write_bytes(b"fake-video-data")
            return {"id": "video", "title": "Video", "duration": 90}

    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(api, "_transcode_media_file", lambda path, *_args, **_kwargs: path)
    path, filename, _info = api._download_media("https://vimeo.com/123456", "video", "720")
    assert path.suffix == ".mp4"
    assert filename == "Video.mp4"
    assert "height<=720" in captured["format"]
    assert captured["postprocessors"] == []


def test_preview_endpoint_forwards_range_and_streams_bytes(monkeypatch):
    from io import BytesIO

    class Headers(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    class FakeUpstream(BytesIO):
        status = 206
        headers = Headers({
            "Content-Type": "video/mp4", "Content-Length": "4",
            "Content-Range": "bytes 0-3/10", "Accept-Ranges": "bytes",
        })

    captured = {}
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_preview_source", lambda _url: ("https://cdn.example/video.mp4", {}))
    monkeypatch.setattr(api, "_assert_public_host_dns", lambda _url: None)
    class FakeOpener:
        def open(self, request, timeout=30):
            captured["range"] = request.headers.get("Range")
            return FakeUpstream(b"test")
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *a, **k: FakeOpener())

    response = client.get(
        "/api/preview",
        params={"url": "https://www.instagram.com/reel/ABC123/"},
        headers={"Range": "bytes=0-3"},
    )
    assert response.status_code == 206
    assert response.content == b"test"
    assert response.headers["content-range"] == "bytes 0-3/10"
    assert captured["range"] == "bytes=0-3"


def test_preview_url_accepts_instagram_style_formats_without_codec_info():
    info = {"formats": [
        {"url": "https://cdn.example/ig.mp4", "ext": "mp4", "height": 1280, "vcodec": None, "acodec": None, "protocol": "https"},
        {"url": "https://cdn.example/dash-video.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "protocol": "https"},
    ]}
    assert api._preview_url(info, "instagram") == "https://cdn.example/ig.mp4"


def test_preview_not_blocked_by_busy_download_slot_or_download_rate_limit(monkeypatch):
    from io import BytesIO

    class FakeUpstream(BytesIO):
        status = 200
        headers = {"Content-Type": "video/mp4"}

    class FakeOpener:
        def open(self, *a, **k):
            return FakeUpstream(b"ok")

    monkeypatch.setattr(api, "_preview_source", lambda _url: ("https://cdn.example/v.mp4", {}))
    monkeypatch.setattr(api, "_assert_public_host_dns", lambda _url: None)
    monkeypatch.setattr(api.urllib.request, "build_opener", lambda *a, **k: FakeOpener())
    assert api.download_slots.acquire(blocking=False)  # unduhan sedang jalan
    try:
        for _ in range(25):  # lebih banyak dari RATE_LIMIT_COUNT unduhan
            r = client.get("/api/preview", params={"url": "https://www.instagram.com/reel/ABC123/"})
            assert r.status_code == 200
    finally:
        api.download_slots.release()


def test_health_reports_ytdlp_version(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    body = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert body["ytdlpVersion"] and body["ytdlpVersion"] != ""


def sample_photo_items():
    return [
        {"id": 1, "url": "https://cdn.example/photo-1.jpg", "thumbnail": "https://cdn.example/photo-1.jpg", "extension": "jpg", "filename": "photo-1.jpg", "label": "Foto 1", "kind": "image"},
        {"id": 2, "url": "https://cdn.example/photo-2.webp", "thumbnail": "https://cdn.example/photo-2.webp", "extension": "webp", "filename": "photo-2.webp", "label": "Foto 2", "kind": "image"},
    ]




def mixed_photo_manifest():
    return [
        {"id": 1, "sourceIndex": 1, "type": "photo", "kind": "image", "url": "https://scontent.cdninstagram.com/photo-1.jpg", "thumbnail": "https://scontent.cdninstagram.com/photo-1.jpg", "extension": "jpg"},
        {"id": 2, "sourceIndex": 2, "type": "photo", "kind": "image", "url": "https://scontent.cdninstagram.com/photo-2.webp", "thumbnail": "https://scontent.cdninstagram.com/photo-2.webp", "extension": "webp"},
    ]

def test_gallery_url_parser_filters_non_images_and_duplicates():
    output = "\n".join([
        "https://cdn.example/a.jpg?token=one",
        "https://cdn.example/a.jpg?token=one",
        "https://cdn.example/video.mp4",
        "http://cdn.example/not-secure.jpg",
        "https://cdn.example/b.webp",
    ])
    items = api._parse_gallery_urls(output)
    assert [item["extension"] for item in items] == ["jpg", "webp"]
    assert [item["id"] for item in items] == [1, 5]


def test_inspect_returns_photo_gallery_when_video_extractor_fails(monkeypatch):
    no_rate_limit(monkeypatch)
    def unavailable(_url):
        raise RuntimeError("Unsupported URL")
    monkeypatch.setattr(api, "_extract_info", unavailable)
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: mixed_photo_manifest())
    response = client.post("/api/inspect", json={"url": "https://www.instagram.com/p/ABC123/"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["videoOptions"] == []
    assert body["audioOptions"] == []
    assert len(body["photoItems"]) == 2
    assert body["mediaCounts"]["videos"] == 0
    assert body["galleryAvailable"] is True


def test_inspect_combines_video_and_photo_gallery(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "mixed", "title": "Mixed post", "formats": [
            {"format_id": "18", "height": 360, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "url": "https://cdn.example/video.mp4"}
        ]
    })
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: mixed_photo_manifest())
    response = client.post("/api/inspect", json={"url": "https://www.instagram.com/p/ABC123/"})
    assert response.status_code == 200
    body = response.json()
    assert body["videoOptions"] == []  # video ikut Carousel karena postingan berisi beberapa media
    assert len(body["photoItems"]) == 2


def test_gallery_mode_video_skips_standalone_audio(tmp_path):
    photo = tmp_path / "foto-001.jpg"
    video = tmp_path / "video-001.mp4"
    audio = tmp_path / "audio-001.m4a"
    for path in (photo, video, audio):
        path.write_bytes(b"sample")
    files, failures = api._apply_gallery_mode([photo, video, audio], "video")
    assert [path.name for path in files] == ["foto-001.jpg", "video-001.mp4"]
    assert not audio.exists()
    assert failures == []


def test_gallery_mode_audio_skips_photos_and_extracts_video(monkeypatch, tmp_path):
    photo = tmp_path / "foto-001.jpg"
    video = tmp_path / "video-001.mp4"
    audio = tmp_path / "audio-001.m4a"
    for path in (photo, video, audio):
        path.write_bytes(b"sample")
    def fake_extract(path):
        output = path.with_name(path.stem + "-audio.m4a")
        output.write_bytes(b"audio")
        path.unlink()
        return output
    monkeypatch.setattr(api, "_extract_audio_from_video_file", fake_extract)
    files, failures = api._apply_gallery_mode([photo, video, audio], "audio")
    assert [path.name for path in files] == ["video-001-audio.m4a", "audio-001.m4a"]
    assert not photo.exists()
    assert not video.exists()
    assert failures == []


def test_gallery_mode_audio_reports_video_without_audio(monkeypatch, tmp_path):
    video = tmp_path / "video-001.mp4"
    video.write_bytes(b"sample")
    def fake_extract(path):
        raise RuntimeError("Video ini tidak memiliki trek audio yang dapat diekstrak.")
    monkeypatch.setattr(api, "_extract_audio_from_video_file", fake_extract)
    files, failures = api._apply_gallery_mode([video], "audio")
    assert files == []
    assert failures and "tidak memiliki trek audio" in failures[0]["message"]


def test_inspect_multiple_standalone_audio_items_exposes_audio_mode(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {"id": "audio-list", "title": "Audio list"})
    monkeypatch.setattr(api, "_gallery_media_for_post", lambda _url, _platform, _info: [
        {"id": 1, "type": "audio", "kind": "audio", "url": "https://cdn.example/one.m4a"},
        {"id": 2, "type": "audio", "kind": "audio", "url": "https://cdn.example/two.mp3"},
    ])
    body = api._inspect_payload("https://soundcloud.com/demo/sets/audio", "soundcloud")
    assert body["mediaCounts"]["audios"] == 2
    assert body["audioOptions"][0]["id"] == "original"


def test_gallery_download_audio_mode_extracts_videos_and_keeps_audio_items(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "_threads_list_media", lambda _url: [
        {"id": 1, "type": "photo", "url": "https://cdn.example/photo.jpg"},
        {"id": 2, "type": "video", "url": "https://cdn.example/video.mp4"},
        {"id": 3, "type": "audio", "url": "https://cdn.example/audio.m4a"},
    ])
    def fake_download(_url, _platform, _items, _indices, settings=None):
        folder = tmp_path / "audio-mode-job"
        folder.mkdir(exist_ok=True)
        photo, video, audio = folder / "foto-001.jpg", folder / "video-002.mp4", folder / "audio-003.m4a"
        for path in (photo, video, audio):
            path.write_bytes(b"sample")
        return folder, [photo, video, audio], []
    def fake_extract(path):
        output = path.with_name(path.stem + "-audio.m4a")
        output.write_bytes(b"extracted-audio")
        path.unlink()
        return output
    monkeypatch.setattr(api, "_download_meta_media_items", fake_download)
    monkeypatch.setattr(api, "_extract_audio_from_video_file", fake_extract)
    monkeypatch.setattr(api, "_apply_gallery_settings", lambda files, _payload: (files, []))
    response = client.post("/api/gallery/download", json={
        "url": "https://www.threads.com/@demo/post/VIDEO123", "indices": [1, 2, 3], "mode": "audio",
        "audioFormat": "original", "audioQuality": "best",
    })
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "audio"
    assert body["count"] == 2
    assert all("audio" in item["filename"].lower() or item["filename"].endswith(".m4a") for item in body["files"])


def test_gallery_download_zip_endpoint(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    def fake_gallery(_url, indices):
        assert indices == [1, 2]
        folder = tmp_path / "gallery-job"
        folder.mkdir()
        first, second = folder / "001.jpg", folder / "002.webp"
        first.write_bytes(b"first-photo")
        second.write_bytes(b"second-photo")
        return folder, [first, second]
    manifest = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://i.redd.it/one.jpg"},
        {"id": 2, "sourceIndex": 2, "type": "photo", "url": "https://i.redd.it/two.webp"},
    ]
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: manifest)
    monkeypatch.setattr(api, "_download_gallery_files", fake_gallery)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.reddit.com/r/videos/comments/abc/title/", "indices": [1, 2], "zip": True
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "tunnel"
    assert body["filename"] == "petik-media.zip"
    file_response = client.get(body["url"])
    assert file_response.status_code == 200
    assert file_response.headers["content-type"] == "application/zip"
    import io, zipfile
    with zipfile.ZipFile(io.BytesIO(file_response.content)) as archive:
        assert archive.namelist() == ["foto-001.jpg", "foto-002.webp"]

def test_mixed_media_zip_uses_source_indices_and_contains_photo_and_video(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    manifest = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://i.redd.it/one.jpg"},
        {"id": 2, "sourceIndex": 3, "type": "video", "url": "https://v.redd.it/two.mp4"},
        {"id": 3, "sourceIndex": 4, "type": "photo", "url": "https://i.redd.it/three.webp"},
    ]
    captured = {}
    def fake_download(_url, indices):
        captured["indices"] = indices
        folder = tmp_path / "mixed-gallery-job"
        folder.mkdir()
        video = folder / "003.mp4"
        photo = folder / "004.webp"
        video.write_bytes(b"video-fixture")
        photo.write_bytes(b"photo-fixture")
        return folder, [video, photo]
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: manifest)
    monkeypatch.setattr(api, "_download_gallery_files", fake_download)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.reddit.com/r/videos/comments/abc/title/", "indices": [2, 3], "zip": True
    })
    assert response.status_code == 200
    assert captured["indices"] == [3, 4]
    body = response.json()
    assert body["count"] == 2
    file_response = client.get(body["url"])
    import io, zipfile
    with zipfile.ZipFile(io.BytesIO(file_response.content)) as archive:
        assert archive.namelist() == ["video-001.mp4", "foto-002.webp"]


def test_gallery_download_failures_match_missing_source_numbers(tmp_path):
    items = [
        {"id": 1, "sourceIndex": 1, "type": "photo"},
        {"id": 2, "sourceIndex": 3, "type": "video"},
        {"id": 3, "sourceIndex": 4, "type": "photo"},
    ]
    downloaded = tmp_path / "001.jpg"
    downloaded.write_bytes(b"photo")
    failures = api._gallery_download_failures(items, [1, 2, 3], [1, 3, 4], [downloaded])
    assert failures == [
        {"id": 2, "type": "video", "message": "Extractor tidak mengembalikan berkas untuk item ini."},
        {"id": 3, "type": "photo", "message": "Extractor tidak mengembalikan berkas untuk item ini."},
    ]


def test_generic_gallery_endpoint_reports_partial_extractor_result(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    manifest = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://i.redd.it/one.jpg"},
        {"id": 2, "sourceIndex": 3, "type": "video", "url": "https://v.redd.it/two.mp4"},
    ]
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: manifest)

    def fake_download(_url, indices):
        assert indices == [1, 3]
        folder = tmp_path / "partial-gallery-job"
        folder.mkdir()
        photo = folder / "001.jpg"
        photo.write_bytes(b"photo")
        return folder, [photo]

    monkeypatch.setattr(api, "_download_gallery_files", fake_download)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.reddit.com/r/videos/comments/abc/title/", "indices": [1, 2], "zip": False
    })
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["failedCount"] == 1
    assert body["failures"][0]["id"] == 2
    assert body["failures"][0]["type"] == "video"


def test_gallery_download_individual_files_endpoint(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://petik-universal-api-masx.onrender.com")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://petik-universal-api-i3u5.onrender.com")
    def fake_gallery(_url, _indices):
        folder = tmp_path / "gallery-job-individual"
        folder.mkdir()
        first, second = folder / "001.jpg", folder / "002.webp"
        first.write_bytes(b"first-photo")
        second.write_bytes(b"second-photo")
        return folder, [first, second]
    manifest = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://i.redd.it/one.jpg"},
        {"id": 2, "sourceIndex": 2, "type": "photo", "url": "https://i.redd.it/two.webp"},
    ]
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: manifest)
    monkeypatch.setattr(api, "_download_gallery_files", fake_gallery)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.reddit.com/r/videos/comments/abc/title/", "indices": [1, 2], "zip": False
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["count"] == 2
    for item in body["files"]:
        assert item["url"].startswith("https://petik-universal-api-masx.onrender.com/api/file/")
        file_response = client.get(item["url"])
        assert file_response.status_code == 200

def test_gallery_download_rejects_invalid_indices(monkeypatch):
    no_rate_limit(monkeypatch)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.instagram.com/p/ABC123/", "indices": [0, 999], "zip": True
    })
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "error.api.gallery.selection"


def test_gallery_download_command_uses_only_requested_indices(monkeypatch, tmp_path):
    captured = {}
    def fake_run(command, **kwargs):
        captured["command"] = command
        folder = Path(command[command.index("--directory") + 1])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "002.jpg").write_bytes(b"photo-two")
        (folder / "005.webp").write_bytes(b"photo-five")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(api, "_gallery_command", lambda: "/usr/bin/gallery-dl")
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    folder, files = api._download_gallery_files("https://www.instagram.com/p/ABC123/", [2, 5])
    assert len(files) == 2
    command = captured["command"]
    assert command[command.index("--range") + 1] == f"1-{api.MAX_GALLERY_SOURCE_ITEMS}"
    assert command[command.index("--filter") + 1] == "num in (2,5)"
    assert "--no-skip" in command
    assert "--filesize-max" in command
    assert command[-1] == "https://www.instagram.com/p/ABC123/"
    import shutil as _shutil
    _shutil.rmtree(folder, ignore_errors=True)


def test_inspect_does_not_mislabel_direct_jpg_as_video(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "photo", "title": "A photo", "ext": "jpg",
        "url": "https://cdn.example/photo.jpg"
    })
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: mixed_photo_manifest())
    response = client.post("/api/inspect", json={"url": "https://www.instagram.com/p/ABC123/"})
    assert response.status_code == 200
    body = response.json()
    assert body["videoOptions"] == []
    assert body["audioOptions"] == []
    assert len(body["photoItems"]) == 2


def test_gallery_url_parser_reads_image_format_from_query_and_keeps_source_ids():
    output = "\n".join([
        "https://cdn.example/item-one?token=abc&format=jpeg",
        "https://cdn.example/clip.mp4?token=abc",
        "https://cdn.example/item-two?fm=webp&sig=xyz",
        "https://cdn.example/item-three?mime_type=image%2Fpng&sig=xyz",
    ])
    items = api._parse_gallery_urls(output)
    assert [item["id"] for item in items] == [1, 3, 4]
    assert [item["extension"] for item in items] == ["jpeg", "webp", "png"]


def test_gallery_download_accepts_source_index_above_visible_photo_limit(monkeypatch, tmp_path):
    captured = {}
    def fake_run(command, **kwargs):
        captured["command"] = command
        folder = Path(command[command.index("--directory") + 1])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "025.jpg").write_bytes(b"photo-25")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(api, "_gallery_command", lambda: "/usr/bin/gallery-dl")
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    folder, files = api._download_gallery_files("https://www.instagram.com/p/ABC123/", [25])
    assert len(files) == 1
    assert captured["command"][captured["command"].index("--filter") + 1] == "num in (25)"
    import shutil as _shutil
    _shutil.rmtree(folder, ignore_errors=True)


def _threads_fixture_html():
    return '''<html><head><meta property="og:url" content="https://www.threads.com/@demo/post/THREAD123"></head>
    <body><script type="application/json" data-sjs>
    {"data":{"post":{"code":"THREAD123","media_type":8,"carousel_media":[
      {"media_type":1,"image_versions2":{"candidates":[
        {"url":"https://scontent.cdninstagram.com/small.jpg","width":320,"height":320},
        {"url":"https://scontent.cdninstagram.com/large.jpg?format=jpg","width":1080,"height":1080}]}},
      {"media_type":2,"video_versions":[{"url":"https://video.cdninstagram.com/clip.mp4"}],
       "image_versions2":{"candidates":[{"url":"https://scontent.cdninstagram.com/poster.jpg","width":640,"height":640}]}},
      {"media_type":1,"image_versions2":{"candidates":[{"url":"https://scontent.cdninstagram.com/second.webp?fm=webp","width":900,"height":1200}]}}
    ]}}}
    </script></body></html>'''


def test_threads_share_link_resolves_canonical_post_shortcode():
    html = _threads_fixture_html()
    assert api._threads_page_shortcode("https://www.threads.com/share/SHARE123", html) == "THREAD123"


def test_threads_photo_parser_returns_only_real_images_and_best_variant():
    items = api._threads_photo_items("https://www.threads.com/share/SHARE123", _threads_fixture_html())
    assert len(items) == 2
    assert items[0]["url"] == "https://scontent.cdninstagram.com/large.jpg?format=jpg"
    assert items[1]["url"] == "https://scontent.cdninstagram.com/second.webp?fm=webp"
    assert [item["id"] for item in items] == [1, 2]


def test_threads_mixed_parser_preserves_photo_video_order_and_direct_urls():
    items = api._threads_media_items("https://www.threads.com/share/SHARE123", _threads_fixture_html())
    assert [item["type"] for item in items] == ["photo", "video", "photo"]
    assert [item["id"] for item in items] == [1, 2, 3]
    assert items[1]["url"] == "https://video.cdninstagram.com/clip.mp4"
    assert items[1]["thumbnail"] == "https://scontent.cdninstagram.com/poster.jpg"
    assert items[1]["directUrl"] == items[1]["url"]
    assert [item["mediaIndex"] for item in api._media_photo_alias(items)] == [1, 3]



# v1.23.0 Threads share redirect and mixed carousel regression coverage.
def _threads_seven_item_share_fixture(video_first=True):
    import json
    entries = [
        {"media_type": 2, "video_versions": [{"url": "https://video.cdninstagram.com/first.mp4", "width": 1080, "height": 1920}]}
    ] if video_first else []
    photos = [
        {"media_type": 1, "image_versions2": {"candidates": [
            {"url": f"https://scontent.cdninstagram.com/photo-{index}.jpg", "width": 1080, "height": 1350}
        ]}}
        for index in range(1, 7)
    ]
    entries.extend(photos)
    if not video_first:
        entries.append({"media_type": 2, "video_versions": [{"url": "https://video.cdninstagram.com/last.mp4", "width": 1080, "height": 1920}]})
    post = {"code": "REALPOST123", "media_type": 8, "carousel_media": entries}
    avatar = "https://scontent.cdninstagram.com/v/t51.2885-19/profile-avatar.jpg"
    return (
        '<html><head>'
        f'<meta property="og:image" content="{avatar}">'
        '</head><body><script type="application/json" data-sjs>'
        + json.dumps({"data": {"post": post}})
        + '</script></body></html>'
    )


def test_threads_share_uses_final_redirect_url_when_og_url_is_missing():
    share = "https://www.threads.com/share/_uTw4S7yB"
    final = "https://www.threads.com/@demo/post/REALPOST123"
    html = _threads_seven_item_share_fixture(video_first=True)
    assert api._threads_page_shortcode(share, html, final_url=final) == "REALPOST123"
    items = api._threads_media_items(share, html, final_url=final)
    assert len(items) == 7
    assert [item["type"] for item in items] == ["video"] + ["photo"] * 6
    assert [item["sourceIndex"] for item in items] == list(range(1, 8))
    assert items[0]["url"].endswith("first.mp4")
    assert all("profile-avatar" not in item["url"] for item in items)




def test_threads_inspect_exposes_full_seven_item_mixed_carousel(monkeypatch):
    no_rate_limit(monkeypatch)
    share = "https://www.threads.com/share/_uTw4S7yB"
    final = "https://www.threads.com/@demo/post/REALPOST123"
    monkeypatch.setattr(api, "_extract_info", lambda _url: (_ for _ in ()).throw(RuntimeError("fixture: no standalone info")))
    monkeypatch.setattr(api, "_fetch_threads_page_with_url", lambda _url: (_threads_seven_item_share_fixture(True), final))
    response = client.post("/api/inspect", json={"url": share})
    assert response.status_code == 200
    body = response.json()
    assert body["galleryAvailable"] is True
    assert body["mediaCounts"] == {"total": 7, "photos": 6, "videos": 1, "audios": 0}
    assert [item["type"] for item in body["mediaItems"]] == ["video"] + ["photo"] * 6
    assert body["previewUrl"] is None


def test_threads_mixed_carousel_hides_duplicate_standalone_video_save_options(monkeypatch):
    no_rate_limit(monkeypatch)
    share = "https://www.threads.com/share/_uTw4S7yB"
    final = "https://www.threads.com/@demo/post/REALPOST123"
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "REALPOST123", "title": "Mixed Threads post", "thumbnail": "https://scontent.cdninstagram.com/preview.jpg",
        "formats": [{"format_id": "720", "height": 720, "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "url": "https://video.cdninstagram.com/first.mp4"}],
    })
    monkeypatch.setattr(api, "_fetch_threads_page_with_url", lambda _url: (_threads_seven_item_share_fixture(True), final))
    response = client.post("/api/inspect", json={"url": share})
    assert response.status_code == 200
    body = response.json()
    assert body["previewUrl"] == "https://video.cdninstagram.com/first.mp4"
    assert body["videoOptions"] == []
    assert body["mediaCounts"] == {"total": 7, "photos": 6, "videos": 1, "audios": 0}

def test_threads_root_video_is_combined_with_carousel_photo_slides():
    import json
    post = {
        "code": "ROOTVIDEO123", "media_type": 8,
        "video_versions": [{"url": "https://video.cdninstagram.com/post-level-first.mp4", "width": 1080, "height": 1920}],
        "carousel_media": [
            {"media_type": 1, "image_versions2": {"candidates": [{"url": f"https://scontent.cdninstagram.com/root-photo-{i}.jpg", "width": 1000, "height": 1200}]}}
            for i in range(1, 7)
        ],
    }
    html = '<script type="application/json">' + json.dumps({"post": post}) + '</script>'
    items = api._threads_media_items("https://www.threads.com/@demo/post/ROOTVIDEO123", html)
    assert len(items) == 7
    assert [item["type"] for item in items] == ["video"] + ["photo"] * 6
    assert items[0]["url"].endswith("post-level-first.mp4")

def test_threads_share_preserves_photo_video_order_when_video_is_last():
    share = "https://www.threads.com/share/_uTw4S7yB"
    final = "https://www.threads.com/@demo/post/REALPOST123"
    items = api._threads_media_items(share, _threads_seven_item_share_fixture(video_first=False), final_url=final)
    assert len(items) == 7
    assert [item["type"] for item in items] == ["photo"] * 6 + ["video"]
    assert items[-1]["url"].endswith("last.mp4")


def test_threads_exact_target_post_selected_from_multiple_embedded_posts():
    import json
    unrelated = {"code": "UNRELATED", "media_type": 2, "video_versions": [{"url": "https://video.cdninstagram.com/unrelated.mp4"}]}
    target = {"code": "REALPOST123", "media_type": 8, "carousel_media": [
        {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/target.jpg", "width": 1000, "height": 1000}]}}
    ]}
    html = '<script type="application/json">' + json.dumps({"posts": [unrelated, target]}) + '</script>'
    items = api._threads_media_items(
        "https://www.threads.com/share/BAa5lBMpab", html,
        final_url="https://www.threads.com/@demo/post/REALPOST123",
    )
    assert len(items) == 1
    assert items[0]["url"].endswith("target.jpg")


def test_threads_does_not_use_avatar_fallback_when_target_is_ambiguous():
    import json
    avatar = "https://scontent.cdninstagram.com/v/t51.2885-19/profile-avatar.jpg"
    unrelated = {"code": "UNRELATED", "media_type": 2, "video_versions": [{"url": "https://video.cdninstagram.com/unrelated.mp4"}]}
    html = (
        f'<meta property="og:image" content="{avatar}">'
        '<script data-sjs type="application/json">' + json.dumps({"posts": [unrelated, {"code": "OTHER", "image_versions2": {"candidates": [{"url": avatar}]}}]}) + '</script>'
    )
    items = api._threads_media_items("https://www.threads.com/share/UNKNOWN", html)
    assert items == []



def test_threads_profile_avatar_in_selected_post_is_not_counted_as_a_slide():
    import json
    post = {"code": "AVATARTEST", "media_type": 8, "carousel_media": [
        {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/v/t51.2885-19/avatar.jpg", "width": 320, "height": 320}]}},
        {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/real-post-photo.jpg", "width": 1080, "height": 1350}]}},
    ]}
    html = '<script type="application/json">' + json.dumps({"post": post}) + '</script>'
    items = api._threads_media_items("https://www.threads.com/@demo/post/AVATARTEST", html)
    assert len(items) == 1
    assert items[0]["url"].endswith("real-post-photo.jpg")

def test_threads_open_graph_fallback_rejects_profile_avatar_url():
    avatar = "https://scontent.cdninstagram.com/v/t51.2885-19/profile-avatar.jpg"
    html = f'<meta property="og:image" content="{avatar}">'
    assert api._threads_media_items("https://www.threads.com/share/UNKNOWN", html) == []


def test_threads_graphql_sidecar_mixed_media_shape_is_supported():
    import json
    post = {
        "shortcode": "SIDE123",
        "edge_sidecar_to_children": {"edges": [
            {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/side-photo.jpg"}},
            {"node": {"is_video": True, "video_url": "https://video.cdninstagram.com/side-video.mp4"}},
        ]},
    }
    html = '<script type="application/json">' + json.dumps({"data": post}) + '</script>'
    items = api._threads_media_items("https://www.threads.com/@demo/post/SIDE123", html)
    assert [item["type"] for item in items] == ["photo", "video"]


def test_threads_fetch_returns_final_redirect_url(monkeypatch):
    import httpx
    original_client = httpx.Client
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.path == "/share/SHORT123":
            return httpx.Response(302, headers={"Location": "/@demo/post/FINAL123"})
        return httpx.Response(200, text="<html>ok</html>")

    def client_factory(**kwargs):
        return original_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(api.httpx, "Client", client_factory)
    html, final_url = api._fetch_threads_page_with_url("https://www.threads.com/share/SHORT123")
    assert "ok" in html
    assert final_url == "https://www.threads.com/@demo/post/FINAL123"
    assert len(calls) == 2

def test_threads_gallery_requires_safe_cdn_hosts():
    assert api._safe_threads_media_url("https://scontent.cdninstagram.com/photo.jpg")
    assert api._safe_threads_media_url("https://video.fna.fbcdn.net/photo.jpg")
    assert not api._safe_threads_media_url("https://example.com/photo.jpg")
    assert not api._safe_threads_media_url("http://scontent.cdninstagram.com/photo.jpg")
    assert not api._safe_threads_media_url("https://127.0.0.1/private.jpg")


def test_threads_inspect_returns_photo_items_without_ytdlp(monkeypatch):
    no_rate_limit(monkeypatch)
    def unavailable(_url):
        raise RuntimeError("Unsupported URL")
    monkeypatch.setattr(api, "_extract_info", unavailable)
    monkeypatch.setattr(api, "_fetch_threads_page_with_url", lambda _url: (_threads_fixture_html(), "https://www.threads.com/@demo/post/THREAD123"))
    response = client.post("/api/inspect", json={"url": "https://www.threads.com/share/SHARE123"})
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "threads"
    assert len(body["photoItems"]) == 2
    assert [item["type"] for item in body["mediaItems"]] == ["photo", "video", "photo"]
    assert body["mediaCounts"] == {"total": 3, "photos": 2, "videos": 1, "audios": 0}
    assert body["galleryAvailable"] is True


def test_threads_gallery_download_routes_to_public_page_resolver(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    mixed = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://scontent.cdninstagram.com/a.jpg", "extension": "jpg"},
        {"id": 2, "sourceIndex": 2, "type": "video", "url": "https://video.cdninstagram.com/b.mp4", "extension": "mp4"},
    ]
    def fake_download(_url, platform, items, indices, **_kwargs):
        assert platform == "threads"
        assert [item["type"] for item in items] == ["photo", "video"]
        assert indices == [1, 2]
        folder = tmp_path / "threads-gallery-job"
        folder.mkdir()
        photo, video = folder / "foto-001.jpg", folder / "video-002.mp4"
        photo.write_bytes(b"thread-photo")
        video.write_bytes(b"\x00\x00\x00\x18ftypisom-thread-video")
        return folder, [photo, video], []
    monkeypatch.setattr(api, "_threads_list_media", lambda _url: mixed)
    monkeypatch.setattr(api, "_download_meta_media_items", fake_download)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.threads.com/share/SHARE123", "indices": [1, 2], "zip": False
    })
    assert response.status_code == 200
    assert response.json()["service"] == "threads"
    assert response.json()["count"] == 2
    assert [item["filename"].split(".")[-1] for item in response.json()["files"]] == ["jpg", "mp4"]


def test_dailymotion_and_linkedin_are_recognised():
    assert api._normalise_and_validate("https://www.dailymotion.com/video/x123abc")[1] == "dailymotion"
    assert api._normalise_and_validate("https://dai.ly/x123abc")[1] == "dailymotion"


def test_dailymotion_format_selector_prefers_muxed_streams():
    assert api._download_format_selector("dailymotion", "video", "max") == "best/bestvideo+bestaudio"
    assert api._download_format_selector("dailymotion", "video", "720") == "best[height<=720]/bestvideo[height<=720]+bestaudio/best[height<=720]"
    assert api._download_format_selector("dailymotion", "audio", "best") == "bestaudio/best"


def test_other_platform_format_selector_keeps_existing_behavior():
    assert api._download_format_selector("instagram", "video", "max") == "bestvideo+bestaudio/best"
    assert api._download_format_selector("instagram", "video", "720") == "bestvideo[height<=720]+bestaudio/best[height<=720]"
    assert api._normalise_and_validate("https://www.linkedin.com/posts/example_123")[1] == "linkedin"



def test_instagram_public_graphql_normalizes_mixed_photo_video_carousel():
    payload = {
        "edge_sidecar_to_children": {"edges": [
            {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/a.jpg"}},
            {"node": {"is_video": True, "video_url": "https://video.cdninstagram.com/b.mp4", "display_url": "https://scontent.cdninstagram.com/poster.jpg"}},
            {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/c.jpg"}},
        ]}
    }
    items = api._instagram_media_items(payload)
    assert [item["type"] for item in items] == ["photo", "video", "photo"]
    assert [item["url"] for item in items] == [
        "https://scontent.cdninstagram.com/a.jpg",
        "https://video.cdninstagram.com/b.mp4",
        "https://scontent.cdninstagram.com/c.jpg",
    ]
    assert [item["id"] for item in items] == [1, 2, 3]
    photos = api._instagram_photo_items(payload)
    assert [item["id"] for item in photos] == [1, 2]
    assert [item["mediaIndex"] for item in photos] == [1, 3]


def test_instagram_public_fallback_uses_anonymous_graphql_session(monkeypatch):
    payload = {"data": {"xdt_shortcode_media": {
        "edge_sidecar_to_children": {"edges": [
            {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/a.jpg"}},
            {"node": {"is_video": False, "display_url": "https://scontent.cdninstagram.com/b.jpg"}},
        ]}
    }}}
    class FakeResponse:
        status_code = 200
        url = "https://www.instagram.com/"
        text = '<script id="__eqmc">{"l":"anon-lsd"}</script>'
        def __init__(self, data=None): self._data = data
        def json(self): return self._data
    class FakeSession:
        def __init__(self, **kwargs): self.cookies = {"csrftoken": "anonymous"}; self.calls = []; self.kwargs = kwargs
        def get(self, url, **kwargs):
            self.calls.append(("GET", url, kwargs))
            if "get_ruling_for_content" in url: return FakeResponse({"status": "ok"})
            return FakeResponse()
        def post(self, url, **kwargs):
            self.calls.append(("POST", url, kwargs))
            return FakeResponse(payload)
        def close(self): pass
    class FakeCurl:
        last_session = None
        @classmethod
        def Session(cls, **kwargs):
            cls.last_session = FakeSession(**kwargs)
            return cls.last_session
    monkeypatch.setattr(api, "curl_requests", FakeCurl)
    monkeypatch.setattr(api, "HAS_CURL_CFFI", True)
    items = api._instagram_public_gallery("https://www.instagram.com/p/ABC123/")
    assert len(items) == 2
    assert len(FakeCurl.last_session.calls) == 4
    assert FakeCurl.last_session.kwargs == {"impersonate": "chrome"}
    assert any(call[0] == "POST" and "api/graphql" in call[1] for call in FakeCurl.last_session.calls)
    assert "cookies.txt" not in str(FakeCurl.last_session.calls)


def test_health_reports_gallery_and_public_fallback_capabilities(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    body = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert body["version"] == "1.33.10"
    assert body["youtubeClientFallbacks"] in (
        ["tv_samsung", "web_safari"],
        ["mweb", "web_safari", "tv_samsung"],
    )
    assert body["youtubeRateControl"]["cooldownSeconds"] >= 30
    assert "youtubeDiagnostics" in body
    assert body["youtubeDiagnostics"]["tokenGenerationObserved"] in (True, False)
    assert "threads" in body["galleryPlatforms"]
    assert body["threadsPhotoResolver"] == "public-page-json"
    assert body["instagramPhotoResolver"] == "gallery-dl+logged-out-graphql+page-json"
    assert body["facebookPhotoResolver"] == "gallery-dl+og-image+post-scoped-json"
    assert isinstance(body["socialPublicFallbackAvailable"], bool)
    assert isinstance(body["instagramPublicFallbackAvailable"], bool)


def test_threads_redirects_reject_external_hosts_before_following():
    import httpx
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://example.com/redirect-target"})
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client_http:
        try:
            with api._safe_threads_stream(client_http, "https://www.threads.com/share/ABC"):
                pass
        except RuntimeError as exc:
            assert "Pengalihan" in str(exc)
        else:
            raise AssertionError("External redirect must be rejected")
    assert len(calls) == 1


def test_threads_gallery_download_fetches_and_validates_image_bytes(monkeypatch, tmp_path):
    import httpx
    image_bytes = b"\xff\xd8\xff" + b"petik-test-jpeg"
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"Content-Type": "image/jpeg"}, content=image_bytes, request=request
    ))
    original_client = httpx.Client
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "_threads_list_media", lambda _url: [{
        "id": 1, "sourceIndex": 1, "type": "photo", "kind": "image",
        "url": "https://scontent.cdninstagram.com/test.jpg", "extension": "jpg"
    }])
    monkeypatch.setattr(api.httpx, "Client", lambda **kwargs: original_client(transport=transport, **kwargs))
    folder, files, failures = api._download_threads_gallery_files("https://www.threads.com/share/ABC", [1])
    assert failures == []
    assert len(files) == 1
    assert files[0].read_bytes() == image_bytes
    assert files[0].suffix == ".jpg"
    import shutil as _shutil
    _shutil.rmtree(folder, ignore_errors=True)


def test_mixed_meta_download_keeps_successes_when_one_item_fails(monkeypatch, tmp_path):
    import httpx
    image_bytes = b"\xff\xd8\xffgood-image"
    video_bytes = b"\x00\x00\x00\x18ftypisom-good-video"
    def handler(request):
        if request.url.path.endswith("three.jpg"):
            return httpx.Response(404, request=request)
        if request.url.path.endswith(".jpg"):
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=image_bytes, request=request)
        if request.url.path.endswith(".mp4"):
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=video_bytes, request=request)
        return httpx.Response(404, request=request)
    transport = httpx.MockTransport(handler)
    original_client = httpx.Client
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    manifest = [
        {"id": 1, "type": "photo", "url": "https://scontent.cdninstagram.com/one.jpg", "extension": "jpg"},
        {"id": 2, "type": "video", "url": "https://video.cdninstagram.com/two.mp4", "extension": "mp4"},
        {"id": 3, "type": "photo", "url": "https://scontent.cdninstagram.com/three.jpg", "extension": "jpg"},
    ]
    monkeypatch.setattr(api, "_threads_list_media", lambda _url: manifest)
    monkeypatch.setattr(api.httpx, "Client", lambda **kwargs: original_client(transport=transport, **kwargs))
    folder, files, failures = api._download_threads_gallery_files("https://www.threads.com/share/ABC", [1, 2, 3])
    assert [path.suffix for path in files] == [".jpg", ".mp4"]
    assert len(failures) == 1 and failures[0]["id"] == 3
    import shutil as _shutil
    _shutil.rmtree(folder, ignore_errors=True)


def test_gallery_endpoint_reports_partial_media_failures(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    manifest = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://scontent.cdninstagram.com/one.jpg"},
        {"id": 2, "sourceIndex": 2, "type": "video", "url": "https://video.cdninstagram.com/two.mp4"},
    ]
    def fake_download(_url, _platform, _items, _indices, **_kwargs):
        folder = tmp_path / "partial-endpoint"
        folder.mkdir()
        file_path = folder / "foto-001.jpg"
        file_path.write_bytes(b"\xff\xd8\xffpartial-ok")
        return folder, [file_path], [{"id": 2, "type": "video", "message": "CDN timeout"}]
    monkeypatch.setattr(api, "_instagram_public_media", lambda _url: manifest)
    monkeypatch.setattr(api, "_download_social_gallery_items", fake_download)
    monkeypatch.setattr(api, "_store_file", lambda *_args: "partial-token")
    transcode_calls = []
    def fake_transcode(path, media_type, settings, max_bytes=None):
        transcode_calls.append((media_type, settings["photoFormat"], settings["photoResolution"]))
        return path
    monkeypatch.setattr(api, "_transcode_media_file", fake_transcode)
    response = client.post("/api/gallery/download", json={
        "url": "https://www.instagram.com/p/ABC123/", "indices": [1, 2], "zip": False,
        "photoFormat": "webp", "photoResolution": "1080",
    })
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1 and body["failedCount"] == 1
    assert body["failures"][0]["id"] == 2
    assert transcode_calls == [("photo", "webp", "1080")]


def test_threads_stream_rejects_unsafe_initial_host_before_network_request():
    import httpx
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content="unexpected", request=request)
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client_http:
        try:
            with api._safe_threads_stream(client_http, "https://example.com/private"):
                pass
        except RuntimeError as exc:
            assert "daftar host HTTPS" in str(exc)
        else:
            raise AssertionError("Unsafe initial host must be rejected")
    assert calls == []



def test_instagram_shortcode_to_numeric_media_id_matches_base64_alphabet():
    assert api._instagram_shortcode_to_media_id("ABC") == str(0 * 64 * 64 + 1 * 64 + 2)


def test_instagram_product_payload_parser_handles_carousel_and_video_mixture():
    media = {"carousel_media": [
        {"image_versions2": {"candidates": [
            {"url": "https://scontent.cdninstagram.com/small.jpg", "width": 320, "height": 320},
            {"url": "https://scontent.cdninstagram.com/large.jpg?format=jpg", "width": 1080, "height": 1080},
        ]}},
        {"video_versions": [{"url": "https://video.cdninstagram.com/clip.mp4"}],
         "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/poster.jpg", "width": 640, "height": 640}]}},
        {"image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/second.webp?fm=webp", "width": 900, "height": 1200}]}},
    ]}
    items = api._instagram_media_items(media)
    assert [item["type"] for item in items] == ["photo", "video", "photo"]
    assert [item["url"] for item in items] == [
        "https://scontent.cdninstagram.com/large.jpg?format=jpg",
        "https://video.cdninstagram.com/clip.mp4",
        "https://scontent.cdninstagram.com/second.webp?fm=webp",
    ]
    photos = api._instagram_photo_items(media)
    assert len(photos) == 2
    assert [item["mediaIndex"] for item in photos] == [1, 3]


def test_instagram_current_graphql_payload_unwraps_logged_out_media():
    product = {"image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/one.jpg", "width": 900, "height": 900}]}}
    root = {"data": {"xig_polaris_media": {"if_not_gated_logged_out": product}}}
    assert api._instagram_find_product_info(root) == product


def test_non_gallery_platform_does_not_advertise_undownloadable_multi_media():
    info = {
        "_petik_entries": [
            {"url": "https://cdn.example/video-1.mp4", "ext": "mp4"},
            {"url": "https://cdn.example/video-2.mp4", "ext": "mp4"},
        ]
    }
    assert api._gallery_media_for_post("https://www.tiktok.com/@user/video/123", "tiktok", info) == []


def test_media_normalizer_rejects_non_public_direct_media_urls():
    items = api._normalise_media_items([
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://127.0.0.1/private.jpg"},
        {"id": 2, "sourceIndex": 2, "type": "video", "url": "https://cdn.example/public.mp4"},
    ])
    assert [item["url"] for item in items] == ["https://cdn.example/public.mp4"]


def test_gallery_dl_parser_detects_mixed_media_and_preserves_source_positions():
    output = "\n".join([
        "https://i.redd.it/first.jpg",
        "https://v.redd.it/playlist.m3u8",
        "https://v.redd.it/second.mp4",
        "https://i.redd.it/third.webp",
    ])
    items = api._parse_gallery_media_urls(output)
    assert [item["type"] for item in items] == ["photo", "video", "photo"]
    assert [item["id"] for item in items] == [1, 2, 3]
    assert [item["sourceIndex"] for item in items] == [1, 3, 4]


def test_gallery_source_indices_translate_ui_selection_to_extractor_positions():
    items = [
        {"id": 1, "sourceIndex": 1},
        {"id": 2, "sourceIndex": 3},
        {"id": 3, "sourceIndex": 4},
    ]
    assert api._gallery_source_indices(items, [2, 3]) == [3, 4]


def test_facebook_public_html_parser_ignores_unrelated_page_cdn_urls():
    html = ('''<html><head>
      <meta property="og:image" content="https://scontent.xx.fbcdn.net/v/t39.30808-6/a.jpg?stp=abc&amp;oe=123">
      <meta property="og:image" content="https://scontent.xx.fbcdn.net/v/t39.30808-6/a.jpg?stp=abc&amp;oe=123">
    </head><body><script>"image_uri":"https://scontent.xx.fbcdn.net/v/t39.30808-6/unrelated.webp?format=webp&amp;oe=999"</script></body></html>''')
    items = api._facebook_photo_items_from_html(html, "https://www.facebook.com/photo/?fbid=123")
    assert len(items) == 1
    assert items[0]["extension"] == "jpg"


def test_facebook_parser_extracts_only_target_post_attachment_photos():
    import json
    target_story = {
        "id": "123",
        "comet_sections": {"content": {"story": {"attachments": [{
            "style_type_renderer": {"attachment": {"all_subattachments": {"nodes": [
                {"media": {"__typename": "Photo", "id": "photo-1", "image": {"uri": "https://scontent.xx.fbcdn.net/phone.jpg"}}},
                {"media": {"__typename": "Photo", "id": "photo-2", "image": {"uri": "https://scontent.xx.fbcdn.net/detail.webp?format=webp"}}},
            ]}}}
        }]}}}
    }
    unrelated_story = {
        "id": "999",
        "attachments": [{"media": {"__typename": "Photo", "id": "other", "image": {"uri": "https://scontent.xx.fbcdn.net/recommendation.jpg"}}}],
    }
    html = '<script type="application/json">' + json.dumps({"data": {"nodes": [target_story, unrelated_story]}}) + '</script>'
    items = api._facebook_photo_items_from_html(html, "https://www.facebook.com/example/posts/123")
    assert [item["url"] for item in items] == [
        "https://scontent.xx.fbcdn.net/phone.jpg",
        "https://scontent.xx.fbcdn.net/detail.webp?format=webp",
    ]


def test_facebook_parser_does_not_guess_album_from_unbound_json():
    import json
    page = '<script type="application/json">' + json.dumps({"Photo": {
        "__typename": "Photo", "id": "unrelated", "image": {"uri": "https://scontent.xx.fbcdn.net/random.jpg"}
    }}) + '</script>'
    assert api._facebook_photo_items_from_html(page, "https://www.facebook.com/posts/123") == []


def test_facebook_public_resolver_passes_source_url_to_scoped_parser(monkeypatch):
    import json
    target_story = {
        "id": "123",
        "attachments": [{"media": {"__typename": "Photo", "id": "p1", "image": {
            "uri": "https://scontent.xx.fbcdn.net/phone-only.jpg"
        }}}],
    }
    page = '<meta property="og:image" content="https://scontent.xx.fbcdn.net/phone-only.jpg">' + (
        '<script type="application/json">' + json.dumps({"data": {"story": target_story}}) + '</script>'
    )

    class FakeResponse:
        status_code = 200
        url = "https://www.facebook.com/example/posts/123"
        text = page
        headers = {}

    class FakeSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
        def get(self, *_args, **_kwargs):
            return FakeResponse()
        def close(self):
            pass

    class FakeCurl:
        @staticmethod
        def Session(**kwargs):
            return FakeSession(**kwargs)

    monkeypatch.setattr(api, "curl_requests", FakeCurl)
    monkeypatch.setattr(api, "HAS_CURL_CFFI", True)
    items = api._facebook_public_gallery("https://www.facebook.com/example/posts/123")
    assert len(items) == 1
    assert items[0]["url"].endswith("phone-only.jpg")


def test_facebook_video_thumbnail_is_not_misreported_as_photo_gallery():
    html = '''<meta property="og:type" content="video.other">
      <meta property="og:video" content="https://video.xx.fbcdn.net/clip.mp4">
      <meta property="og:image" content="https://scontent.xx.fbcdn.net/video-poster.jpg">'''
    assert api._facebook_photo_items_from_html(html, "https://www.facebook.com/watch/?v=123") == []


def test_facebook_parser_uses_canonical_post_id_when_share_url_has_no_id():
    import json
    story = {
        "id": "123",
        "attachments": [{"media": {"__typename": "Photo", "id": "p1", "image": {
            "uri": "https://scontent.xx.fbcdn.net/share-post-photo.jpg"
        }}}],
    }
    html = '<meta property="og:url" content="https://www.facebook.com/demo/posts/123">' + (
        '<script type="application/json">' + json.dumps({"data": {"story": story}}) + '</script>'
    )
    items = api._facebook_photo_items_from_html(html, "https://www.facebook.com/share/p/SHARETOKEN/")
    assert len(items) == 1
    assert items[0]["url"].endswith("share-post-photo.jpg")


def test_social_media_hosts_allow_only_meta_image_cdns():
    assert api._safe_social_media_url("https://scontent.xx.fbcdn.net/photo.jpg")
    assert api._safe_social_media_url("https://scontent.cdninstagram.com/photo.jpg")
    assert not api._safe_social_media_url("https://example.com/photo.jpg")
    assert not api._safe_social_media_url("http://scontent.xx.fbcdn.net/photo.jpg")
    assert not api._safe_social_media_url("https://127.0.0.1/photo.jpg")



def test_inspect_falls_back_to_instagram_photo_resolver_after_no_video_error(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: (_ for _ in ()).throw(RuntimeError("There is no video in this post")))
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_instagram_public_media", lambda _url: [
        {**item, "type": "photo", "sourceIndex": index, "kind": "image"}
        for index, item in enumerate(sample_photo_items(), 1)
    ])
    response = client.post("/api/inspect", json={"url": "https://www.instagram.com/p/ABC123/"})
    assert response.status_code == 200
    assert response.json()["galleryAvailable"] is True
    assert len(response.json()["photoItems"]) == 2


def test_inspect_falls_back_to_facebook_public_page_resolver(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: (_ for _ in ()).throw(RuntimeError("Unsupported URL")))
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_facebook_public_gallery", lambda _url: sample_photo_items())
    response = client.post("/api/inspect", json={"url": "https://www.facebook.com/photo/?fbid=123"})
    assert response.status_code == 200
    assert response.json()["galleryAvailable"] is True
    assert response.json()["service"] == "facebook"


def test_instagram_photo_error_is_reported_as_gallery_access_issue():
    result = api._extract_error(RuntimeError("There is no video in this post"), "instagram")
    assert result.status_code == 502
    assert result.body
    assert b"Petik sudah mencoba extractor foto" in result.body


def test_social_gallery_download_fetches_meta_cdn_and_checks_image_bytes(monkeypatch, tmp_path):
    import httpx
    image_bytes = b"\xff\xd8\xff" + b"petik-social-test-jpeg"
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"Content-Type": "image/jpeg"}, content=image_bytes, request=request
    ))
    original_client = httpx.Client
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api.httpx, "Client", lambda **kwargs: original_client(transport=transport, **kwargs))
    items = [{"id": 1, "url": "https://scontent.cdninstagram.com/test.jpg", "extension": "jpg"}]
    folder, files, failures = api._download_social_gallery_items(
        "https://www.instagram.com/p/ABC123/", "instagram", items, [1]
    )
    assert failures == []
    assert len(files) == 1
    assert files[0].read_bytes() == image_bytes
    assert files[0].suffix == ".jpg"
    import shutil as _shutil
    _shutil.rmtree(folder, ignore_errors=True)


def test_social_media_stream_rejects_redirect_to_unapproved_host():
    import httpx
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://example.com/private.jpg"}, request=request)
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client_http:
        try:
            with api._safe_social_stream(client_http, "https://scontent.xx.fbcdn.net/photo.jpg"):
                pass
        except RuntimeError as exc:
            assert "Pengalihan CDN" in str(exc)
        else:
            raise AssertionError("External CDN redirect must be rejected")
    assert len(calls) == 1



def test_instagram_gallery_download_routes_through_public_cdn_items(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    calls = []
    def fake_download(url, platform, items, indices, **_kwargs):
        calls.append((url, platform, [item["id"] for item in items], indices))
        folder = tmp_path / "instagram-download"
        folder.mkdir(exist_ok=True)
        file_path = folder / "foto-001.jpg"
        file_path.write_bytes(b"\xff\xd8\xfftest")
        return folder, [file_path], []
    monkeypatch.setattr(api, "_instagram_public_media", lambda _url: [{
        "id": 1, "sourceIndex": 1, "type": "photo", "kind": "image",
        "url": "https://scontent.cdninstagram.com/photo.jpg", "extension": "jpg"
    }])
    monkeypatch.setattr(api, "_download_social_gallery_items", fake_download)
    monkeypatch.setattr(api, "_download_gallery_files", lambda *_args: (_ for _ in ()).throw(AssertionError("fallback not expected")))
    monkeypatch.setattr(api, "_store_file", lambda *_args: "test-token")
    response = client.post("/api/gallery/download", json={
        "url": "https://www.instagram.com/p/ABC123/", "indices": [1], "zip": True
    })
    assert response.status_code == 200
    assert response.json()["status"] == "tunnel"
    assert response.json()["service"] == "instagram"
    assert calls and calls[0][1:] == ("instagram", [1], [1])



def test_facebook_unsupported_url_gets_public_access_message():
    result = api._extract_error(RuntimeError("Unsupported URL"), "facebook")
    assert result.status_code == 502
    assert b"Facebook tidak mengembalikan data media publik" in result.body


def test_inspect_returns_direct_video_and_audio_urls_independent_of_save(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "direct-demo", "title": "Direct demo", "formats": [
            {"format_id": "18", "ext": "mp4", "height": 360, "vcodec": "avc1", "acodec": "mp4a", "url": "https://cdn.example/video-360.mp4"},
            {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a", "url": "https://cdn.example/audio.m4a"},
        ],
    })
    response = client.post("/api/inspect", json={"url": "https://vimeo.com/123456"})
    assert response.status_code == 200
    direct = response.json()["directUrls"]
    assert direct["video"] == "https://cdn.example/video-360.mp4"
    assert direct["audio"] == "https://cdn.example/audio.m4a"


def test_direct_media_url_validation_rejects_local_and_credentials():
    assert api._safe_preview_url("https://cdn.example/video.mp4") == "https://cdn.example/video.mp4"
    for value in (
        "javascript:alert(1)", "ftp://cdn.example/video.mp4", "http://127.0.0.1/private.mp4",
        "http://192.168.1.2/file.mp4", "http://localhost/video.mp4",
        "https://user:pass@cdn.example/video.mp4", "http://169.254.169.254/latest/meta-data",
    ):
        assert api._safe_preview_url(value) is None


def test_direct_video_url_not_returned_for_video_only_dash_or_hls_formats():
    info = {"formats": [
        {"url": "https://cdn.example/video-only.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 1080},
        {"url": "https://cdn.example/manifest.m3u8", "ext": "m3u8", "vcodec": "avc1", "acodec": "none", "protocol": "m3u8_native"},
    ]}
    assert api._direct_media_urls(info, "vimeo")["video"] is None


def test_direct_audio_url_inferred_from_audio_extension_without_codec_fields():
    info = {"url": "https://cdn.example/direct-track.mp3", "ext": "mp3"}
    assert api._direct_media_urls(info, "soundcloud")["audio"] == "https://cdn.example/direct-track.mp3"


def test_youtube_uses_mweb_with_bgutil_and_safe_diagnostics_when_ready(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube", "mweb")
    assert options["extractor_args"]["youtube"]["player_client"] == ["mweb"]
    assert options["extractor_args"]["youtubepot-bgutilhttp"]["base_url"] == ["http://127.0.0.1:4416"]
    assert options["retries"] == 0
    assert options["extractor_retries"] == 0
    assert options["fragment_retries"] == 0
    assert options["file_access_retries"] == 0
    assert options["concurrent_fragment_downloads"] == 1
    assert options["verbose"] is True
    assert isinstance(options["logger"], api._YtDlpDiagnosticLogger)


def test_youtube_retry_policy_is_scoped_to_youtube_only():
    youtube = api._yt_common_options("youtube", "tv_samsung")
    instagram = api._yt_common_options("instagram")
    assert youtube["retries"] == 0
    assert youtube["extractor_retries"] == 0
    assert youtube["fragment_retries"] == 0
    assert instagram["retries"] == 2
    assert instagram["extractor_retries"] == 2


def test_youtube_fallback_clients_are_selected_from_provider_state(monkeypatch):
    ready = api._youtube_client_candidates(True)
    unavailable = api._youtube_client_candidates(False)
    assert ready == ["mweb", "web_safari", "tv_samsung"]
    assert unavailable == ["tv_samsung", "web_safari"]
    monkeypatch.setenv("YOUTUBE_EXTRA_CLIENTS", "tv_samsung,visionos,android_vr,unknown")
    assert api._youtube_client_candidates(False) == ["tv_samsung", "web_safari", "visionos"]


def test_youtube_uses_explicit_current_clients_to_control_fallback(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube", "tv_samsung")
    assert options["extractor_args"]["youtube"]["player_client"] == ["tv_samsung"]
    assert "youtubepot-bgutilhttp" not in options.get("extractor_args", {})


def test_only_mweb_gets_bgutil_provider_configuration(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube", "mweb")
    assert options["extractor_args"]["youtube"]["player_client"] == ["mweb"]
    assert options["extractor_args"]["youtubepot-bgutilhttp"]["base_url"] == ["http://127.0.0.1:4416"]


def test_youtube_embedded_fallback_does_not_request_bgutil_token(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
        "clientBaseUrl": "http://127.0.0.1:4417",
    })
    options = api._yt_common_options("youtube", "web_embedded")
    assert options["extractor_args"]["youtube"]["player_client"] == ["web_embedded"]
    assert options["extractor_args"]["youtubepot-bgutilhttp"] == {"base_url": ["http://127.0.0.1:4417"]}


def test_youtube_does_not_force_a_specific_client_without_provider(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": False,
        "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube")
    assert options["extractor_args"]["youtube"]["player_client"] == ["tv_samsung"]
    assert "youtubepot-bgutilhttp" not in options.get("extractor_args", {})


def test_youtube_diagnostic_logger_records_provider_and_token_without_raw_data(monkeypatch):
    logger = api._YtDlpDiagnosticLogger("mweb")
    logger.debug("[debug] [youtube] [pot] PO Token Providers: bgutil:http-2.0.2 (external)")
    logger.debug("[youtube] [pot:bgutil:http] Generating a gvs PO Token for mweb client via bgutil HTTP server")
    assert api.YOUTUBE_DIAGNOSTICS["providerAdvertised"] is True
    assert api.YOUTUBE_DIAGNOSTICS["tokenGenerationObserved"] is True


def test_youtube_retry_policy_only_retries_access_or_format_failures():
    assert api._youtube_should_fallback(RuntimeError("Sign in to confirm you're not a bot"))
    assert api._youtube_should_fallback(RuntimeError("HTTP Error 403: Forbidden"))
    assert api._youtube_should_fallback(RuntimeError("Requested format is not available"))
    assert not api._youtube_should_fallback(RuntimeError("Durasi melebihi batas"))


def test_youtube_format_filter_rejects_drm_and_sabr_only():
    assert not api._youtube_info_has_downloadable_formats({"formats": [
        {"url": "https://media.example/a", "has_drm": True},
        {"url": "https://media.example/b", "protocol": "sabr"},
    ]})
    assert api._youtube_info_has_downloadable_formats({"formats": [
        {"url": "https://media.example/c", "protocol": "https", "has_drm": False},
    ]})


def test_extract_info_tries_explicit_clients_sequentially_after_bot_check(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
    })
    calls = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            client = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client", ["tv_samsung"])[0]
            calls.append(client)
            if client == "mweb":
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {"id": "demo", "title": "Demo", "formats": [
                {"format_id": "18", "url": "https://media.example/demo.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}
            ]}

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    info = api._extract_info("https://youtu.be/abcdefghijk")
    assert calls == ["mweb", "web_safari"]
    assert info["_petik_youtube_client"] == "web_safari"
    assert api.YOUTUBE_DIAGNOSTICS["lastOutcome"] == "success"


def test_extract_info_retries_when_client_returns_only_drm_or_sabr_formats(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
    })
    calls = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            client = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client", ["tv_samsung"])[0]
            calls.append(client)
            if client == "mweb":
                return {"id": "demo", "title": "Demo", "formats": [
                    {"format_id": "sabr", "url": "https://media.example/sabr", "protocol": "sabr"},
                    {"format_id": "drm", "url": "https://media.example/drm", "has_drm": True},
                ]}
            return {"id": "demo", "title": "Demo", "formats": [
                {"format_id": "18", "url": "https://media.example/demo.mp4", "ext": "mp4"}
            ]}

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    info = api._extract_info("https://youtu.be/formatfallback123")
    assert calls == ["mweb", "web_safari"]
    assert info["_petik_youtube_client"] == "web_safari"


def test_download_media_retries_youtube_with_next_client(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True,
        "baseUrl": "http://127.0.0.1:4416",
    })
    calls = []
    option_snapshots = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options
            option_snapshots.append({key: options.get(key) for key in ("retries", "extractor_retries", "fragment_retries", "file_access_retries", "concurrent_fragment_downloads")})
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            client = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client", ["tv_samsung"])[0]
            calls.append(client)
            if client == "mweb":
                raise RuntimeError("Sign in to confirm you're not a bot")
            output = Path(self.options["outtmpl"].replace("%(id)s.%(ext)s", "demo.mp4"))
            output.write_bytes(b"demo-video")
            return {"id": "demo", "title": "Demo"}

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    path, filename, info = api._download_media("https://youtu.be/zyxwvutsrqp", "video", "max")
    assert calls == ["mweb", "web_safari"]
    assert option_snapshots and all(item == {
        "retries": 0, "extractor_retries": 0, "fragment_retries": 0,
        "file_access_retries": 0, "concurrent_fragment_downloads": 1,
    } for item in option_snapshots)
    assert path.exists() and path.read_bytes() == b"demo-video"
    assert filename == "Demo.mp4"
    assert info["id"] == "demo"


def test_bgutil_status_is_disabled_without_network_when_flag_is_off(monkeypatch):
    monkeypatch.setenv("BGUTIL_POT_PROVIDER_ENABLED", "0")
    monkeypatch.setattr(api.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network should not be used")))
    status = api._bgutil_provider_status()
    assert status["enabled"] is False
    assert status["ready"] is False
    assert status["serverAvailable"] is False


def test_youtube_error_explains_po_token_and_ip_restrictions():
    import json
    response = api._extract_error(RuntimeError("Sign in to confirm you're not a bot"), "youtube")
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["error"]["code"] == "error.api.youtube.restricted"
    assert "anti-bot" in payload["error"]["context"]["message"].lower()




def test_youtube_error_explains_embargoed_or_login_required_video():
    import json
    response = api._extract_error(RuntimeError("YouTube gagal pada client yang diuji (mweb:login_required). LOGIN_REQUIRED"), "youtube")
    payload = json.loads(response.body.decode("utf-8"))
    assert payload["error"]["code"] == "error.api.youtube.restricted"
    assert "privat" in payload["error"]["context"]["message"].lower()


def test_bgutil_provider_status_requires_matching_plugin_and_server(monkeypatch):
    import importlib.metadata
    import io

    monkeypatch.setenv("BGUTIL_POT_PROVIDER_ENABLED", "1")
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "2.0.2")
    monkeypatch.setattr(
        api.urllib.request,
        "urlopen",
        lambda *a, **k: io.BytesIO(b'{"version":"2.0.2","server_uptime":12}'),
    )
    status = api._bgutil_provider_status()
    assert status["ready"] is True
    assert status["pluginVersion"] == "2.0.2"
    assert status["serverVersion"] == "2.0.2"


def test_bgutil_provider_status_rejects_version_mismatch(monkeypatch):
    import importlib.metadata
    import io

    monkeypatch.setenv("BGUTIL_POT_PROVIDER_ENABLED", "1")
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "2.0.2")
    monkeypatch.setattr(
        api.urllib.request,
        "urlopen",
        lambda *a, **k: io.BytesIO(b'{"version":"2.0.1","server_uptime":12}'),
    )
    status = api._bgutil_provider_status()
    assert status["serverAvailable"] is True
    assert status["ready"] is False


# v1.11 compatibility tests plus v1.12 diagnostics, optional cookies, and telemetry event tests.

def test_health_exposes_v111_youtube_diagnostics_without_sensitive_fields(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    payload = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert payload["version"] == api.APP_VERSION
    assert "youtubePoTokenTelemetryAvailable" in payload
    assert payload["youtubeForceIPv4"] is True
    assert payload["youtubeWpc"]["runtimeEnabled"] is False
    assert payload["youtubeCookiesConfigured"] is False or isinstance(payload["youtubeCookiesConfigured"], bool)
    assert "youtubeDownloadFallbacks" in payload
    diagnostics = payload["youtubeDiagnostics"]
    for key in (
        "providerTelemetryAvailable", "providerRequestCount", "providerHttpSuccessCount",
        "providerHttpFailureCount", "providerTokenResponseCount", "providerLastStatusCode",
        "providerLastRequestAt", "providerLastTokenResponseAt", "rootCauseHint",
    ):
        assert key in diagnostics
    forbidden = {"poToken", "cookies", "visitorData", "signedUrl", "sourceUrl"}
    assert forbidden.isdisjoint(diagnostics)


def test_youtube_hls_strategy_maps_to_web_safari_and_forces_ipv4(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
        "clientBaseUrl": "http://127.0.0.1:4417",
    })
    monkeypatch.setenv("YOUTUBE_FORCE_IPV4", "1")
    options = api._yt_common_options("youtube", "web_safari_hls")
    assert options["extractor_args"]["youtube"]["player_client"] == ["web_safari"]
    assert options["extractor_args"]["youtubepot-bgutilhttp"] == {"base_url": ["http://127.0.0.1:4417"]}
    assert options["source_address"] == "0.0.0.0"


def test_youtube_hls_strategy_requires_real_hls_protocol():
    assert api._youtube_info_has_downloadable_formats({"formats": [
        {"url": "https://cdn.example/video.mp4", "protocol": "https", "ext": "mp4"},
        {"url": "https://cdn.example/manifest.m3u8", "protocol": "m3u8_native", "ext": "mp4"},
    ]}, hls_only=True)
    hls_only = {"formats": [
        {"url": "https://cdn.example/manifest.m3u8", "protocol": "m3u8_native", "ext": "mp4"},
    ]}
    assert not api._youtube_info_has_downloadable_formats(hls_only, exclude_hls=True)
    assert not api._youtube_info_has_downloadable_formats({"formats": [
        {"url": "https://cdn.example/video.mp4", "protocol": "https", "ext": "mp4"},
        {"url": "https://cdn.example/sabr", "protocol": "sabr", "ext": "mp4"},
    ]}, hls_only=True)


def test_youtube_hls_format_selector_respects_quality_and_requires_audio():
    best = api._youtube_hls_format_selector("max")
    assert "protocol^=m3u8" in best and "protocol^=hls" in best
    assert "[vcodec!=none][acodec!=none]" in best
    assert "/best[protocol^=m3u8]" not in best
    limited = api._youtube_hls_format_selector("720")
    assert limited.count("[height<=720]") == 2


def test_youtube_root_cause_hint_distinguishes_provider_evidence():
    assert api._youtube_root_cause_hint({
        "lastErrorCode": "bot_check", "providerTelemetryAvailable": False,
        "providerAdvertised": True,
    }) == "provider_telemetry_unavailable_token_request_result_unknown"
    assert "no_token_request" in api._youtube_root_cause_hint({
        "lastErrorCode": "bot_check", "providerAdvertised": True,
        "providerRequestCount": 0, "providerTokenResponseCount": 0,
    })
    assert "no_po_token_response" in api._youtube_root_cause_hint({
        "lastErrorCode": "bot_check", "providerRequestsThisAttempt": 2,
        "providerTokenResponsesThisAttempt": 0,
    })
    assert "possible_ip_or_session_restriction" in api._youtube_root_cause_hint({
        "lastErrorCode": "bot_check", "providerRequestsThisAttempt": 2,
        "providerTokenResponsesThisAttempt": 1,
    })


def test_refresh_youtube_provider_diagnostics_uses_aggregate_proxy_stats():
    api._refresh_youtube_provider_diagnostics({
        "telemetryAvailable": True,
        "telemetry": {
            "requestCount": 3, "httpSuccessCount": 2, "httpFailureCount": 1,
            "tokenResponseCount": 2, "lastStatusCode": 502,
            "lastRequestAt": "2026-11-28T06:00:00Z",
            "lastTokenResponseAt": "2026-11-28T05:59:00Z",
        },
    })
    state = api._youtube_diagnostics_snapshot()
    assert state["providerTelemetryAvailable"] is True
    assert state["providerRequestCount"] == 3
    assert state["providerTokenResponseCount"] == 2
    assert state["tokenGenerationObserved"] is True
    assert state["providerLastStatusCode"] == 502


def test_pot_telemetry_metrics_only_keep_aggregate_counts():
    import pot_telemetry
    metrics = pot_telemetry.Metrics()
    metrics.record(200, True)
    metrics.record(502, False)
    snapshot = metrics.snapshot()
    assert snapshot["requestCount"] == 2
    assert snapshot["httpSuccessCount"] == 1
    assert snapshot["httpFailureCount"] == 1
    assert snapshot["tokenResponseCount"] == 1
    assert snapshot["lastStatusCode"] == 502
    assert "poToken" not in snapshot
    assert "payload" not in snapshot


def test_wpc_is_not_enabled_by_default_even_if_health_is_requested(monkeypatch):
    monkeypatch.delenv("YOUTUBE_WPC_ENABLED", raising=False)
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    payload = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()["youtubeWpc"]
    assert payload["requested"] is False
    assert payload["runtimeEnabled"] is False



def test_pot_telemetry_proxy_forwards_request_and_counts_token_response():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.request import Request, urlopen
    import pot_telemetry

    class FakeProvider(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({"poToken": "never-store-this-value", "contentBinding": "x"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_args):
            return

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    metrics = pot_telemetry.Metrics()
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), pot_telemetry.make_handler(
        f"http://127.0.0.1:{upstream.server_port}", metrics
    ))
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    try:
        request = Request(
            f"http://127.0.0.1:{proxy.server_port}/get_pot",
            data=b'{"content_binding":"safe-test"}',
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urlopen(request, timeout=3) as response:
            returned = json.loads(response.read().decode())
        assert returned["poToken"] == "never-store-this-value"
        stats_request = Request(f"http://127.0.0.1:{proxy.server_port}/stats")
        with urlopen(stats_request, timeout=3) as response:
            stats = json.loads(response.read().decode())
        assert stats["requestCount"] == 1
        assert stats["httpSuccessCount"] == 1
        assert stats["tokenResponseCount"] == 1
        assert "never-store-this-value" not in json.dumps(stats)
    finally:
        proxy.shutdown(); proxy.server_close()
        upstream.shutdown(); upstream.server_close()


def test_extract_info_does_not_repeat_redundant_safari_hls_strategy(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    calls = []

    class FakeYDL:
        def __init__(self, options): self.options = options
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def extract_info(self, url, download=False):
            client = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client", ["tv_samsung"])[0]
            calls.append(client)
            if client == "mweb":
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {"id": "demo", "title": "Demo", "formats": [
                {"format_id": "18", "url": "https://media.example/demo.mp4", "ext": "mp4",
                 "vcodec": "avc1", "acodec": "mp4a"}
            ]}

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    info = api._extract_info("https://youtu.be/hlsfallback123")
    assert calls == ["mweb", "web_safari"]
    assert info["_petik_youtube_client"] == "web_safari"
    assert "web_safari_hls" not in api._youtube_diagnostics_snapshot()["attemptedClients"]


# v1.12 stage-aware YouTube diagnostics and privacy-safe optional session support.

def test_youtube_stage_classifier_uses_safe_stage_names_only():
    assert api._classify_youtube_stage("[youtube] Downloading webpage") == "youtube_watch_page"
    assert api._classify_youtube_stage("[youtube] Downloading mweb player API JSON") == "innertube_player_api"
    assert api._classify_youtube_stage("[youtube] [pot] Generating a gvs PO Token") == "po_token_generation"
    assert api._classify_youtube_stage("Sign in to confirm you're not a bot") is None
    assert api._classify_youtube_stage("arbitrary text") is None


def test_diagnostic_logger_records_stage_without_raw_urls_or_tokens():
    logger = api._YtDlpDiagnosticLogger("mweb")
    logger.debug("[youtube] Downloading webpage https://youtube.example/watch?v=secret")
    logger.debug("[youtube] [pot] PO Token Providers: bgutil:http-2.0.2 (external)")
    logger.error("Sign in to confirm you're not a bot")
    state = api._youtube_diagnostics_snapshot()
    assert logger.last_stage == "youtube_watch_page"
    assert state["lastErrorStage"] == "youtube_watch_page"
    assert state["lastErrorEvent"] == "youtube_bot_check"
    assert state["providerAdvertised"] is True
    serialized = __import__("json").dumps(state)
    assert "secret" not in serialized
    assert "youtube.example" not in serialized
    assert "poToken" not in serialized


def test_youtube_root_hint_can_identify_pre_token_stage():
    hint = api._youtube_root_cause_hint({
        "lastErrorCode": "bot_check",
        "lastErrorStage": "innertube_player_api",
        "providerTelemetryAvailable": True,
        "providerTokenResponsesThisAttempt": 0,
        "providerRequestsThisAttempt": 0,
        "providerAdvertised": True,
    })
    assert hint == "innertube_player_api_bot_check_before_format_delivery_possible_session_or_egress_reputation"


def test_telemetry_metrics_keep_bounded_metadata_events_only():
    import pot_telemetry
    metrics = pot_telemetry.Metrics(max_events=10)
    first = metrics.record(200, True, 37)
    metrics.record(502, False, 11)
    snapshot = metrics.snapshot(since=first["eventId"])
    assert snapshot["requestCount"] == 2
    assert len(snapshot["events"]) == 1
    assert snapshot["events"][0]["statusCode"] == 502
    assert snapshot["events"][0]["tokenPresent"] is False
    assert "poToken" not in __import__("json").dumps(snapshot)
    assert "content_binding" not in __import__("json").dumps(snapshot)


def test_refresh_youtube_diagnostics_uses_attempt_event_ids(monkeypatch):
    api._begin_youtube_diagnostics_attempt({
        "telemetryAvailable": True,
        "telemetry": {"requestCount": 4, "tokenResponseCount": 2, "lastEventId": 8},
    }, "attempting")
    api._refresh_youtube_provider_diagnostics({
        "telemetryAvailable": True,
        "telemetry": {
            "requestCount": 6, "httpSuccessCount": 5, "httpFailureCount": 1,
            "tokenResponseCount": 3, "lastEventId": 10,
            "events": [
                {"eventId": 9, "at": "2026-11-28T08:00:00Z", "statusCode": 200,
                 "outcome": "http-success", "tokenPresent": True, "elapsedMs": 44},
                {"eventId": 10, "at": "2026-11-28T08:00:01Z", "statusCode": 502,
                 "outcome": "http-failure", "tokenPresent": False, "elapsedMs": 15},
            ],
        },
    })
    state = api._youtube_diagnostics_snapshot()
    assert state["providerRequestsThisAttempt"] == 2
    assert state["providerTokenResponsesThisAttempt"] == 1
    assert [x["eventId"] for x in state["providerAttemptEvents"]] == [9, 10]


def test_youtube_cookiefile_is_optional_and_private(monkeypatch, tmp_path):
    import base64, os, stat
    cookie_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\ttest-cookie\n"
    encoded = base64.b64encode(cookie_text.encode()).decode()
    monkeypatch.setenv("YOUTUBE_COOKIES_B64", encoded[:20] + "\n" + encoded[20:])
    monkeypatch.setattr(api, "YOUTUBE_COOKIE_PATH", tmp_path / "cookies.txt")
    path = api._youtube_cookies_file()
    assert path == str(tmp_path / "cookies.txt")
    assert Path(path).read_text() == cookie_text
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert api._youtube_cookie_configured() is True


def test_youtube_cookiefile_rejects_invalid_base64_without_leaking_value(monkeypatch):
    monkeypatch.setenv("YOUTUBE_COOKIES_B64", "not-valid-base64%%%secret")
    try:
        api._youtube_cookies_file()
    except RuntimeError as exc:
        assert "not-valid-base64" not in str(exc)
        assert "secret" not in str(exc)
    else:
        raise AssertionError("Invalid cookie environment variable must be rejected")


def test_android_vr_client_does_not_attach_bgutil_provider(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube", "android_vr")
    assert options["extractor_args"]["youtube"]["player_client"] == ["android_vr"]
    assert "youtubepot-bgutilhttp" not in options["extractor_args"]


def test_youtube_attempt_facade_serializes_inspections_only(monkeypatch):
    import threading
    called = []
    def fake_impl(url):
        called.append(api.YOUTUBE_ATTEMPT_LOCK.locked())
        return {"id": "demo"}
    monkeypatch.setattr(api, "_extract_info_impl", fake_impl)
    assert api._extract_info("https://youtu.be/abcdefghijk") == {"id": "demo"}
    assert called == [True]


def test_youtube_common_options_attach_cookiefile_only_when_configured(monkeypatch, tmp_path):
    import base64
    cookie_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tSID\ttest-cookie\n"
    monkeypatch.setenv("YOUTUBE_COOKIES_B64", base64.b64encode(cookie_text.encode()).decode())
    monkeypatch.setattr(api, "YOUTUBE_COOKIE_PATH", tmp_path / "yt-cookies.txt")
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    options = api._yt_common_options("youtube", "mweb")
    assert options["cookiefile"] == str(tmp_path / "yt-cookies.txt")
    assert "test-cookie" not in str({key: value for key, value in options.items() if key != "logger"})


def test_android_vr_is_not_in_active_fallbacks():
    assert "android_vr" not in api.YOUTUBE_CLIENT_FALLBACKS
    assert "android_vr" not in api._youtube_client_candidates(provider_ready=True)


# v1.13 provider-profile selection, first-cause diagnostics, and HTTP classification.

def test_wpc_profile_selects_wpc_provider_without_bgutil_base_url(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_MODE", "wpc")
    monkeypatch.setenv("YOUTUBE_WPC_ENABLED", "1")
    monkeypatch.setattr(api, "_youtube_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    monkeypatch.setattr(api, "_wpc_status", lambda: {
        "runtimeEnabled": True, "browserPath": "/usr/bin/chromium",
    })
    options = api._yt_common_options("youtube", "mweb")
    assert options["extractor_args"]["youtube"]["player_client"] == ["mweb"]
    assert options["extractor_args"]["youtubepot-wpc"]["browser_path"] == ["/usr/bin/chromium"]
    assert "youtubepot-bgutilhttp" not in options["extractor_args"]


def test_bgutil_profile_remains_default_and_wpc_is_not_forced(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil")
    monkeypatch.setattr(api, "_youtube_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416",
    })
    monkeypatch.setattr(api, "_wpc_status", lambda: {
        "runtimeEnabled": True, "browserPath": "/usr/bin/chromium",
    })
    options = api._yt_common_options("youtube", "mweb")
    assert options["extractor_args"]["youtubepot-bgutilhttp"]["base_url"] == ["http://127.0.0.1:4416"]
    assert "youtubepot-wpc" not in options["extractor_args"]


def test_bot_check_first_failure_stage_is_not_overwritten_by_wrapper_error():
    logger = api._YtDlpDiagnosticLogger("mweb")
    logger.debug("[youtube] Downloading mweb player API JSON")
    logger.error("Sign in to confirm you're not a bot")
    logger.debug("[youtube] Selecting formats")
    logger.error("[youtube] ERROR: No video formats found (extractor error)")
    state = api._youtube_diagnostics_snapshot()
    assert state["lastErrorCode"] == "bot_check"
    assert state["lastErrorStage"] == "innertube_player_api"
    assert state["errorEvents"][-1]["errorCode"] == "no_downloadable_formats"
    assert state["errorEvents"][-1]["stage"] == "innertube_player_api"


def test_youtube_http_status_codes_are_classified_without_raw_error_storage():
    assert api._youtube_http_status("HTTP Error 429: Too Many Requests") == 429
    assert api._youtube_error_code("HTTP Error 429: Too Many Requests") == "http_429"
    assert api._youtube_error_code("HTTP Error 503: Service Unavailable") == "http_5xx"
    assert api._youtube_error_code("HTTP Error 403: Forbidden") == "http_403"


def test_cookie_cleanup_removes_only_ephemeral_cookie_jar(monkeypatch, tmp_path):
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_text("secret-cookie-content")
    monkeypatch.setattr(api, "YOUTUBE_COOKIE_PATH", cookie_path)
    api._cleanup_youtube_cookie_file()
    assert not cookie_path.exists()


# v1.13 avoids repeating Safari's Player API request as an HLS-only retry.
def test_skip_hls_retry_when_safari_player_request_was_blocked():
    assert api._youtube_should_skip_hls_retry("web_safari", "bot_check") is True
    assert api._youtube_should_skip_hls_retry("web_safari", "http_429") is True
    assert api._youtube_should_skip_hls_retry("web_safari", "no_downloadable_formats") is False
    assert api._youtube_should_skip_hls_retry("mweb", "bot_check") is False


def test_wpc_ready_enables_mweb_even_without_bgutil(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_MODE", "wpc")
    monkeypatch.setattr(api, "_wpc_status", lambda: {"runtimeEnabled": True})
    clients = api._youtube_client_candidates(False, wpc_ready=True)
    assert clients == ["mweb", "web_safari", "tv_samsung"]


def test_error_events_are_correlation_tagged_and_do_not_store_raw_message():
    api._begin_youtube_diagnostics_attempt({"telemetryAvailable": False, "telemetry": {}}, "attempting")
    logger = api._YtDlpDiagnosticLogger("mweb")
    logger.debug("[youtube] Downloading mweb player API JSON https://private.example/?token=secret")
    logger.error("Sign in to confirm you're not a bot")
    state = api._youtube_diagnostics_snapshot()
    assert state["attemptId"]
    assert state["errorEvents"][-1]["attemptId"] == state["attemptId"]
    assert state["stageEvents"][-1]["attemptId"] == state["attemptId"]
    payload = __import__("json").dumps(state)
    assert "private.example" not in payload
    assert "secret" not in payload


def test_wpc_runtime_is_available_but_not_enabled_without_explicit_flag(monkeypatch):
    import importlib.metadata
    monkeypatch.delenv("YOUTUBE_WPC_ENABLED", raising=False)
    monkeypatch.setattr(api, "_package_available", lambda _name: True)
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.1.2")
    monkeypatch.setattr(api.shutil, "which", lambda _name: "/usr/bin/chromium")
    state = api._wpc_status()
    assert state["runtimeAvailable"] is True
    assert state["runtimeEnabled"] is False
    assert state["configuredAndReady"] is False


def test_wpc_runtime_requires_requested_flag_plugin_version_and_browser(monkeypatch):
    import importlib.metadata
    monkeypatch.setenv("YOUTUBE_WPC_ENABLED", "1")
    monkeypatch.setattr(api, "_package_available", lambda _name: True)
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.1.2")
    monkeypatch.setattr(api.shutil, "which", lambda _name: "/usr/bin/chromium")
    state = api._wpc_status()
    assert state["runtimeAvailable"] is True
    assert state["runtimeEnabled"] is True
    assert state["configuredAndReady"] is True


def test_wpc_runtime_stays_disabled_when_browser_missing(monkeypatch):
    import importlib.metadata
    monkeypatch.setenv("YOUTUBE_WPC_ENABLED", "1")
    monkeypatch.setattr(api, "_package_available", lambda _name: True)
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.1.2")
    monkeypatch.setattr(api.shutil, "which", lambda _name: None)
    state = api._wpc_status()
    assert state["runtimeAvailable"] is False
    assert state["runtimeEnabled"] is False


def test_finish_youtube_diagnostics_preserves_player_bot_check_root_cause():
    api._update_youtube_diagnostics(
        lastOutcome="attempting", lastErrorCode="bot_check",
        lastErrorStage="innertube_player_api", lastErrorEvent="youtube_bot_check",
    )
    api._finish_youtube_diagnostics("failed", "extractor_error")
    state = api._youtube_diagnostics_snapshot()
    assert state["lastOutcome"] == "failed"
    assert state["lastErrorCode"] == "bot_check"
    assert state["lastErrorStage"] == "innertube_player_api"
    assert state["lastErrorEvent"] == "youtube_bot_check"


def test_finish_youtube_diagnostics_keeps_more_specific_http_error():
    api._update_youtube_diagnostics(lastErrorCode=None, lastErrorEvent=None, lastErrorStage=None)
    api._finish_youtube_diagnostics("failed", "http_429")
    state = api._youtube_diagnostics_snapshot()
    assert state["lastErrorCode"] == "http_429"
    assert state["lastErrorEvent"] == "http_429"


def test_youtube_diagnostics_captures_http_status_and_safe_error_event():
    api._begin_youtube_diagnostics_attempt({"telemetryAvailable": False, "telemetry": {}}, "attempting")
    logger = api._YtDlpDiagnosticLogger("mweb")
    logger.debug("[youtube] Downloading mweb player API JSON")
    logger.error("HTTP Error 429: Too Many Requests for https://private.example/?secret=abc")
    state = api._youtube_diagnostics_snapshot()
    assert state["lastErrorCode"] == "http_429"
    assert state["lastErrorStage"] == "http_429"
    assert state["httpStatus"] == 429
    serialized = __import__("json").dumps(state)
    assert "private.example" not in serialized
    assert "secret=abc" not in serialized


def test_health_reports_effective_provider_and_bgutil_separately(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_MODE", "bgutil")
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "enabled": True, "ready": True, "serverAvailable": True,
        "pluginVersion": "2.0.2", "serverVersion": "2.0.2",
        "serverUptimeSeconds": 12, "expectedVersion": "2.0.2",
        "baseUrl": "http://127.0.0.1:4416", "clientBaseUrl": "http://127.0.0.1:4417",
        "telemetryAvailable": True, "telemetry": {},
    })
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    payload = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert payload["youtubePoTokenProvider"] == "bgutil-http"
    assert payload["youtubePoTokenProviderReady"] is True
    assert payload["youtubeBgutilProviderReady"] is True


def test_health_reports_unavailable_when_no_provider_is_ready(monkeypatch):
    monkeypatch.setenv("YOUTUBE_POT_PROVIDER_MODE", "wpc")
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "enabled": False, "ready": False, "serverAvailable": False,
        "pluginVersion": None, "serverVersion": None, "serverUptimeSeconds": None,
        "expectedVersion": "2.0.2", "baseUrl": "http://127.0.0.1:4416",
        "clientBaseUrl": "http://127.0.0.1:4416", "telemetryAvailable": False, "telemetry": {},
    })
    monkeypatch.setattr(api, "_wpc_status", lambda: {
        "requested": True, "pluginInstalled": False, "runtimeAvailable": False,
        "runtimeEnabled": False, "browserAvailable": False,
    })
    payload = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert payload["youtubePoTokenProvider"] == "unavailable"
    assert payload["youtubePoTokenProviderEnabled"] is False
    assert payload["youtubePoTokenProviderReady"] is False
    assert payload["youtubePoTokenClient"] is None


def test_youtube_private_age_and_member_restriction_get_specific_message():
    for message in (
        "age_restricted: sign in required", "This video is members only",
        "This video is not available",
    ):
        response = api._extract_error(RuntimeError(message), "youtube")
        assert response.status_code == 502
        assert response.body
        body = __import__("json").loads(response.body)
        assert body["error"]["code"] == "error.api.youtube.restricted"
        assert "login" in body["error"]["context"]["message"].lower() or "dibatasi" in body["error"]["context"]["message"].lower()


# Previous v1.14 request-safety, cache, experimental-option and network-diagnostic coverage.

def test_youtube_http_429_stops_fallback_and_activates_cooldown(monkeypatch):
    monkeypatch.setattr(api, "_bgutil_provider_status", lambda: {
        "ready": True, "baseUrl": "http://127.0.0.1:4416", "telemetryAvailable": False,
    })
    monkeypatch.setattr(api, "YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS", 120)
    calls = []

    class FakeYDL:
        def __init__(self, options): self.options = options
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def extract_info(self, url, download=False):
            client = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client", ["tv_samsung"])[0]
            calls.append(client)
            self.options["logger"].warning("HTTP Error 429: Too Many Requests")
            raise RuntimeError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    with pytest.raises(RuntimeError, match="HTTP Error 429"):
        api._extract_info("https://youtu.be/429stoptest1")
    assert calls == ["mweb"]
    snap = api._youtube_diagnostics_snapshot()
    assert snap["lastErrorCode"] == "http_429"
    assert snap["http429Observed"] is True
    assert snap["rootCauseHint"] is None or "429" in api._youtube_root_cause_hint(snap)
    assert api._youtube_rate_control_snapshot()["cooldownRemainingSeconds"] > 0


def test_youtube_http_429_takes_priority_over_later_bot_check_and_returns_retry_after(monkeypatch):
    monkeypatch.setattr(api, "YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS", 180)
    response = api._extract_error(
        RuntimeError("YouTube gagal pada client yang diuji (tv_samsung:http_429). Sign in to confirm you're not a bot"),
        "youtube",
    )
    body = json.loads(response.body)
    assert response.status_code == 429
    assert response.headers.get("retry-after") == "180"
    assert body["error"]["code"] == "error.api.rate.limit"
    assert body["error"]["context"]["service"] == "youtube"


def test_youtube_inspect_route_preserves_upstream_429_and_retry_after(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS", 210)
    monkeypatch.setattr(
        api, "_inspect_payload",
        lambda _url, _platform: (_ for _ in ()).throw(RuntimeError("YouTube HTTP Error 429: Too Many Requests")),
    )
    response = client.post(
        "/api/inspect", json={"url": "https://youtu.be/route429test"},
        headers={"Origin": "https://taupik15.github.io"},
    )
    assert response.status_code == 429
    assert response.headers.get("retry-after") == "210"
    assert "retry-after" in response.headers.get("access-control-expose-headers", "").lower()
    payload = response.json()
    assert payload["error"]["code"] == "error.api.rate.limit"
    assert payload["error"]["context"]["service"] == "youtube"


def test_youtube_download_route_preserves_upstream_429_and_retry_after(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "YOUTUBE_RATE_LIMIT_COOLDOWN_SECONDS", 240)
    monkeypatch.setattr(
        api, "_download_media",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("YouTube HTTP Error 429: Too Many Requests")),
    )
    response = client.post(
        "/api/download", json={"url": "https://youtu.be/down429test", "mode": "video"},
        headers={"Origin": "https://taupik15.github.io"},
    )
    assert response.status_code == 429
    assert response.headers.get("retry-after") == "240"
    assert "retry-after" in response.headers.get("access-control-expose-headers", "").lower()
    payload = response.json()
    assert payload["error"]["code"] == "error.api.rate.limit"
    assert payload["error"]["context"]["service"] == "youtube"


def test_youtube_cooldown_blocks_new_extraction_without_calling_extractor(monkeypatch):
    monkeypatch.setattr(api, "youtube_cooldown_until_monotonic", __import__("time").monotonic() + 90)
    called = []
    monkeypatch.setattr(api, "_extract_info_impl", lambda url: called.append(url) or {"id": "wrong"})
    with pytest.raises(RuntimeError, match="cooldown"):
        api._extract_info("https://youtu.be/cooldownblock1")
    assert called == []
    assert api._youtube_diagnostics_snapshot()["lastOutcome"] == "cooldown-blocked"


def test_youtube_inspect_cache_returns_isolated_copy():
    api._cache_youtube_info("https://youtu.be/cachecopy001", {"id": "cached", "nested": {"v": 1}})
    cached = api._get_cached_youtube_info("https://youtu.be/cachecopy001")
    cached["nested"]["v"] = 999
    assert api._get_cached_youtube_info("https://youtu.be/cachecopy001")["nested"]["v"] == 1


def test_optional_youtube_extractor_options_are_allowlisted_and_private(monkeypatch):
    monkeypatch.setenv("YOUTUBE_INNERTUBE_HOST", "youtubei.googleapis.com")
    monkeypatch.setenv("YOUTUBE_INNERTUBE_KEY", "test-public-api-key-123")
    monkeypatch.setenv("YOUTUBE_PLAYER_SKIP", "webpage,configs,evil")
    monkeypatch.setenv("YOUTUBE_VISITOR_DATA", "visitor_data_sample_123")
    monkeypatch.setattr(api, "_youtube_cookie_configured", lambda: False)
    configured = api._youtube_safe_extractor_overrides()
    assert configured["innertube_host"] == ["youtubei.googleapis.com"]
    assert configured["innertube_key"] == ["test-public-api-key-123"]
    assert configured["player_skip"] == ["configs", "webpage"]
    assert configured["visitor_data"] == ["visitor_data_sample_123"]
    monkeypatch.setattr(api, "_youtube_cookie_configured", lambda: True)
    assert "visitor_data" not in api._youtube_safe_extractor_overrides()
    health_payload = client.get("/health").json()
    assert "test-public-api-key-123" not in json.dumps(health_payload)
    assert "visitor_data_sample_123" not in json.dumps(health_payload)


def test_youtube_extra_client_allowlist_rejects_android_vr(monkeypatch):
    monkeypatch.setenv("YOUTUBE_EXTRA_CLIENTS", "visionos,android_vr,tv_samsung,not-a-client")
    clients = api._youtube_client_candidates(False)
    assert "visionos" in clients and "tv_samsung" in clients
    assert "android_vr" not in clients
    assert "not-a-client" not in clients


def test_youtube_network_probe_uses_fixed_hosts_and_reports_only_status(monkeypatch):
    calls = []
    api.youtube_network_probe_last_monotonic = 0.0
    no_rate_limit(monkeypatch)

    class Response:
        status = 204
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size=-1): return b""

    def fake_urlopen(request, timeout=0):
        calls.append(request.full_url)
        return Response()

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    response = client.get("/api/diagnostics/youtube-network")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "reachable"
    assert [item["outcome"] for item in payload["checks"]] == ["reachable", "reachable"]
    assert calls == ["https://www.youtube.com/generate_204", "https://youtubei.googleapis.com/"]
    serialized = json.dumps(payload)
    assert "ip" not in serialized.lower() and "body" not in serialized.lower()


def test_youtube_network_probe_429_is_classified_and_cooldown_applies(monkeypatch):
    api.youtube_network_probe_last_monotonic = 0.0
    no_rate_limit(monkeypatch)
    class RateLimited(urllib.error.HTTPError):
        def __init__(self, url): super().__init__(url, 429, "Too Many Requests", {}, None)
    def fake_urlopen(request, timeout=0):
        raise RateLimited(request.full_url)
    calls = []
    def counted_urlopen(request, timeout=0):
        calls.append(request.full_url)
        return fake_urlopen(request, timeout=timeout)
    monkeypatch.setattr(api.urllib.request, "urlopen", counted_urlopen)
    response = client.get("/api/diagnostics/youtube-network")
    assert response.status_code == 503
    assert response.json()["status"] == "rate_limited"
    assert len(calls) == 1, "stop the probe after the first upstream HTTP 429"
    # Diagnostic probe is read-only and must never lock out YouTube users via global cooldown.
    assert api._youtube_rate_control_snapshot()["cooldownRemainingSeconds"] == 0
    # When admin token is configured, unauthenticated calls are rejected.
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "net-admin-secret")
    assert client.get("/api/diagnostics/youtube-network").status_code == 403


def test_recent_inspect_allows_one_immediate_save_without_extra_wait(monkeypatch):
    import time
    monkeypatch.setattr(api, "YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS", 20.0)
    monkeypatch.setattr(api, "youtube_last_attempt_monotonic", time.monotonic())
    api._cache_youtube_info("https://youtu.be/immediate-save1", {"id": "saved-preview"})
    followup = api._consume_youtube_inspect_cache("https://youtu.be/immediate-save1")
    assert followup is True
    sleeps = []
    monkeypatch.setattr(api.time, "sleep", lambda seconds: sleeps.append(seconds))
    api._youtube_request_gate(allow_recent_inspect_followup=followup)
    assert sleeps == []
    assert api._consume_youtube_inspect_cache("https://youtu.be/immediate-save1") is False


def test_youtube_fallback_pause_uses_configured_interval(monkeypatch):
    monkeypatch.setattr(api, "YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS", 2.0)
    sleeps = []
    monkeypatch.setattr(api.time, "sleep", lambda seconds: sleeps.append(seconds))
    api._youtube_fallback_pause()
    assert sleeps == [2.0]


def test_youtube_env_numeric_parsers_clamp_and_survive_invalid_values(monkeypatch):
    monkeypatch.setenv("BAD_FLOAT", "nan")
    monkeypatch.setenv("BAD_INT", "not-a-number")
    assert api._bounded_env_float("BAD_FLOAT", 5.0, 0.0, 60.0) == 5.0
    assert api._bounded_env_int("BAD_INT", 300, 30, 3600) == 300
    monkeypatch.setenv("CLAMP_FLOAT", "999")
    monkeypatch.setenv("CLAMP_INT", "-1")
    assert api._bounded_env_float("CLAMP_FLOAT", 5.0, 0.0, 60.0) == 60.0
    assert api._bounded_env_int("CLAMP_INT", 300, 30, 3600) == 30


def test_youtube_http_impersonation_is_opt_in(monkeypatch):
    monkeypatch.setattr(api, "HAS_CURL_CFFI", True)
    monkeypatch.setenv("YOUTUBE_HTTP_IMPERSONATE", "chrome")
    options = api._yt_common_options("youtube", "tv_samsung")
    assert options["impersonate"] == "chrome"
    monkeypatch.delenv("YOUTUBE_HTTP_IMPERSONATE")
    assert api._youtube_impersonate_target() is None


def test_youtube_network_probe_is_rate_limited_to_one_per_120_seconds(monkeypatch):
    no_rate_limit(monkeypatch)
    api.youtube_network_probe_last_monotonic = __import__("time").monotonic()
    response = client.get("/api/diagnostics/youtube-network")
    assert response.status_code == 429
    assert response.json()["status"] == "cooldown"
    assert response.json()["retryAfterSeconds"] > 0


def test_youtube_proxy_applies_only_to_youtube(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PROXY", "socks5h://127.0.0.1:40000")
    yt = api._yt_common_options("youtube", "mweb")
    other = api._yt_common_options("instagram")
    assert yt["proxy"] == "socks5h://127.0.0.1:40000"
    assert "source_address" not in yt
    assert "proxy" not in other


def test_youtube_proxy_rejects_bad_scheme(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PROXY", "ftp://example.com:21")
    assert api._youtube_proxy() is None
    monkeypatch.setenv("YOUTUBE_PROXY", "")
    assert api._youtube_proxy() is None


def test_youtube_rotation_retries_on_another_proxy_without_global_cooldown(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PROXY_POOL", "socks5h://127.0.0.1:40000,socks5h://127.0.0.1:40001")
    monkeypatch.delenv("YOUTUBE_PROXY", raising=False)
    monkeypatch.delenv("YOUTUBE_PROXY_POOL_FILE", raising=False)
    api.YOUTUBE_PROXY_BURNED.clear()
    api.YOUTUBE_PROXY_USE_COUNT.clear()
    monkeypatch.setattr(api.time, "sleep", lambda *_: None)
    seen = []

    def operation():
        proxy = api._youtube_proxy()
        seen.append(proxy)
        if proxy.endswith(":40000"):
            raise RuntimeError("YouTube HTTP Error 429: too many requests")
        return "ok"

    assert api._with_youtube_rotation(operation) == "ok"
    assert len(seen) == 2 and seen[0] != seen[1]
    health = api._youtube_proxy_health()
    assert health["poolSize"] == 2 and health["healthy"] == 1


def test_youtube_rotation_stops_when_every_proxy_is_blocked(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PROXY_POOL", "socks5h://127.0.0.1:40000,socks5h://127.0.0.1:40001")
    monkeypatch.delenv("YOUTUBE_PROXY", raising=False)
    api.YOUTUBE_PROXY_BURNED.clear()
    api.YOUTUBE_PROXY_USE_COUNT.clear()
    monkeypatch.setattr(api.time, "sleep", lambda *_: None)
    calls = []

    def operation():
        calls.append(api._youtube_proxy())
        raise RuntimeError("Sign in to confirm you're not a bot")

    with pytest.raises(RuntimeError):
        api._with_youtube_rotation(operation)
    assert len(calls) == 2
    api.YOUTUBE_PROXY_BURNED.clear()


def test_youtube_rotation_does_not_retry_unrelated_errors(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PROXY_POOL", "socks5h://127.0.0.1:40000,socks5h://127.0.0.1:40001")
    api.YOUTUBE_PROXY_BURNED.clear()
    calls = []

    def operation():
        calls.append(1)
        raise RuntimeError("Video unavailable")

    with pytest.raises(RuntimeError):
        api._with_youtube_rotation(operation)
    assert len(calls) == 1


def test_youtube_download_reuses_inspected_info_without_reextracting(monkeypatch, tmp_path):
    monkeypatch.delenv("YOUTUBE_PROXY", raising=False)
    monkeypatch.delenv("YOUTUBE_PROXY_POOL", raising=False)
    monkeypatch.delenv("YOUTUBE_PROXY_POOL_FILE", raising=False)
    calls = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def _write(self, info):
            path = Path(self.options["outtmpl"] % {"id": "abc", "ext": "mp4"})
            path.write_bytes(b"x" * 2048)
            return {**info, "id": "abc", "ext": "mp4"}

        def process_ie_result(self, info, download=True):
            calls.append("process")
            return self._write(info)

        def extract_info(self, url, download=True):
            calls.append("extract")
            return self._write({"title": "t"})

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(api, "_transcode_media_file", lambda path, *_args, **_kwargs: path)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    info = {"title": "t", "_petik_youtube_client": "mweb", "formats": []}
    path, filename, _ = api._download_media_impl(url, "video", "720", reuse_info=info)
    assert calls == ["process"]
    assert path.exists()


def test_progress_endpoint_reports_stage_and_idle():
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    api.DOWNLOAD_PROGRESS.clear()
    idle = client.get("/api/progress", params={"url": url, "mode": "video"})
    assert idle.json()["stage"] == "idle"
    api._set_download_progress(url, "video", "downloading", 42.04)
    live = client.get("/api/progress", params={"url": url, "mode": "video"}).json()
    assert live["stage"] == "downloading" and live["percent"] == 42.0 and live["label"]
    other = client.get("/api/progress", params={"url": url, "mode": "audio"}).json()
    assert other["stage"] == "idle"


def test_expired_file_returns_html_for_browsers_and_json_for_api():
    html = client.get("/api/file/nope", headers={"accept": "text/html"})
    assert html.status_code == 404 and "Berkas tidak tersedia" in html.text
    data = client.get("/api/file/nope", headers={"accept": "application/json"})
    assert data.status_code == 404 and data.json()["success"] is False



# --- v1.19: pemisahan server (peran) -------------------------------------

def test_role_social_rejects_youtube_and_accepts_others(monkeypatch):
    monkeypatch.setattr(api, "SERVICE_ROLE", "social")
    with pytest.raises(ValueError):
        api._normalise_and_validate("https://youtu.be/dQw4w9WgXcQ")
    assert api._normalise_and_validate("https://www.instagram.com/p/ABC123/")[1] == "instagram"


def test_role_youtube_rejects_other_platforms(monkeypatch):
    monkeypatch.setattr(api, "SERVICE_ROLE", "youtube")
    with pytest.raises(ValueError):
        api._normalise_and_validate("https://www.tiktok.com/@a/video/1")
    assert api._normalise_and_validate("https://youtu.be/dQw4w9WgXcQ")[1] == "youtube"


def test_role_all_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(api, "SERVICE_ROLE", "all")
    assert api._normalise_and_validate("https://youtu.be/dQw4w9WgXcQ")[1] == "youtube"
    assert api._normalise_and_validate("https://www.tiktok.com/@a/video/1")[1] == "tiktok"


def test_inspect_returns_400_on_wrong_server_role(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "SERVICE_ROLE", "social")
    response = client.post("/api/inspect", json={"url": "https://youtu.be/dQw4w9WgXcQ"})
    assert response.status_code == 400
    assert "YouTube" in response.json()["error"]["context"]["message"]


def test_role_limits_keep_youtube_and_social_separate():
    youtube = api._role_limits("youtube", {})
    social = api._role_limits("social", {})
    assert youtube["max_file_mb"] == 1024
    assert youtube["max_audio_mb"] == 650
    assert youtube["max_duration_seconds"] == 7200
    assert youtube["max_concurrent_downloads"] == 1
    assert youtube["transcode_timeout_seconds"] == 900
    assert social["max_file_mb"] == 140
    assert social["max_duration_seconds"] == 3600
    assert social["max_concurrent_downloads"] == 1
    assert social["transcode_timeout_seconds"] == 240


def test_role_specific_limits_override_legacy_shared_env():
    env = {
        "MAX_FILE_MB": "140",
        "MAX_DURATION_SECONDS": "3600",
        "YOUTUBE_MAX_FILE_MB": "512",
        "YOUTUBE_MAX_DURATION_SECONDS": "7200",
        "SOCIAL_MAX_FILE_MB": "140",
        "SOCIAL_MAX_DURATION_SECONDS": "3600",
    }
    youtube = api._role_limits("youtube", env)
    social = api._role_limits("social", env)
    assert (youtube["max_file_mb"], youtube["max_duration_seconds"]) == (512, 7200)
    assert (social["max_file_mb"], social["max_duration_seconds"]) == (140, 3600)


def test_role_limits_are_bounded_and_invalid_values_fall_back():
    limits = api._role_limits("youtube", {
        "YOUTUBE_MAX_FILE_MB": "999999",
        "YOUTUBE_MAX_DURATION_SECONDS": "n/a",
        "YOUTUBE_MAX_CONCURRENT_DOWNLOADS": "0",
    })
    assert limits["max_file_mb"] == 8192
    assert limits["max_duration_seconds"] == 7200
    assert limits["max_concurrent_downloads"] == 1


def test_legacy_all_role_still_uses_legacy_shared_limits():
    limits = api._role_limits("all", {"MAX_FILE_MB": "200", "MAX_DURATION_SECONDS": "5400"})
    assert limits["max_file_mb"] == 200
    assert limits["max_duration_seconds"] == 5400


def test_service_role_from_env(monkeypatch):
    monkeypatch.delenv("PETIK_ROLE", raising=False)
    monkeypatch.delenv("RENDER_SERVICE_NAME", raising=False)
    assert api._service_role() == "all"
    monkeypatch.setenv("RENDER_SERVICE_NAME", "petik-yt-api")
    assert api._service_role() == "youtube"
    monkeypatch.setenv("PETIK_ROLE", "sosmed")
    assert api._service_role() == "social"
    monkeypatch.setenv("PETIK_ROLE", "bogus")
    assert api._service_role() == "youtube"


def test_health_and_root_report_role():
    health = client.get("/health").json()
    assert health["role"] in {"all", "youtube", "social"}
    assert isinstance(health["services"], list) and health["services"]
    root = client.get("/").json()["cobalt"]
    assert root["role"] == health["role"]


# --- v1.20: rotasi identitas WARP ---

def test_burn_local_warp_proxy_signals_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WARP_STATE_DIR", tmp_path)
    monkeypatch.setenv("YOUTUBE_WARP_ACTIVE", "1")
    api._burn_youtube_proxy("socks5h://127.0.0.1:40001")
    assert (tmp_path / "rotate-40001").exists()


def test_burn_custom_proxy_does_not_signal_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WARP_STATE_DIR", tmp_path)
    monkeypatch.setenv("YOUTUBE_WARP_ACTIVE", "1")
    api._burn_youtube_proxy("socks5h://proxy.example.com:1080")
    assert list(tmp_path.iterdir()) == []


def test_warp_signal_noop_without_warp(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WARP_STATE_DIR", tmp_path)
    monkeypatch.delenv("YOUTUBE_WARP_ACTIVE", raising=False)
    api._warp_signal("active")
    assert list(tmp_path.iterdir()) == []


def test_warp_rotation_status_reads_rotator_file(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "WARP_STATE_DIR", tmp_path)
    monkeypatch.setenv("YOUTUBE_WARP_ACTIVE", "1")
    monkeypatch.delenv("WARP_ROTATE_ENABLED", raising=False)
    (tmp_path / "rotate-status.json").write_text('{"intervalSeconds":600,"rotations":3,"failures":1,"lastRotationEpoch":10,"secret":"x"}')
    status = api._warp_rotation_status()
    assert status["enabled"] is True and status["rotations"] == 3 and status["failures"] == 1
    assert "secret" not in status
    monkeypatch.setenv("WARP_ROTATE_ENABLED", "0")
    assert api._warp_rotation_status() == {"enabled": False}


def test_health_exposes_warp_rotation_block(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    body = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert "youtubeWarpRotation" in body and "enabled" in body["youtubeWarpRotation"]


# --- v1.21 / v1.32: restart server YouTube (fail-closed) ---

@pytest.fixture
def restart_env(monkeypatch):
    import time as _time
    called = []
    monkeypatch.setattr(api, "_terminate_process", lambda: called.append(1))
    monkeypatch.setattr(api, "RESTART_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(api, "_restart_scheduled", False)
    monkeypatch.setattr(api, "SERVICE_ROLE", "youtube")
    monkeypatch.setattr(api, "APP_STARTED_MONOTONIC", _time.monotonic() - 1000)
    monkeypatch.delenv("YOUTUBE_RESTART_TOKEN", raising=False)
    return called


def _mark_youtube_block(code="bot_check"):
    api._update_youtube_diagnostics(lastOutcome="failed", lastErrorCode=code)


def test_restart_refused_without_recent_youtube_block(restart_env):
    # v1.32 fail-closed: without YOUTUBE_RESTART_TOKEN configured, restart returns 503.
    api._update_youtube_diagnostics(lastOutcome="success", lastErrorCode=None)
    response = client.post("/api/youtube/restart")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "restart.disabled"
    assert restart_env == []


def test_restart_accepted_after_bot_check_and_returns_boot_id(restart_env, monkeypatch):
    import time as _time
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "rahasia")
    _mark_youtube_block("bot_check")
    response = client.post("/api/youtube/restart", headers={"X-Petik-Restart-Token": "rahasia"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "restarting" and body["bootId"] == api.BOOT_ID
    _time.sleep(0.2)
    assert restart_env == [1]


def test_restart_refused_when_process_just_started(restart_env, monkeypatch):
    import time as _time
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "rahasia")
    monkeypatch.setattr(api, "APP_STARTED_MONOTONIC", _time.monotonic() - 5)
    _mark_youtube_block("http_429")
    response = client.post("/api/youtube/restart", headers={"X-Petik-Restart-Token": "rahasia"})
    assert response.status_code == 409 and response.json()["error"]["code"] == "restart.too_soon"


def test_restart_refused_from_foreign_origin(restart_env):
    _mark_youtube_block()
    response = client.post("/api/youtube/restart", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_restart_refused_on_social_role(restart_env, monkeypatch):
    monkeypatch.setattr(api, "SERVICE_ROLE", "social")
    _mark_youtube_block()
    assert client.post("/api/youtube/restart").status_code == 400


def test_restart_token_allows_forced_restart_and_rejects_wrong_token(restart_env, monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "rahasia")
    api._update_youtube_diagnostics(lastOutcome="success", lastErrorCode=None)
    assert client.post("/api/youtube/restart", headers={"X-Petik-Restart-Token": "salah"}).status_code == 403
    assert client.post("/api/youtube/restart", headers={"X-Petik-Restart-Token": "rahasia"}).status_code == 200


def test_health_exposes_boot_id_without_token_value(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "rahasia")
    body = client.get("/health").json()
    assert body["bootId"] == api.BOOT_ID and body["restartTokenConfigured"] is True
    assert "rahasia" not in json.dumps(body)


# Petik 1.22.0 format/quality controls and v1.23.0 Threads resolver regressions.
def test_gallery_settings_default_to_original_quality():
    assert api._gallery_settings({}) == {
        "photoFormat": "original", "photoResolution": "max", "videoFormat": "original",
        "videoQuality": "max", "audioFormat": "original", "audioQuality": "best",
    }


def test_gallery_settings_reject_unsupported_values():
    values = api._gallery_settings({
        "photoFormat": "bmp", "photoResolution": "4k", "videoFormat": "avi",
        "videoQuality": "2160", "audioFormat": "aac", "audioQuality": "999",
    })
    assert values == {
        "photoFormat": "original", "photoResolution": "max", "videoFormat": "original",
        "videoQuality": "max", "audioFormat": "original", "audioQuality": "best",
    }


def test_gallery_dl_manifest_recognises_audio_items():
    parsed = api._parse_gallery_media_urls("https://audio.example.org/tracks/song.m4a\nhttps://audio.example.org/tracks/song.mp3")
    assert [item["type"] for item in parsed] == ["audio", "audio"]
    assert [item["kind"] for item in parsed] == ["audio", "audio"]
    assert parsed[0]["filename"].endswith(".m4a")


def test_threads_t_short_link_shortcode_is_resolved():
    assert api._threads_page_shortcode("https://www.threads.com/t/ABC123", "") == "ABC123"


def test_threads_data_sjs_payload_extracts_best_photo_candidate():
    import json
    post = {
        "code": "ABC123",
        "image_versions2": {"candidates": [
            {"url": "https://scontent.cdninstagram.com/photo-small.jpg", "width": 320, "height": 320},
            {"url": "https://scontent.cdninstagram.com/photo-large.jpg", "width": 1080, "height": 1350},
        ]},
    }
    html = f'<script data-sjs type="application/json">{json.dumps({"items": [post]})}</script>'
    items = api._threads_media_items("https://www.threads.com/t/ABC123", html)
    assert len(items) == 1
    assert items[0]["url"].endswith("photo-large.jpg")


def test_threads_open_graph_image_fallback():
    html = '<meta content="https://scontent.cdninstagram.com/photo.jpg" property="og:image">'
    items = api._threads_media_items("https://www.threads.com/t/ABC123", html)
    assert len(items) == 1
    assert items[0]["type"] == "photo"
    assert items[0]["url"].endswith("photo.jpg")


def test_threads_open_graph_video_fallback_does_not_select_poster_as_photo():
    html = (
        '<meta property="og:image" content="https://scontent.cdninstagram.com/poster.jpg">'
        '<meta property="og:video" content="https://video.cdninstagram.com/video.mp4">'
    )
    items = api._threads_media_items("https://www.threads.com/t/ABC123", html)
    assert len(items) == 1
    assert items[0]["type"] == "video"
    assert items[0]["thumbnail"].endswith("poster.jpg")


def test_download_route_passes_audio_format_and_bitrate(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    media = tmp_path / "track.m4a"
    media.write_bytes(b"audio-data")
    calls = []

    def fake_download(url, mode, quality, **kwargs):
        calls.append((mode, quality, kwargs))
        return media, "track.m4a", {"title": "Track"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    response = client.post("/api/download", json={
        "url": "https://soundcloud.com/artist/track", "mode": "audio", "quality": "best",
        "format": "m4a", "audioQuality": "192",
    })
    assert response.status_code == 200
    assert calls[0][0:2] == ("audio", "best")
    assert calls[0][2] == {"output_format": "m4a", "audio_quality": "192"}


def test_gallery_photo_conversion_uses_ffmpeg_when_available(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed in this test environment")
    source = tmp_path / "tiny.ppm"
    source.write_bytes(b"P6\n16 12\n255\n" + bytes([255, 0, 0]) * (16 * 12))
    result = api._transcode_media_file(source, "photo", api._gallery_settings({"photoFormat": "webp", "photoResolution": "720"}))
    assert result.suffix == ".webp"
    assert result.exists() and result.stat().st_size > 0
    assert not source.exists()


def test_gallery_settings_keep_successful_items_when_one_conversion_fails(monkeypatch, tmp_path):
    first = tmp_path / "first.jpg"
    second = tmp_path / "second.jpg"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    def fake_transcode(path, media_type, settings, max_bytes=None):
        if path.name == "first.jpg":
            raise RuntimeError("codec gagal")
        return path
    monkeypatch.setattr(api, "_transcode_media_file", fake_transcode)
    files, failures = api._apply_gallery_settings([first, second], {"photoFormat": "webp"})
    assert files == [second]
    assert len(failures) == 1 and failures[0]["filename"] == "first.jpg"
    assert not first.exists() and second.exists()


def test_animated_gif_is_preserved_when_resolution_conversion_is_requested(tmp_path):
    source = tmp_path / "animation.gif"
    source.write_bytes(b"GIF89a")
    with pytest.raises(RuntimeError, match="GIF animasi"):
        api._transcode_media_file(source, "photo", api._gallery_settings({"photoResolution": "720"}))
    assert source.exists()


def test_gallery_audio_conversion_uses_ffmpeg_when_available(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed in this test environment")
    source = tmp_path / "tone.wav"
    subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.2", str(source)], check=True, timeout=30)
    result = api._transcode_media_file(source, "audio", api._gallery_settings({"audioFormat": "mp3", "audioQuality": "128"}))
    assert result.suffix == ".mp3"
    assert result.exists() and result.stat().st_size > 0
    assert not source.exists()


def test_single_audio_conversion_applies_selected_output_format(monkeypatch, tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is not installed in this test environment")
    source = tmp_path / "source.wav"
    subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.2", str(source)], check=True, timeout=30)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)

    class FakeYDL:
        def __init__(self, options): self.options = options
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def extract_info(self, _url, download=True):
            target = Path(self.options["outtmpl"].replace("%(id)s.%(ext)s", "track.wav"))
            target.write_bytes(source.read_bytes())
            return {"id": "track", "title": "Track", "duration": 1}

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    result, filename, _ = api._download_media(
        "https://soundcloud.com/artist/track", "audio", "best", output_format="mp3", audio_quality="128"
    )
    assert result.suffix == ".mp3"
    assert filename.endswith(".mp3")
    assert result.exists() and result.stat().st_size > 0


def test_video_resolution_conversion_does_not_upscale(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg/FFprobe is not installed in this test environment")
    source = tmp_path / "small.mp4"
    subprocess.run([
        shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=red:s=160x90:d=0.3", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)
    ], check=True, timeout=30)
    output = api._transcode_media_file(source, "video", api._gallery_settings({"videoFormat": "mp4", "videoQuality": "1080"}))
    probe = subprocess.run([
        shutil.which("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(output)
    ], capture_output=True, text=True, check=True, timeout=30)
    assert probe.stdout.strip() == "160,90"
    assert output.exists() and output.stat().st_size > 0

# v1.24.x single-media menu, audio extraction and yt-dlp mixed playlist coverage.

def test_ytdlp_gallery_media_items_preserves_video_audio_order_and_page_links():
    info = {"_petik_entries": [
        {
            "webpage_url": "https://www.tiktok.com/@demo/video/111",
            "url": "https://v16.tiktokcdn.com/clip-1.mp4",
            "ext": "mp4", "vcodec": "avc1", "acodec": "none",
            "thumbnail": "https://p16-sign.tiktokcdn.com/clip-1.jpg",
        },
        {
            "webpage_url": "https://www.tiktok.com/@demo/video/222",
            "url": "https://v16.tiktokcdn.com/clip-2.mp4",
            "ext": "mp4", "vcodec": "avc1", "acodec": "none",
        },
    ]}
    items = api._ytdlp_gallery_media_items(info, "tiktok")
    assert [item["type"] for item in items] == ["video", "video"]
    assert [item["downloadUrl"] for item in items] == [entry["webpage_url"] for entry in info["_petik_entries"]]
    assert all(item["downloadMethod"] == "yt-dlp" for item in items)


def test_ytdlp_gallery_media_items_recognizes_independent_audio_entry():
    info = {"_petik_entries": [
        {
            "webpage_url": "https://vimeo.com/111",
            "url": "https://cdn.example/clip.mp4", "ext": "mp4",
            "vcodec": "avc1", "acodec": "none",
        },
        {
            "webpage_url": "https://vimeo.com/222",
            "url": "https://cdn.example/track.m4a", "ext": "m4a",
            "vcodec": "none", "acodec": "aac",
        },
    ]}
    items = api._ytdlp_gallery_media_items(info, "vimeo")
    assert [item["type"] for item in items] == ["video", "audio"]
    assert all(item["downloadMethod"] == "yt-dlp" for item in items)


def test_ytdlp_gallery_media_items_does_not_expose_cdn_only_playlist_entries():
    info = {"_petik_entries": [
        {"url": "https://cdn.example/one.mp4", "ext": "mp4"},
        {"url": "https://cdn.example/two.mp4", "ext": "mp4"},
    ]}
    assert api._ytdlp_gallery_media_items(info, "tiktok") == []


def test_ytdlp_gallery_download_reextracts_video_and_audio_items(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    tmp_path.mkdir(exist_ok=True)
    calls = []

    def fake_download(url, mode, quality, output_format="original", audio_quality="best"):
        source_dir = tmp_path / f"source-{len(calls)}"
        source_dir.mkdir()
        suffix = ".mp4" if mode == "video" else ".m4a"
        source = source_dir / f"media{suffix}"
        source.write_bytes(b"media-data")
        calls.append((url, mode, quality, output_format, audio_quality))
        return source, source.name, {"title": "demo"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    items = [
        {"id": 1, "type": "video", "downloadUrl": "https://www.tiktok.com/@demo/video/111"},
        {"id": 2, "type": "video", "downloadUrl": "https://www.tiktok.com/@demo/video/222"},
        {"id": 3, "type": "audio", "downloadUrl": "https://vimeo.com/333"},
    ]
    job, files, failures = api._download_ytdlp_gallery_items(
        "https://www.tiktok.com/@demo/video/111", "tiktok", items, [1, 2],
    )
    assert [call[1:4] for call in calls] == [("video", "max", "original"), ("video", "max", "original")]
    assert len(files) == 2 and not failures
    assert all(path.suffix == ".mp4" for path in files)
    assert all(path.exists() for path in files)
    import shutil
    shutil.rmtree(job, ignore_errors=True)


def test_ytdlp_video_download_uses_bestvideo_plus_bestaudio_for_embedded_sound(monkeypatch, tmp_path):
    captured = {}

    class FakeYDL:
        def __init__(self, options):
            captured.update(options)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=True):
            output = Path(self.options["outtmpl"].replace("%(id)s.%(ext)s", "clip.mp4"))
            output.write_bytes(b"muxed-video")
            return {"id": "clip", "title": "Clip", "ext": "mp4"}
        @property
        def options(self):
            return captured

    monkeypatch.setattr(api, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    path, _, _ = api._download_media_impl("https://www.tiktok.com/@demo/video/111", "video", "max")
    assert captured["format"] == "bestvideo+bestaudio/best"
    assert path.exists()
    shutil = __import__("shutil")
    shutil.rmtree(path.parent, ignore_errors=True)


def test_inspect_single_audio_exposes_audio_only_menu_and_media_preview(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "track", "title": "Single track", "webpage_url": "https://vimeo.com/123",
        "formats": [{"ext": "m4a", "url": "https://cdn.example/track.m4a", "vcodec": "none", "acodec": "aac"}],
    })
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    response = client.post("/api/inspect", json={"url": "https://vimeo.com/123"})
    assert response.status_code == 200
    body = response.json()
    assert body["videoOptions"] == []
    assert body["audioOptions"]
    assert body["mediaCounts"]["total"] == 0  # single audio remains a native Save Audio result



def test_inspect_single_photo_keeps_single_item_for_photo_preview_and_save(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {"id": "photo", "title": "One photo"})
    monkeypatch.setattr(api, "_instagram_public_media", lambda _url: [{
        "id": 1, "sourceIndex": 1, "type": "photo", "url": "https://scontent.cdninstagram.com/one.jpg",
        "directUrl": "https://scontent.cdninstagram.com/one.jpg", "thumbnail": "https://scontent.cdninstagram.com/one.jpg",
        "extension": "jpg",
    }])
    response = client.post("/api/inspect", json={"url": "https://www.instagram.com/p/ABC123/"})
    assert response.status_code == 200
    body = response.json()
    assert len(body["mediaItems"]) == 1
    assert body["mediaItems"][0]["type"] == "photo"
    assert body["videoOptions"] == []
    assert body["audioOptions"] == []
    assert body["mediaCounts"] == {"total": 1, "photos": 1, "videos": 0, "audios": 0}


def test_inspect_single_video_item_exposes_audio_extraction_mode(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {"id": "video", "title": "One video"})
    monkeypatch.setattr(api, "_gallery_media_for_post", lambda _url, _platform, _info: [{
        "id": 1, "sourceIndex": 1, "type": "video", "kind": "video",
        "url": "https://cdn.example/video.mp4", "directUrl": "https://cdn.example/video.mp4",
        "extension": "mp4", "label": "Video 1",
    }])
    body = api._inspect_payload("https://www.threads.com/@demo/post/VIDEO123", "threads")
    assert len(body["mediaItems"]) == 1
    assert body["videoOptions"] == []
    assert body["audioOptions"][0]["id"] == "extract"


def test_meta_gallery_yt_dlp_item_uses_page_extraction_for_video_sound(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    calls = []

    def fake_download(url, mode, quality, output_format="original", audio_quality="best"):
        source_dir = tmp_path / "yt-dlp-source"
        source_dir.mkdir(exist_ok=True)
        source = source_dir / "merged.mp4"
        source.write_bytes(b"video-plus-audio")
        calls.append((url, mode, quality, output_format))
        return source, "merged.mp4", {"title": "Merged"}

    monkeypatch.setattr(api, "_download_media", fake_download)
    item = {
        "id": 1, "type": "video", "url": "https://cdn.example/video-only.mp4",
        "directUrl": "https://cdn.example/video-only.mp4", "extension": "mp4",
        "downloadMethod": "yt-dlp", "downloadUrl": "https://www.instagram.com/reel/ABC123/",
    }
    job, files, failures = api._download_meta_media_items(
        "https://www.instagram.com/p/ABC123/", "instagram", [item], [1],
    )
    assert calls == [("https://www.instagram.com/reel/ABC123/", "video", "max", "original")]
    assert len(files) == 1 and files[0].read_bytes() == b"video-plus-audio"
    assert not failures
    import shutil
    shutil.rmtree(job, ignore_errors=True)


def test_inspect_two_video_playlist_hides_standalone_video_and_audio_actions(monkeypatch):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "playlist", "title": "Two clips", "formats": [
            {"format_id": "muxed", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "url": "https://cdn.example/one.mp4"},
        ],
        "_petik_entries": [
            {"webpage_url": "https://www.tiktok.com/@demo/video/111", "url": "https://cdn.example/one.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none"},
            {"webpage_url": "https://www.tiktok.com/@demo/video/222", "url": "https://cdn.example/two.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none"},
        ],
    })
    response = client.post("/api/inspect", json={"url": "https://www.tiktok.com/@demo/video/111"})
    assert response.status_code == 200
    body = response.json()
    assert len(body["mediaItems"]) == 2
    assert body["mediaCounts"] == {"total": 2, "photos": 0, "videos": 2, "audios": 0}
    assert body["videoOptions"] == []
    assert body["audioOptions"][0]["id"] == "extract"


def test_gallery_download_routes_non_gallery_playlist_through_ytdlp(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "playlist", "title": "Two videos", "_petik_entries": [
            {"webpage_url": "https://www.tiktok.com/@demo/video/111", "url": "https://cdn.example/one.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none"},
            {"webpage_url": "https://www.tiktok.com/@demo/video/222", "url": "https://cdn.example/two.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "none"},
        ],
    })
    def fake_download(_url, platform, items, indices, payload=None):
        assert platform == "tiktok"
        assert [item["type"] for item in items] == ["video", "video"]
        assert indices == [1, 2]
        job = tmp_path / "gallery-job"
        job.mkdir()
        files = [job / "video-001.mp4", job / "video-002.mp4"]
        for index, path in enumerate(files, 1):
            path.write_bytes(f"video-{index}".encode())
        return job, files, []
    monkeypatch.setattr(api, "_download_ytdlp_gallery_items", fake_download)
    monkeypatch.setattr(api, "_apply_gallery_settings", lambda files, _payload: (files, []))
    monkeypatch.setattr(api, "_store_file", lambda _path, _name: "offline-test-token")
    response = client.post("/api/gallery/download", json={
        "url": "https://www.tiktok.com/@demo/video/111", "indices": [1, 2], "zip": False,
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready" and body["count"] == 2
    assert [item["filename"] for item in body["files"]] == ["video-001.mp4", "video-002.mp4"]


def test_ytdlp_primary_video_item_uses_post_page_for_muxed_download(monkeypatch):
    monkeypatch.setattr(api, "_direct_media_urls", lambda _info, _platform: {"video": "https://cdn.example/preview.mp4", "audio": None})
    item = api._ytdlp_primary_video_item({
        "webpage_url": "https://www.instagram.com/p/ABC123/",
        "thumbnail": "https://cdn.example/thumb.jpg", "duration": 8,
    }, source_index=3, platform="instagram")
    assert item["url"] == "https://cdn.example/preview.mp4"
    assert item["downloadMethod"] == "yt-dlp"
    assert item["downloadUrl"] == "https://www.instagram.com/p/ABC123/"


def test_pinterest_single_photo_is_classified_as_photo_without_video_options(monkeypatch):
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_extract_info", lambda _url: {
        "id": "pin-photo", "title": "Pinterest photo", "ext": "jpg",
        "url": "https://i.pinimg.com/originals/aa/bb/photo.jpg",
        "thumbnail": "https://i.pinimg.com/736x/aa/bb/photo.jpg",
    })
    body = api._inspect_payload("https://www.pinterest.com/pin/123456/", "pinterest")
    assert body["mediaCounts"] == {"total": 1, "photos": 1, "videos": 0, "audios": 0}
    assert body["mediaItems"][0]["type"] == "photo"
    assert body["videoOptions"] == []


def test_pinterest_multi_item_gallery_is_preserved_when_primary_metadata_has_video(monkeypatch):
    gallery_items = [
        {"id": 1, "sourceIndex": 1, "type": "photo", "url": "https://i.pinimg.com/originals/a/b/1.jpg", "extension": "jpg"},
        {"id": 2, "sourceIndex": 2, "type": "video", "url": "https://v.pinimg.com/videos/mc/clip.mp4", "extension": "mp4"},
    ]
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [dict(item) for item in gallery_items])
    result = api._pinterest_media_items("https://www.pinterest.com/pin/123456/", {
        "webpage_url": "https://www.pinterest.com/pin/123456/", "ext": "mp4",
        "formats": [{"url": "https://v.pinimg.com/videos/mc/clip.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "aac"}],
    })
    assert [item["type"] for item in result] == ["photo", "video"]
    assert result[1]["downloadUrl"] == "https://www.pinterest.com/pin/123456/"


def test_pinterest_single_video_is_classified_as_video_and_exposes_audio_mode(monkeypatch):
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_extract_info", lambda url: {
        "id": "pin-video", "title": "Pinterest video", "webpage_url": url, "ext": "mp4",
        "formats": [{"url": "https://v.pinimg.com/videos/mc/pin-video.mp4", "ext": "mp4",
                      "vcodec": "avc1", "acodec": "none", "height": 720}],
        "thumbnail": "https://i.pinimg.com/736x/aa/bb/thumb.jpg", "duration": 12,
    })
    body = api._inspect_payload("https://www.pinterest.com/pin/123456/", "pinterest")
    assert body["mediaCounts"]["videos"] == 1
    assert body["mediaItems"][0]["type"] == "video"
    assert body["mediaItems"][0]["downloadMethod"] == "yt-dlp"
    assert body["videoOptions"]
    assert body["audioOptions"][0]["id"] == "extract"


def test_reddit_public_html_fallback_extracts_direct_video_and_not_its_thumbnail():
    html = '''<html><head>
    <meta property="og:video" content="https://v.redd.it/example/DASH_720.mp4?source=fallback">
    <meta property="og:image" content="https://preview.redd.it/example-thumb.jpg">
    </head><body></body></html>'''
    items = api._reddit_public_media_items_from_html(html, "https://www.reddit.com/r/videos/comments/abc/title/")
    assert len(items) == 1
    assert items[0]["type"] == "video"
    assert items[0]["url"].startswith("https://v.redd.it/")


def test_reddit_public_fallback_used_when_gallery_and_ytdlp_do_not_supply_media(monkeypatch):
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_reddit_public_media_items", lambda _url: [{
        "id": 1, "sourceIndex": 1, "type": "video", "kind": "video",
        "url": "https://v.redd.it/example/DASH_720.mp4?source=fallback",
        "directUrl": "https://v.redd.it/example/DASH_720.mp4?source=fallback",
        "downloadMethod": "direct", "extension": "mp4", "label": "Video 1",
    }])
    items = api._gallery_media_for_post("https://www.reddit.com/r/videos/s/abc", "reddit", None)
    assert len(items) == 1
    assert items[0]["type"] == "video"


def test_pinterest_pin_resource_photo_selects_largest_safe_original():
    data = {
        "id": "123456",
        "images": {
            "236x": {"url": "https://i.pinimg.com/236x/aa/bb/photo.jpg", "width": 236, "height": 236},
            "736x": {"url": "https://i.pinimg.com/736x/aa/bb/photo.jpg", "width": 736, "height": 736},
            "orig": {"url": "https://i.pinimg.com/originals/aa/bb/photo.jpg", "width": 1600, "height": 2000},
        },
    }
    items = api._pinterest_pin_data_items(data, "https://www.pinterest.com/pin/123456/")
    assert len(items) == 1
    assert items[0]["type"] == "photo"
    assert items[0]["url"].endswith("/originals/aa/bb/photo.jpg")


def test_pinterest_pin_data_does_not_expose_video_thumbnail_as_photo():
    data = {
        "id": "123456",
        "images": {"orig": {"url": "https://i.pinimg.com/originals/a/b/thumb.jpg", "width": 1200, "height": 800}},
        "videos": {"video_list": {"V_720P": {"url": "https://v.pinimg.com/videos/mc/example.mp4", "height": 720}}},
    }
    items = api._pinterest_pin_data_items(data, "https://www.pinterest.com/pin/123456/")
    assert len(items) == 1
    assert items[0]["type"] == "video"
    assert items[0]["downloadUrl"].endswith("/pin/123456/")


def test_pinterest_pin_resource_video_overrides_thumbnail_only_ytdlp_info(monkeypatch):
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_pinterest_public_pin_metadata", lambda _url: (
        "https://www.pinterest.com/pin/123456/",
        {"id": "123456", "images": {"orig": {"url": "https://i.pinimg.com/originals/a/b/poster.jpg", "width": 1200, "height": 800}},
         "videos": {"video_list": {"V_720P": {"url": "https://v.pinimg.com/videos/mc/clip.mp4", "height": 720}}}},
        "pin_resource",
    ))
    items = api._pinterest_media_items("https://www.pinterest.com/pin/123456/", {
        "id": "123456", "ext": "jpg", "thumbnail": "https://i.pinimg.com/736x/a/b/poster.jpg",
    })
    assert len(items) == 1 and items[0]["type"] == "video"


def test_pinterest_resolver_runs_when_ytdlp_returns_no_info(monkeypatch):
    monkeypatch.setattr(api, "_gallery_list_media", lambda _url, _platform: [])
    monkeypatch.setattr(api, "_pinterest_public_pin_metadata", lambda _url: (
        "https://www.pinterest.com/pin/123456/",
        {"id": "123456", "images": {"orig": {"url": "https://i.pinimg.com/originals/a/b/photo.jpg", "width": 1200, "height": 900}}},
        "pin_resource",
    ))
    items = api._pinterest_media_items("https://www.pinterest.com/pin/123456/", None)
    assert len(items) == 1 and items[0]["type"] == "photo"
    assert items[0]["url"].endswith("/originals/a/b/photo.jpg")


def test_pinterest_pin_resource_endpoint_is_used_before_page_fetch(monkeypatch):
    calls = []
    class Response:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = ""
        def json(self):
            return {"resource_response": {"data": {"id": "123456", "images": {
                "orig": {"url": "https://i.pinimg.com/originals/a/b/photo.jpg", "width": 1600, "height": 1200}
            }}}}
    class FakeClient:
        def __init__(self, **_kwargs): pass
        def get(self, target, **kwargs):
            calls.append((target, kwargs))
            return Response()
        def close(self): pass
    monkeypatch.setattr(api, "HAS_CURL_CFFI", False)
    monkeypatch.setattr(api.httpx, "Client", FakeClient)
    page, data, source = api._pinterest_public_pin_metadata("https://www.pinterest.com/pin/123456/")
    assert page.endswith("/pin/123456/")
    assert source == "pin_resource"
    assert data["id"] == "123456"
    assert len(calls) == 1 and "PinResource/get" in calls[0][0]
    assert calls[0][1]["params"]["data"]


def test_pinterest_embedded_redux_state_is_used_when_pin_resource_is_blocked(monkeypatch):
    pin = {"id": "123456", "images": {"orig": {"url": "https://i.pinimg.com/originals/a/b/photo.jpg", "width": 1600, "height": 1200}}}
    html = '<script id="__PWS_INITIAL_PROPS__" type="application/json">' + json.dumps({
        "initialReduxState": {"pins": {"123456": pin}}
    }) + '</script>'
    calls = []
    class Response:
        headers = {"content-type": "text/html"}
        def __init__(self, status, text="", payload=None):
            self.status_code, self.text, self.payload = status, text, payload
        def json(self): return self.payload
    class FakeClient:
        def __init__(self, **_kwargs): pass
        def get(self, target, **kwargs):
            calls.append(target)
            if "PinResource/get" in target:
                return Response(403)
            return Response(200, html)
        def close(self): pass
    monkeypatch.setattr(api, "HAS_CURL_CFFI", False)
    monkeypatch.setattr(api.httpx, "Client", FakeClient)
    page, data, source = api._pinterest_public_pin_metadata("https://www.pinterest.com/pin/123456/")
    assert source == "embedded_pin_state"
    assert data["images"]["orig"]["url"].endswith("photo.jpg")
    assert len(calls) == 2


def test_pinterest_pin_data_rejects_non_pinimg_media_host():
    data = {"id": "123456", "images": {"orig": {"url": "https://evil.example/photo.jpg", "width": 2000, "height": 2000}}}
    assert api._pinterest_pin_data_items(data, "https://www.pinterest.com/pin/123456/") == []


def test_reddit_shreddit_player_html_extracts_hls_video_without_thumbnail():
    html = '''<html><body>
      <shreddit-player src="https://v.redd.it/abc/HLSPlaylist.m3u8?token=fixture" poster="https://preview.redd.it/thumb.jpg"></shreddit-player>
    </body></html>'''
    items = api._reddit_public_media_items_from_html(html, "https://www.reddit.com/r/videos/comments/abc/title/")
    assert len(items) == 1
    assert items[0]["type"] == "video"
    assert "HLSPlaylist.m3u8" in items[0]["url"]


def test_reddit_json_fallback_parser_extracts_video_and_not_preview_photo():
    post = {
        "secure_media": {"reddit_video": {"fallback_url": "https://v.redd.it/abc/DASH_720.mp4?source=fallback"}},
        "preview": {"images": [{"source": {"url": "https://preview.redd.it/thumb.jpg", "width": 1280, "height": 720}}]},
    }
    items = api._reddit_json_media_items_from_data(post)
    assert len(items) == 1
    assert items[0]["type"] == "video"
    assert items[0]["url"].startswith("https://v.redd.it/")


def test_reddit_json_fallback_parser_extracts_ordered_gallery_photos():
    post = {
        "gallery_data": {"items": [{"media_id": "a"}, {"media_id": "b"}]},
        "media_metadata": {
            "a": {"s": {"u": "https://i.redd.it/a.jpg"}},
            "b": {"s": {"u": "https://i.redd.it/b.jpg"}},
        },
    }
    items = api._reddit_json_media_items_from_data(post)
    assert [item["url"] for item in items] == ["https://i.redd.it/a.jpg", "https://i.redd.it/b.jpg"]


def test_tiktok_preview_allows_a_video_only_stream_but_other_platforms_keep_guard():
    info = {"formats": [{
        "url": "https://cdn.example/video-only.mp4", "ext": "mp4", "height": 720,
        "vcodec": "avc1", "acodec": "none", "protocol": "https",
    }]}
    assert api._preview_url(info, "tiktok") == "https://cdn.example/video-only.mp4"
    assert api._preview_url(info, "vimeo") is None


def test_single_video_audio_download_extracts_track_when_ytdlp_returns_muxed_video(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api, "_yt_common_options", lambda _platform, _client=None: {})
    captured = {"extract": 0}

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def extract_info(self, _url, download=True):
            outtmpl = self.options["outtmpl"].replace("%(id)s", "x-video").replace("%(ext)s", "mp4")
            Path(outtmpl).write_bytes(b"fake-muxed-video")
            return {"id": "x-video", "title": "X video"}

    def extract_audio(path, max_bytes=None):
        assert max_bytes == api.MAX_FILE_BYTES
        captured["extract"] += 1
        audio = path.with_name("x-video-audio.m4a")
        audio.write_bytes(b"audio-stream")
        path.unlink(missing_ok=True)
        return audio

    monkeypatch.setattr(api, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(api, "_extract_audio_from_video_file", extract_audio)
    path, filename, _info = api._download_media_impl(
        "https://x.com/user/status/123", "audio", "best", output_format="original", audio_quality="best"
    )
    assert captured["extract"] == 1
    assert path.suffix == ".m4a"
    assert path.read_bytes() == b"audio-stream"
    assert filename.endswith(".m4a")


def test_health_reports_x_tiktok_reddit_and_pinterest_resolvers(monkeypatch):
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "test-admin-token")
    body = client.get("/api/diagnostics/health", headers={"X-Petik-Admin-Token": "test-admin-token"}).json()
    assert body["version"] == "1.33.10"
    assert body["pinterestMediaResolver"] == "gallery-dl+yt-dlp+pin-resource+embedded-redux+pinimg-direct"
    assert body["redditPublicMediaResolver"] == "gallery-dl+anonymous-page-html+old-reddit-html-best-effort+shreddit-player+post-json-best-effort+reddit-cdn"
    assert body["redditPublicDiagnostics"]["lastOutcome"] in {"not-run", "page_received", "no_media"}
    assert body["tiktokVideoOnlyPreview"] is True
    assert body["singleVideoAudioExtraction"] is True
    assert body["carouselAudioMode"] is True


def test_pinterest_single_photo_downloads_direct_from_pinimg(monkeypatch, tmp_path):
    from contextlib import contextmanager

    class FakeClient:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    class FakeResponse:
        is_success = True
        status_code = 200
        url = "https://i.pinimg.com/originals/aa/bb/photo.jpg"
        headers = {"content-type": "image/jpeg"}
        def iter_bytes(self):
            return iter([b"\xff\xd8\xff\xe0fixture-jpeg-data"])

    @contextmanager
    def fake_stream(_client, _url, _validator):
        yield FakeResponse()

    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    monkeypatch.setattr(api.httpx, "Client", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(api, "_safe_hosted_media_stream", fake_stream)
    items = [{
        "id": 1, "type": "photo", "url": "https://i.pinimg.com/originals/aa/bb/photo.jpg",
        "extension": "jpg", "filename": "foto-001.jpg",
    }]
    folder, files, failures = api._download_pinterest_media_items(
        "https://www.pinterest.com/pin/123456/", items, [1]
    )
    assert len(files) == 1
    assert files[0].suffix == ".jpg"
    assert files[0].read_bytes().startswith(b"\xff\xd8\xff")
    assert failures == []
    assert folder.exists()


def test_pinterest_gallery_endpoint_uses_pin_media_resolver(monkeypatch, tmp_path):
    no_rate_limit(monkeypatch)
    monkeypatch.setattr(api, "TEMP_ROOT", tmp_path)
    item = {"id": 1, "type": "photo", "url": "https://i.pinimg.com/originals/a/b/photo.jpg", "extension": "jpg"}
    monkeypatch.setattr(api, "_extract_info", lambda _url: {"id": "photo", "ext": "jpg"})
    monkeypatch.setattr(api, "_gallery_media_for_post", lambda _url, _platform, _info: [item])
    folder = tmp_path / "pin-download"
    folder.mkdir()
    photo = folder / "foto-001.jpg"
    photo.write_bytes(b"\xff\xd8\xffjpeg-fixture")
    monkeypatch.setattr(api, "_download_pinterest_media_items", lambda _url, _items, _indices: (folder, [photo], []))
    monkeypatch.setattr(api, "_apply_gallery_settings", lambda files, _payload: (files, []))
    monkeypatch.setattr(api, "_store_file", lambda _path, _name: "pin-photo-token")
    response = client.post("/api/gallery/download", json={
        "url": "https://www.pinterest.com/pin/123456/", "indices": [1], "mode": "video", "zip": False,
    })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["count"] == 1
    assert body["files"][0]["filename"].endswith(".jpg")


def test_spotify_and_apple_music_links_are_recognised():
    samples = {
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC": "spotify",
        "https://spotify.link/example": "spotify",
        "https://music.apple.com/us/album/example/123456789?i=987654321": "applemusic",
        "https://apple.co/example": "applemusic",
    }
    for url, expected in samples.items():
        assert api._normalise_and_validate(url)[1] == expected


def test_spotify_short_link_resolves_only_to_first_party_spotify_hosts(monkeypatch):
    calls = []

    class FakeResponse:
        def __init__(self, status_code, headers=None):
            self.status_code = status_code
            self.headers = headers or {}
            self.text = ""
        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def get(self, url):
            calls.append(url)
            if len(calls) == 1:
                return FakeResponse(302, {"location": "https://open.spotify.com/track/abc123"})
            return FakeResponse(200)

    monkeypatch.setattr(api.httpx, "Client", FakeClient)
    assert api._resolve_spotify_url("https://spotify.link/shortcode") == "https://open.spotify.com/track/abc123"
    assert len(calls) == 2


def test_spotify_oembed_metadata_is_preview_only(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            return None
        def json(self):
            return {
                "title": "Example Song",
                "thumbnail_url": "https://i.scdn.co/image/example",
                "html": '<iframe src="https://open.spotify.com/embed/track/abc123"></iframe>',
            }

    monkeypatch.setattr(api.httpx, "get", lambda *_args, **_kwargs: FakeResponse())
    result = api._inspect_payload("https://open.spotify.com/track/abc123", "spotify")
    assert result["success"] is True
    assert result["title"] == "Example Song"
    assert result["thumbnail"].startswith("https://i.scdn.co/")
    assert result["embedUrl"] == "https://open.spotify.com/embed/track/abc123"
    assert result["downloadUnavailable"] is True
    assert result["audioOptions"] == []


def test_apple_music_metadata_and_official_preview_are_read_without_full_track_download(monkeypatch):
    monkeypatch.setattr(api, "_fetch_apple_music_page", lambda url: (
        url,
        '<meta property="og:title" content="Example Album"><meta property="og:image" content="https://is1-ssl.mzstatic.com/image.jpg">',
    ))
    monkeypatch.setattr(api, "_apple_music_lookup", lambda _url: {
        "kind": "song", "trackName": "Example Song", "artistName": "Example Artist",
        "artworkUrl600": "https://is1-ssl.mzstatic.com/artwork.jpg",
        "previewUrl": "https://audio-ssl.itunes.apple.com/example-preview.m4a",
    })
    result = api._inspect_payload(
        "https://music.apple.com/us/album/example/123456789?i=987654321", "applemusic"
    )
    assert result["title"] == "Example Song"
    assert result["author"] == "Example Artist"
    assert result["directUrls"]["audio"].startswith("https://audio-ssl.itunes.apple.com/")
    assert result["downloadUnavailable"] is True
    assert result["audioOptions"] == []


def test_music_catalog_routes_do_not_offer_full_track_download(monkeypatch):
    no_rate_limit(monkeypatch)
    for url in (
        "https://open.spotify.com/track/abc123",
        "https://music.apple.com/us/album/example/123456789?i=987654321",
    ):
        response = client.post("/api/download", json={"url": url, "mode": "audio"})
        assert response.status_code == 400
        assert "file penuh" in response.json()["error"]["context"]["message"]


def test_file_endpoint_always_emits_attachment_disposition(tmp_path):
    file_path = tmp_path / "foto-pin.jpg"
    file_path.write_bytes(b"\xff\xd8\xfffixture")
    api.active_files["attachment-test-token"] = (file_path, "foto-pin.jpg", api.time.time() + 120)
    response = client.get("/api/file/attachment-test-token")
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "filename*=UTF-8''foto-pin.jpg" in response.headers["content-disposition"]
    assert response.headers["content-type"].startswith("image/jpeg")
    api.active_files.pop("attachment-test-token", None)


def test_reddit_json_media_parser_keeps_real_gallery_photos_with_video_but_not_video_thumbnail():
    post = {
        "secure_media": {"reddit_video": {"fallback_url": "https://v.redd.it/abc/DASH_720.mp4?source=fallback"}},
        "preview": {"images": [{"source": {"url": "https://preview.redd.it/video-thumb.jpg"}}]},
        "gallery_data": {"items": [{"media_id": "photo1"}]},
        "media_metadata": {"photo1": {"s": {"u": "https://i.redd.it/actual-photo.jpg"}}},
    }
    items = api._reddit_json_media_items_from_data(post)
    assert [item["type"] for item in items] == ["video", "photo"]
    assert items[1]["url"] == "https://i.redd.it/actual-photo.jpg"


def test_health_reports_music_catalog_metadata_support():
    body = client.get("/health").json()
    assert "spotify" in body["services"]
    assert "applemusic" in body["services"]
    assert body["musicLinkMetadata"]["spotify"].startswith("official-oembed")



def test_reddit_public_page_tries_old_reddit_html_after_main_host_block(monkeypatch):
    calls = []

    class Response:
        def __init__(self, status_code, text="", headers=None):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {"content-type": "text/html"}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass
        def get(self, target):
            calls.append(target)
            if "www.reddit.com" in target:
                return Response(403)
            return Response(200, '<meta property="og:video" content="https://v.redd.it/example/DASH_720.mp4">')
        def close(self):
            pass

    monkeypatch.setattr(api, "HAS_CURL_CFFI", False)
    monkeypatch.setattr(api.httpx, "Client", FakeClient)
    final_url, html = api._reddit_public_page("https://www.reddit.com/r/videos/comments/abc/title/")
    assert "old.reddit.com" in final_url
    assert "og:video" in html
    assert len(calls) == 2


def test_health_describes_reddit_anonymous_limits_without_auth_bypass():
    body = client.get("/health").json()
    assert "no login/cookie bypass" in body["redditAnonymousAccessPolicy"]


def test_v132_body_limit_413_and_post_root_music_guard_and_progress_ratelimit(monkeypatch):
    no_rate_limit(monkeypatch)
    # 1. POST body > 64 KB rejected with HTTP 413 clean Indonesian JSON
    oversized = '{"url":"https://youtu.be/abcdefghijk","pad":"' + ("x" * (66 * 1024)) + '"}'
    r413 = client.post("/api/inspect", content=oversized.encode("utf-8"), headers={"Content-Type": "application/json"})
    assert r413.status_code == 413
    assert r413.json()["error"]["code"] == "error.api.request.too_large"
    assert r413.headers.get("cross-origin-resource-policy") == "cross-origin"

    # 2. Invalid JSON triggers clean Indonesian RequestValidationError handler (422)
    r422 = client.post("/api/inspect", content=b"{bad json", headers={"Content-Type": "application/json"})
    assert r422.status_code == 422
    assert r422.json()["error"]["code"] == "error.api.request.invalid"

    # 3. Cobalt-compatible POST / rejects Spotify & Apple Music catalog URLs with 400
    for url in (
        "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
        "https://music.apple.com/us/album/demo/123456?i=7890",
    ):
        rm = client.post("/", json={"url": url})
        assert rm.status_code == 400
        assert rm.json()["error"]["code"] == "error.api.music.metadata_only"

    # 4. /api/diagnostics/health and /health?detail=1 fail closed (503 when unset, 403 when wrong, 200 when valid)
    monkeypatch.delenv("YOUTUBE_RESTART_TOKEN", raising=False)
    assert client.get("/api/diagnostics/health").status_code == 503
    assert client.get("/health", params={"detail": 1}).status_code == 503
    monkeypatch.setenv("YOUTUBE_RESTART_TOKEN", "diag-secret")
    assert client.get("/api/diagnostics/health").status_code == 403
    assert client.get("/health", params={"detail": 1}, headers={"X-Petik-Admin-Token": "wrong"}).status_code == 403
    ok_diag = client.get("/health", params={"detail": 1}, headers={"X-Petik-Admin-Token": "diag-secret"})
    assert ok_diag.status_code == 200 and "youtubeDiagnostics" in ok_diag.json()

    # 5. /api/progress enforces light rate limit
    monkeypatch.setattr(api, "_progress_rate_limited", lambda _k: True)
    rp = client.get("/api/progress", params={"url": "https://youtu.be/abcdefghijk"})
    assert rp.status_code == 429
    assert rp.json()["error"]["code"] == "error.api.rate.limit"

