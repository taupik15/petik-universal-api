"""Unit tests for v1.31.1 generic public web video extractor & SSRF protection.

Run: python3 -m unittest tests.test_generic_web
"""
from __future__ import annotations

import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_youtube_recovery import _install_stubs

_install_stubs()
import app as api  # noqa: E402


class GenericWebTests(unittest.TestCase):
    def setUp(self):
        self._orig_role = api.SERVICE_ROLE
        api.SERVICE_ROLE = "social"

    def tearDown(self):
        api.SERVICE_ROLE = self._orig_role

    def test_version_and_services(self):
        self.assertEqual(api.APP_VERSION, "1.33.11")
        self.assertIn("web", api.ALL_SERVICES)

    def test_public_web_url_accepted_on_social_and_all(self):
        for role in ("social", "all"):
            api.SERVICE_ROLE = role
            url, platform = api._normalise_and_validate("https://example.org/watch/abc123")
            self.assertEqual(platform, "web")
            self.assertEqual(url, "https://example.org/watch/abc123")
            url2, platform2 = api._normalise_and_validate("https://media.example.org/clips/demo.mp4")
            self.assertEqual(platform2, "web")
            self.assertEqual(url2, "https://media.example.org/clips/demo.mp4")

    def test_public_web_url_rejected_on_youtube_role(self):
        api.SERVICE_ROLE = "youtube"
        with self.assertRaises(ValueError):
            api._normalise_and_validate("https://streamable.com/abc123")
        _, p = api._normalise_and_validate("https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(p, "youtube")

    def test_ssrf_static_blocks_private_local_ports_and_schemes(self):
        blocked = [
            "http://127.0.0.1/video.mp4",
            "http://[::1]/video.mp4",
            "http://10.0.0.5/video.mp4",
            "http://172.16.0.9/video.mp4",
            "http://192.168.1.1/video.mp4",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/test",
            "https://service.internal/video",
            "https://printer.local/video",
            "https://intranet/video",
            "https://example.com:8443/video.mp4",
            "https://example.com:4416/ping",
            "https://user:pass@example.com/video.mp4",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://example.com/video.mp4",
        ]
        for bad in blocked:
            with self.assertRaises(ValueError, msg=f"Should have blocked {bad}"):
                api._normalise_and_validate(bad)

    def test_dns_ssrf_blocks_private_resolution(self):
        fake_private = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        with mock.patch.object(api.socket, "getaddrinfo", return_value=fake_private):
            with self.assertRaises(ValueError):
                api._assert_public_host_dns("https://rebind.example.org/video.mp4")

    def test_dns_ssrf_allows_global_ip(self):
        fake_public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(api.socket, "getaddrinfo", return_value=fake_public):
            api._assert_public_host_dns("https://example.org/video.mp4")

    def test_web_enables_generic_impersonate_when_curl_cffi_available(self):
        orig = api.HAS_CURL_CFFI
        try:
            api.HAS_CURL_CFFI = True
            opts = api._yt_common_options("web")
            self.assertEqual(opts.get("extractor_args", {}).get("generic", {}).get("impersonate"), [""])
            self.assertIn("impersonate", opts)
            api.HAS_CURL_CFFI = False
            opts2 = api._yt_common_options("web")
            self.assertNotIn("extractor_args", opts2)
            self.assertNotIn("impersonate", opts2)
        finally:
            api.HAS_CURL_CFFI = orig

    def test_web_cloudflare_error_message(self):
        import json as _json
        resp = api._extract_error(RuntimeError("ERROR: [generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge"), "web")
        self.assertEqual(resp.status_code, 502)
        payload = resp.content if hasattr(resp, "content") else _json.loads(resp.body.decode("utf-8"))
        self.assertEqual(payload["error"]["code"], "error.api.web.cloudflare")
        self.assertIn("Cloudflare", payload["error"]["context"]["message"])

    def test_dailymotion_impersonate_and_hls_options_without_vcodec(self):
        orig = api.HAS_CURL_CFFI
        try:
            api.HAS_CURL_CFFI = True
            opts = api._yt_common_options("dailymotion")
            self.assertIn("impersonate", opts)
            self.assertNotIn("extractor_args", opts)
        finally:
            api.HAS_CURL_CFFI = orig
        info = {
            "id": "xbzm3pu",
            "title": "Dailymotion HLS sample",
            "formats": [
                {"format_id": "hls-480", "ext": "mp4", "protocol": "m3u8_native", "height": 480, "vcodec": None, "acodec": None},
                {"format_id": "hls-720", "ext": "mp4", "protocol": "m3u8_native", "height": 720, "vcodec": None, "acodec": None},
            ],
        }
        vopts, aopts = api._available_options(info, "dailymotion")
        self.assertEqual([item["id"] for item in vopts], ["max", "720", "480"])
        self.assertTrue(len(aopts) >= 1)

    def test_social_info_cache_reused_by_extract_and_download(self):
        url = "https://www.dailymotion.com/video/xbvlvs2"
        api.SOCIAL_INFO_CACHE.clear()
        fake_info = {"id": "xbvlvs2", "title": "Sample DM", "formats": [{"format_id": "hls-480", "ext": "mp4", "height": 480}]}
        with mock.patch.object(api, "_extract_info_impl", return_value=fake_info) as m_extract:
            first = api._extract_info(url)
            second = api._extract_info(url)
            self.assertEqual(first["id"], "xbvlvs2")
            self.assertEqual(second["id"], "xbvlvs2")
            self.assertEqual(m_extract.call_count, 1)
        captured = {}
        def fake_impl(u, mode, quality, reuse_info=None, output_format="original", audio_quality="best"):
            captured["reuse_info"] = reuse_info
            return Path("/tmp/fake.mp4"), "fake.mp4", fake_info
        with mock.patch.object(api, "_download_media_impl", side_effect=fake_impl):
            api._download_media(url, "audio", "best")
        self.assertIsNotNone(captured.get("reuse_info"))
        self.assertEqual(captured["reuse_info"]["id"], "xbvlvs2")
        api.SOCIAL_INFO_CACHE.clear()

    def test_prepare_reuse_info_strips_inspect_selected_keys(self):
        raw = {
            "id": "xbvlvs2",
            "title": "Sample DM",
            "format_id": "hls-720",
            "requested_formats": [{"format_id": "hls-720"}],
            "requested_downloads": [{"filepath": "/tmp/a.mp4"}],
            "url": "https://cdn.example/video.m3u8",
            "formats": [{"format_id": "hls-480", "ext": "mp4", "height": 480}],
        }
        cleaned = api._prepare_reuse_info(raw)
        self.assertIn("formats", cleaned)
        self.assertNotIn("requested_formats", cleaned)
        self.assertNotIn("requested_downloads", cleaned)
        self.assertNotIn("format_id", cleaned)
        self.assertNotIn("url", cleaned)
        # Original dict must remain untouched
        self.assertIn("requested_formats", raw)

    def test_preview_hls_url_and_direct_tunnel_passthrough(self):
        info = {
            "id": "xbvlvs2",
            "formats": [
                {"format_id": "hls-1080", "ext": "mp4", "protocol": "m3u8_native", "height": 1080, "url": "https://cdn.dmcdn.net/1080.m3u8"},
                {"format_id": "hls-720", "ext": "mp4", "protocol": "m3u8_native", "height": 720, "url": "https://cdn.dmcdn.net/720.m3u8"},
                {"format_id": "hls-480", "ext": "mp4", "protocol": "m3u8_native", "height": 480, "url": "https://cdn.dmcdn.net/480.m3u8"},
            ],
        }
        self.assertIsNone(api._preview_url(info, "dailymotion"))
        self.assertEqual(api._preview_hls_url(info, "dailymotion"), "https://cdn.dmcdn.net/720.m3u8")
        self.assertTrue(api._is_direct_preview_stream_url("https://rue-cobalt.xenon.zone/tunnel?id=abc123", "web"))
        self.assertTrue(api._is_direct_preview_stream_url("https://cdn.example.com/video/clip.mp4", "web"))
        self.assertFalse(api._is_direct_preview_stream_url("https://example.com/watch?v=1", "web"))
        self.assertFalse(api._is_direct_preview_stream_url("https://www.dailymotion.com/video/xbvlvs2", "dailymotion"))

    def test_known_platforms_unchanged(self):
        self.assertEqual(api._normalise_and_validate("https://www.instagram.com/p/ABC/")[1], "instagram")
        self.assertEqual(api._normalise_and_validate("https://www.tiktok.com/@a/video/1")[1], "tiktok")
        self.assertEqual(api._normalise_and_validate("https://vimeo.com/123456")[1], "vimeo")

    def test_oversized_web_video_audio_falls_back_to_streaming_extraction(self):
        info = {
            "id": "ebe54aku",
            "title": "Vinland Episode",
            "url": "https://pixeldrain.com/api/file/ebe54aku",
            "filesize": 320 * 1024 * 1024,
            "http_headers": {"User-Agent": "TestUA"},
        }
        stream_url, headers = api._pick_remote_web_audio_source(info)
        self.assertEqual(stream_url, "https://pixeldrain.com/api/file/ebe54aku")
        self.assertEqual(headers.get("User-Agent"), "TestUA")
        self.assertEqual(api._info_estimated_filesize(info), 320 * 1024 * 1024)

        called = {}

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, _url, download=True):
                # Simulate yt-dlp skipping download because filesize > max_filesize (0 files written)
                return dict(info)

        def fake_stream_extract(s_url, job_dir, *, headers=None, max_bytes=None):
            called["url"] = s_url
            called["max_bytes"] = max_bytes
            out = job_dir / "web-stream-audio.m4a"
            out.write_bytes(b"fake-m4a-audio")
            return out

        orig_ydl = api.YoutubeDL
        orig_res = api._resolve_safe_web_url
        orig_ext = api._extract_audio_from_remote_web_url
        api.YoutubeDL = FakeYdl
        api._resolve_safe_web_url = lambda u: u
        api._extract_audio_from_remote_web_url = fake_stream_extract
        try:
            path, filename, _ = api._download_media_impl(
                "https://pixeldrain.com/u/ebe54aku", "audio", "best"
            )
            self.assertEqual(called["url"], "https://pixeldrain.com/api/file/ebe54aku")
            self.assertEqual(called["max_bytes"], api.MAX_FILE_BYTES)
            self.assertTrue(path.exists())
            self.assertTrue(filename.endswith(".m4a"))
            path.unlink(missing_ok=True)
        finally:
            api.YoutubeDL = orig_ydl
            api._resolve_safe_web_url = orig_res
            api._extract_audio_from_remote_web_url = orig_ext

    def test_web_html_media_scanner_extracts_video_and_hls(self):
        sample_html = """
        <html><head>
          <title>Anime Episode 1</title>
          <meta property="og:image" content="https://cdn.anime.example/thumb.jpg">
        </head><body>
          <video controls><source src="/streams/ep1.mp4" type="video/mp4"></video>
          <script>var hls = "https://cdn.anime.example/live/ep1.m3u8?token=abc";</script>
        </body></html>
        """
        info = api._parse_web_html_media(sample_html, "https://anime.example/watch/ep1")
        self.assertIsNotNone(info)
        self.assertEqual(info["title"], "Anime Episode 1")
        self.assertEqual(info["url"], "https://anime.example/streams/ep1.mp4")
        self.assertEqual(len(info["formats"]), 2)
        self.assertEqual(info["formats"][1]["protocol"], "m3u8_native")
        self.assertEqual(info["_petik_fallback"], "web_html_scanner")

    def test_web_iframe_depth2_blogger_and_outer_meta_preserved(self):
        episode_html = """
        <html><head>
          <title>Tokyo Episode 10 Sub Indo</title>
          <meta property="og:image" content="https://img.example/ep10.jpg">
        </head><body>
          <iframe src="https://ads.googlesyndication.com/frame.html"></iframe>
          <div id="embed_holder">
            <iframe src="https://streamwrap.example/embed/abc123" allowfullscreen></iframe>
          </div>
        </body></html>
        """
        wrapper_html = """
        <html><head><title>Player</title></head><body>
          <iframe src="https://www.blogger.com/video.g?token=XYZ123" allowfullscreen></iframe>
        </body></html>
        """
        blogger_html = r"""
        <html><head><title>video.g</title></head><body>
          <script>var VIDEO_CONFIG = {"streams":[{"play_url":"https:\/\/cdn.googlevideo.example\/videoplayback?id=1\u0026mime=video\/mp4","format_id":22}]};</script>
        </body></html>
        """
        pages = {
            "https://portal.example/episode/ep-10/": ("html", episode_html, "https://portal.example/episode/ep-10/"),
            "https://streamwrap.example/embed/abc123": ("html", wrapper_html, "https://streamwrap.example/embed/abc123"),
            "https://www.blogger.com/video.g?token=XYZ123": ("html", blogger_html, "https://www.blogger.com/video.g?token=XYZ123"),
        }
        fake_public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch.object(api.socket, "getaddrinfo", return_value=fake_public), \
             mock.patch.object(api, "_fetch_public_web_html", side_effect=lambda u, **kw: pages.get(u)), \
             mock.patch.object(api, "_try_ytdlp_embed_extract", return_value=None):
            info = api._try_web_html_extract("https://portal.example/episode/ep-10/")
        self.assertIsNotNone(info)
        self.assertEqual(info["title"], "Tokyo Episode 10 Sub Indo")
        self.assertEqual(info["thumbnail"], "https://img.example/ep10.jpg")
        self.assertEqual(info["url"], "https://cdn.googlevideo.example/videoplayback?id=1&mime=video/mp4")
        self.assertEqual(info["formats"][0]["height"], 720)
        self.assertEqual(info["formats"][0]["http_headers"]["Referer"], "https://www.blogger.com/video.g?token=XYZ123")
        self.assertEqual(info["_petik_fallback"], "web_iframe_scanner")

    def test_web_base64_iframe_and_packed_js_unpacker(self):
        import base64
        b64_iframe = base64.b64encode(b'<iframe src="https://player.example/v/777" allowfullscreen></iframe>').decode()
        outer_html = f'<html><title>Mirror Episode</title><option value="{b64_iframe}">Mirror 720p</option></html>'
        cands = api._extract_web_iframe_candidates(outer_html, "https://portal.example/watch/1")
        self.assertEqual(cands, ["https://player.example/v/777"])

        packed = (
            "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p;}"
            "('0({1:\"2://3.4/5/6.7\"})',8,8,'jwplayer|file|https|cdn|video|hls|ep7|m3u8'.split('|'),0,{}))"
        )
        info = api._parse_web_html_media(f"<html><title>Packed</title><script>{packed}</script></html>", "https://player.example/v/777")
        self.assertIsNotNone(info)
        self.assertEqual(info["url"], "https://cdn.video/hls/ep7.m3u8")
        self.assertEqual(info["formats"][0]["protocol"], "m3u8_native")

    def test_web_direct_mirror_link_and_download_fallback(self):
        page_html = """
        <html><head><title>Episode Mirror Page</title></head><body>
          <a href="https://example.org/about">About</a>
          <a href="https://pixeldrain.com/u/abc12345">Pdrain 720p</a>
        </body></html>
        """
        links = api._extract_web_direct_host_links(page_html, "https://portal.example/ep/1")
        self.assertEqual(links, ["https://pixeldrain.com/u/abc12345"])

        fake_public = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        mirror_info = {
            "id": "abc12345",
            "title": "Mirror",
            "url": "https://pixeldrain.com/api/file/abc12345",
            "ext": "mp4",
            "formats": [{"format_id": "pd-1", "url": "https://pixeldrain.com/api/file/abc12345", "ext": "mp4"}],
        }
        with mock.patch.object(api.socket, "getaddrinfo", return_value=fake_public), \
             mock.patch.object(api, "_fetch_public_web_html", return_value=("html", page_html, "https://portal.example/ep/1")), \
             mock.patch.object(api, "_try_ytdlp_embed_extract", return_value=mirror_info):
            resolved = api._try_web_html_extract("https://portal.example/ep/1")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["url"], "https://pixeldrain.com/api/file/abc12345")
        self.assertEqual(resolved["_petik_fallback"], "web_mirror_ytdlp")

    def test_web_cloudflare_challenge_detection(self):
        self.assertTrue(api._is_cloudflare_challenge_response(403, {"cf-mitigated": "challenge"}, "<html>Just a moment...</html>"))
        self.assertFalse(api._is_cloudflare_challenge_response(200, {}, "<html><title>Normal</title></html>"))

    def test_youtube_size_limit_does_not_retry_into_antibot_error(self):
        api.SERVICE_ROLE = "youtube"
        calls = {"count": 0}
        oversized_info = {
            "id": "0RiJKFjcHzM",
            "title": "Long Movie",
            "filesize": 1500 * 1024 * 1024,
            "formats": [{"format_id": "22", "ext": "mp4", "filesize": 1500 * 1024 * 1024, "url": "https://rr1.googlevideo.com/videoplayback"}],
        }

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def process_ie_result(self, info, download=True):
                calls["count"] += 1
                return dict(oversized_info)
            def extract_info(self, url, download=True):
                calls["count"] += 1
                raise RuntimeError("Sign in to confirm you're not a bot")

        orig_ydl = api.YoutubeDL
        api.YoutubeDL = FakeYdl
        try:
            with self.assertRaises(RuntimeError) as ctx:
                api._download_media_impl(
                    "https://youtu.be/0RiJKFjcHzM", "video", "max", reuse_info=dict(oversized_info)
                )
            self.assertEqual(calls["count"], 1)
            self.assertIn("melebihi batas server", str(ctx.exception))
        finally:
            api.YoutubeDL = orig_ydl

    def test_oversized_pixeldrain_web_video_uses_zero_disk_direct_stream_tunnel(self):
        api.SERVICE_ROLE = "social"
        pixeldrain_info = {
            "id": "wdnE1vye",
            "title": "wdnE1vye",
            "ext": "mp4",
            "url": "https://pixeldrain.com/api/file/wdnE1vye",
        }

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=True):
                # Simulates yt-dlp skipping download because file > max_filesize (140 MB)
                return dict(pixeldrain_info)

        orig_ydl = api.YoutubeDL
        orig_probe = api._probe_remote_stream_head
        api.YoutubeDL = FakeYdl
        api._probe_remote_stream_head = lambda stream_url, headers=None: {
            "url": stream_url,
            "headers": {"User-Agent": "Petik-Test"},
            "content_type": "video/mp4",
            "content_length": 430 * 1024 * 1024,
            "accept_ranges": "bytes",
        }
        try:
            path, filename, info = api._download_media_impl(
                "https://pixeldrain.com/u/wdnE1vye", "video", "max", output_format="original"
            )
            self.assertIsNone(path)
            self.assertTrue(filename.endswith(".mp4"))
            self.assertIn("_petik_direct_stream", info)
            self.assertEqual(info["_petik_direct_stream"]["content_length"], 430 * 1024 * 1024)
            token = api._store_stream(info["_petik_direct_stream"], filename)
            self.assertIn(token, api.active_streams)
            api.active_streams.pop(token, None)
        finally:
            api.YoutubeDL = orig_ydl
            api._probe_remote_stream_head = orig_probe

    def test_oversized_pixeldrain_video_with_transcode_reports_honest_size_limit(self):
        api.SERVICE_ROLE = "social"
        pixeldrain_info = {
            "id": "wdnE1vye",
            "title": "wdnE1vye",
            "ext": "mp4",
            "url": "https://pixeldrain.com/api/file/wdnE1vye",
        }

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=True):
                return dict(pixeldrain_info)

        orig_ydl = api.YoutubeDL
        orig_probe = api._probe_remote_stream_head
        api.YoutubeDL = FakeYdl
        api._probe_remote_stream_head = lambda stream_url, headers=None: {
            "url": stream_url,
            "headers": {},
            "content_type": "video/mp4",
            "content_length": 430 * 1024 * 1024,
            "accept_ranges": "bytes",
        }
        try:
            with self.assertRaises(RuntimeError) as ctx:
                api._download_media_impl(
                    "https://pixeldrain.com/u/wdnE1vye", "video", "720", output_format="original"
                )
            self.assertIn("melebihi batas server", str(ctx.exception))
            self.assertNotIn("berkas media tidak terbentuk", str(ctx.exception))
        finally:
            api.YoutubeDL = orig_ydl
            api._probe_remote_stream_head = orig_probe

    def test_pick_remote_web_video_source_rejects_hls_and_dash(self):
        hls_info = {"url": "https://cdn.example.com/live/index.m3u8", "protocol": "m3u8_native"}
        self.assertEqual(api._pick_remote_web_video_source(hls_info), ("", {}))
        mp4_info = {"url": "https://pixeldrain.com/api/file/wdnE1vye", "protocol": "https"}
        picked_url, _ = api._pick_remote_web_video_source(mp4_info)
        self.assertEqual(picked_url, "https://pixeldrain.com/api/file/wdnE1vye")

    def test_social_default_concurrency_and_public_capacity_state(self):
        self.assertEqual(api._role_limits("social", {})["max_concurrent_downloads"], 2)
        self.assertEqual(api._role_limits("youtube", {})["max_concurrent_downloads"], 1)
        orig_mem = api._memory_pressure_high
        try:
            api._memory_pressure_high = lambda threshold=0.80: True
            pub = api._public_health_payload()
            self.assertEqual(pub["requestCapacity"]["capacityState"], "high_memory")
            self.assertNotIn("memory", pub)
            api._memory_pressure_high = lambda threshold=0.80: False
            pub2 = api._public_health_payload()
            self.assertIn(pub2["requestCapacity"]["capacityState"], {"ok", "busy"})
        finally:
            api._memory_pressure_high = orig_mem

    def test_youtube_stale_cookie_falls_back_to_cookieless_clients(self):
        self.assertTrue(api._youtube_should_fallback("ERROR: [youtube] zm67WZRc_nA: The page needs to be reloaded."))
        seen_cookiefiles = []

        class FakeYdl:
            def __init__(self, opts):
                self.opts = opts
                seen_cookiefiles.append("cookiefile" in opts)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def extract_info(self, url, download=False):
                if "cookiefile" in self.opts:
                    raise RuntimeError("ERROR: [youtube] zm67WZRc_nA: The page needs to be reloaded.")
                return {
                    "id": "zm67WZRc_nA",
                    "title": "Test Video",
                    "formats": [{"format_id": "18", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a", "url": "https://rr1.googlevideo.com/videoplayback"}],
                }

        orig_ydl = api.YoutubeDL
        orig_cfg = api._youtube_cookie_configured
        orig_cf = api._youtube_cookies_file
        orig_pause = api._youtube_fallback_pause
        api.SERVICE_ROLE = "youtube"
        api.YoutubeDL = FakeYdl
        api._youtube_cookie_configured = lambda: True
        api._youtube_cookies_file = lambda: "/tmp/fake-yt-cookies.txt"
        api._youtube_fallback_pause = lambda: None
        try:
            info = api._extract_info_impl("https://youtu.be/zm67WZRc_nA")
            self.assertTrue(info.get("_petik_youtube_cookieless"))
            self.assertIn(True, seen_cookiefiles)
            self.assertIn(False, seen_cookiefiles)
        finally:
            api.YoutubeDL = orig_ydl
            api._youtube_cookie_configured = orig_cfg
            api._youtube_cookies_file = orig_cf
            api._youtube_fallback_pause = orig_pause


if __name__ == "__main__":
    unittest.main()
