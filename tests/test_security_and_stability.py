"""Regression tests for Paket 1-3 security, COEP/CORP, MIME, and stability hardening.

Runs offline via unittest (using the same FastAPI stub pattern as test_youtube_recovery.py)
as well as under pytest when real FastAPI is installed.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import test_youtube_recovery as _boot  # ensures stubs are loaded if offline

api = _boot.api


class _FakeReq:
    def __init__(self, headers=None, host="127.0.0.1"):
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.client = SimpleNamespace(host=host)
        self.url = SimpleNamespace(netloc="petik-api.onrender.com")


class TestCorpAndMime(unittest.TestCase):
    def test_corp_asgi_middleware_injects_header(self):
        sent = []

        async def dummy_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b"{}"})

        mw = api._CorpHeaderMiddleware(dummy_app)

        async def run():
            await mw({"type": "http"}, None, lambda m: sent.append(m) or asyncio.sleep(0))

        asyncio.run(run())
        start_headers = dict((k.lower(), v) for k, v in sent[0]["headers"])
        self.assertEqual(start_headers.get(b"cross-origin-resource-policy"), b"cross-origin")

    def test_file_media_types_cover_audio_and_video(self):
        self.assertEqual(api._FILE_MEDIA_TYPES[".m4a"], "audio/mp4")
        self.assertEqual(api._FILE_MEDIA_TYPES[".wav"], "audio/wav")
        self.assertEqual(api._FILE_MEDIA_TYPES[".flac"], "audio/flac")
        self.assertEqual(api._FILE_MEDIA_TYPES[".webm"], "video/webm")
        self.assertEqual(api._FILE_MEDIA_TYPES[".mov"], "video/quicktime")

    def test_expired_file_response_escapes_html_and_sets_corp(self):
        req = _FakeReq({"accept": "text/html"})
        resp = api._expired_file_response(req, "<script>alert(1)</script>", 410)
        self.assertEqual(resp.status_code, 410)
        self.assertEqual(resp.headers.get("Cross-Origin-Resource-Policy"), "cross-origin")
        body = resp.content if hasattr(resp, "content") else resp.body.decode("utf-8")
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)


class TestSecurityAndStability(unittest.TestCase):
    def test_client_key_ignores_spoofed_cf_connecting_ip_by_default(self):
        req = _FakeReq({"cf-connecting-ip": "1.2.3.4", "x-forwarded-for": "9.9.9.9, 8.8.8.8"})
        self.assertEqual(api._client_key(req), "8.8.8.8")

    def test_public_ip_rejects_multicast_private_loopback(self):
        self.assertFalse(api._is_public_ip(ipaddress.ip_address("224.0.0.1")))
        self.assertFalse(api._is_public_ip(ipaddress.ip_address("127.0.0.1")))
        self.assertFalse(api._is_public_ip(ipaddress.ip_address("10.0.0.1")))
        self.assertFalse(api._is_public_ip(ipaddress.ip_address("::1")))
        self.assertTrue(api._is_public_ip(ipaddress.ip_address("8.8.8.8")))

    def test_safe_preview_url_blocks_non_standard_ports_and_local_suffixes(self):
        self.assertIsNone(api._safe_preview_url("https://example.com:8443/v.mp4"))
        self.assertIsNone(api._safe_preview_url("https://nas.lan/v.mp4"))
        self.assertIsNone(api._safe_preview_url("https://224.0.0.1/v.mp4"))
        self.assertEqual(api._safe_preview_url("https://cdn.example.com/v.mp4"), "https://cdn.example.com/v.mp4")

    def test_restart_fails_closed_when_token_configured(self):
        orig_token = os.environ.get("YOUTUBE_RESTART_TOKEN")
        orig_role = api.SERVICE_ROLE
        try:
            os.environ["YOUTUBE_RESTART_TOKEN"] = "secret-token-123"
            api.SERVICE_ROLE = "youtube"
            req = _FakeReq({"origin": "https://taupik15.github.io"})
            resp = api.restart_youtube_service(req)
            self.assertEqual(resp.status_code, 403)
        finally:
            api.SERVICE_ROLE = orig_role
            if orig_token is None:
                os.environ.pop("YOUTUBE_RESTART_TOKEN", None)
            else:
                os.environ["YOUTUBE_RESTART_TOKEN"] = orig_token

    def test_compact_info_strips_bulky_keys_and_preserves_formats(self):
        raw = {
            "id": "abc", "title": "Demo", "formats": [{"format_id": "18"}],
            "automatic_captions": {"en": [{"url": "huge"}]},
            "subtitles": {"id": [{"url": "huge"}]},
            "heatmap": [{"start_time": 0}],
            "comments": [{"text": "hi"}],
        }
        compact = api._compact_info_for_cache(raw)
        self.assertEqual(compact["id"], "abc")
        self.assertEqual(len(compact["formats"]), 1)
        for bulky in ("automatic_captions", "subtitles", "heatmap", "comments"):
            self.assertNotIn(bulky, compact)

    def test_youtube_cookie_file_survives_concurrent_cleanup(self):
        orig_b64 = os.environ.get("YOUTUBE_COOKIES_B64")
        sample = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tf6=400\n"
        os.environ["YOUTUBE_COOKIES_B64"] = base64.b64encode(sample.encode("utf-8")).decode("ascii")
        try:
            with api.YOUTUBE_COOKIE_LOCK:
                api._YOUTUBE_COOKIE_USERS.clear()
            path_main = api._youtube_cookies_file()
            self.assertIsNotNone(path_main)
            self.assertTrue(Path(path_main).is_file())

            def worker_thread():
                api._youtube_cookies_file()
                api._cleanup_youtube_cookie_file()

            t = threading.Thread(target=worker_thread)
            t.start()
            t.join()
            # Main thread still holds a reference, so cookie file must still exist!
            self.assertTrue(Path(path_main).is_file())
            api._cleanup_youtube_cookie_file()
            self.assertFalse(Path(path_main).is_file())
        finally:
            if orig_b64 is None:
                os.environ.pop("YOUTUBE_COOKIES_B64", None)
            else:
                os.environ["YOUTUBE_COOKIES_B64"] = orig_b64

    def test_preview_slots_not_leaked_when_upstream_close_raises(self):
        sem = threading.BoundedSemaphore(2)
        orig_sem = api.preview_slots
        orig_src = api._preview_source
        orig_dns = api._assert_public_host_dns
        orig_opener = api.urllib.request.build_opener

        class _BadCloseUpstream:
            status = 200
            headers = {"Content-Type": "video/mp4"}
            def read(self, n): return b""
            def close(self): raise OSError("broken pipe")

        class _FakeOpener:
            def open(self, req, timeout=30): return _BadCloseUpstream()

        api.preview_slots = sem
        api._preview_source = lambda u: ("https://cdn.example.com/v.mp4", {})
        api._assert_public_host_dns = lambda u: None
        api.urllib.request.build_opener = lambda *a, **k: _FakeOpener()
        try:
            req = _FakeReq()
            resp = api.preview_media(req, "https://www.tiktok.com/@u/video/1234567890")
            # Consume stream generator (handles both stubbed .content and real FastAPI .body_iterator)
            if hasattr(resp, "body_iterator"):
                async def _drain():
                    async for _chunk in resp.body_iterator:
                        pass
                asyncio.run(_drain())
            elif hasattr(resp, "content") and hasattr(resp.content, "__iter__"):
                list(resp.content)
            self.assertEqual(sem._value, 2)
        finally:
            api.preview_slots = orig_sem
            api._preview_source = orig_src
            api._assert_public_host_dns = orig_dns
            api.urllib.request.build_opener = orig_opener


class TestV132Hardening(unittest.TestCase):
    def _resp_json(self, resp):
        import json as _json
        if hasattr(resp, "body"):
            return _json.loads(resp.body.decode("utf-8"))
        return resp.content

    def test_restart_fails_closed_503_when_token_unset(self):
        orig_token = os.environ.pop("YOUTUBE_RESTART_TOKEN", None)
        orig_role = api.SERVICE_ROLE
        try:
            api.SERVICE_ROLE = "youtube"
            req = _FakeReq({"origin": "https://taupik15.github.io"})
            resp = api.restart_youtube_service(req)
            self.assertEqual(resp.status_code, 503)
            payload = self._resp_json(resp)
            self.assertEqual(payload["error"]["code"], "restart.disabled")
            self.assertIn("token administrasi belum dikonfigurasi", payload["error"]["context"]["message"])
        finally:
            api.SERVICE_ROLE = orig_role
            if orig_token is not None:
                os.environ["YOUTUBE_RESTART_TOKEN"] = orig_token

    def test_body_size_limit_middleware_rejects_over_64kb_with_413(self):
        sent = []

        async def dummy_app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        mw = api._BodySizeLimitMiddleware(dummy_app, max_bytes=64 * 1024)

        async def _send(msg):
            sent.append(msg)

        # Case 1: Content-Length header exceeds limit
        asyncio.run(mw(
            {"type": "http", "method": "POST", "headers": [(b"content-length", str(65 * 1024).encode())]},
            None,
            _send,
        ))
        self.assertEqual(sent[0]["status"], 413)
        import json as _json
        body = _json.loads(sent[1]["body"].decode("utf-8"))
        self.assertEqual(body["error"]["code"], "error.api.request.too_large")
        self.assertIn("maksimal", body["error"]["context"]["message"].lower())

        # Case 2: Streamed chunked body without Content-Length exceeds limit
        sent.clear()
        chunks = [
            {"type": "http.request", "body": b"a" * (40 * 1024), "more_body": True},
            {"type": "http.request", "body": b"b" * (30 * 1024), "more_body": False},
        ]

        async def fake_receive():
            return chunks.pop(0) if chunks else {"type": "http.request", "body": b"", "more_body": False}

        async def reader_app(scope, receive, send):
            while True:
                msg = await receive()
                if not msg.get("more_body"):
                    break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        mw2 = api._BodySizeLimitMiddleware(reader_app, max_bytes=64 * 1024)
        asyncio.run(mw2({"type": "http", "method": "POST", "headers": []}, fake_receive, _send))
        self.assertEqual(sent[0]["status"], 413)

    def test_cobalt_root_post_rejects_music_catalog_links(self):
        orig_role = api.SERVICE_ROLE
        orig_rl = api._rate_limited
        api.SERVICE_ROLE = "all"
        api._rate_limited = lambda _k: False
        try:
            for music_url in (
                "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
                "https://music.apple.com/us/album/example/123456789?i=987654321",
            ):
                resp = api.cobalt_compatible_extract({"url": music_url}, _FakeReq())
                self.assertEqual(resp.status_code, 400)
                payload = self._resp_json(resp)
                self.assertEqual(payload["error"]["code"], "error.api.music.metadata_only")
        finally:
            api.SERVICE_ROLE = orig_role
            api._rate_limited = orig_rl

    def test_extract_error_sanitizes_raw_stderr_paths_and_operator_text(self):
        # Raw yt-dlp/ffmpeg stderr with /tmp/petik-media/ path must never leak
        resp = api._extract_error(
            RuntimeError("ERROR: [generic] ffmpeg exited 1 reading /tmp/petik-media/job-abc/video.mp4: Permission denied"),
            "instagram",
        )
        msg = self._resp_json(resp)["error"]["context"]["message"]
        self.assertNotIn("/tmp/petik-media", msg)
        self.assertNotIn("ffmpeg", msg.lower())
        self.assertNotIn("permission denied", msg.lower())

        # Operator-only text must not appear in JS challenge / PO token / gallery errors
        for exc_text, platform in (
            ("n challenge solving failed", "youtube"),
            ("bgutil po token failed", "youtube"),
            ("gallery-dl not installed", "instagram"),
        ):
            r = api._extract_error(RuntimeError(exc_text), platform)
            m = self._resp_json(r)["error"]["context"]["message"].lower()
            self.assertNotIn("/health", m)
            self.assertNotIn("log render", m)
            self.assertNotIn("status deployment", m)

        # YouTube 429 includes actual retry_after seconds
        r429 = api._extract_error(RuntimeError("YouTube HTTP Error 429: too many requests"), "youtube")
        self.assertEqual(r429.status_code, 429)
        retry_hdr = r429.headers.get("Retry-After")
        self.assertTrue(retry_hdr and retry_hdr.isdigit())
        self.assertIn(f"{retry_hdr} detik", self._resp_json(r429)["error"]["context"]["message"])

        # Word-boundary truncation never cuts mid-word
        long_msg = "Kata " + " ".join(f"kalimatpanjang{i}" for i in range(60))
        truncated = api._truncate_message(long_msg, 120)
        self.assertLessEqual(len(truncated), 120)
        self.assertTrue(truncated.endswith("…"))
        # Word right before ellipsis must be complete
        prefix = truncated[:-1]
        last_word = prefix.split()[-1]
        self.assertIn(last_word, long_msg.split())

    def test_cookie_atomic_write_and_cookie_client_order(self):
        orig_b64 = os.environ.get("YOUTUBE_COOKIES_B64")
        orig_path = api.YOUTUBE_COOKIE_PATH
        sample = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tPREF\tf6=400\n"
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "youtube-cookies.txt"
            api.YOUTUBE_COOKIE_PATH = target
            os.environ["YOUTUBE_COOKIES_B64"] = base64.b64encode(sample.encode("utf-8")).decode("ascii")
            try:
                with api.YOUTUBE_COOKIE_LOCK:
                    api._YOUTUBE_COOKIE_USERS.clear()
                    api._YOUTUBE_COOKIE_HASH = None
                    api._YOUTUBE_COOKIE_PATH_WRITTEN = None
                p1 = api._youtube_cookies_file()
                ino1 = os.stat(p1).st_ino
                # Second call with identical content must hit hash cache (same inode, no O_TRUNC)
                p2 = api._youtube_cookies_file()
                ino2 = os.stat(p2).st_ino
                self.assertEqual(ino1, ino2)
                self.assertEqual(Path(p1).read_text(encoding="utf-8"), sample)
                # Cookie-configured client chain prefers web_creator, tv_simply, web, web_safari, tv ahead of tv_samsung
                chain = api._youtube_client_candidates(provider_ready=True)
                self.assertEqual(chain[:5], ["web_creator", "tv_simply", "web", "web_safari", "tv"])
                self.assertLess(chain.index("tv"), chain.index("tv_samsung"))
                api._cleanup_youtube_cookie_file()
            finally:
                api.YOUTUBE_COOKIE_PATH = orig_path
                if orig_b64 is None:
                    os.environ.pop("YOUTUBE_COOKIES_B64", None)
                else:
                    os.environ["YOUTUBE_COOKIES_B64"] = orig_b64

    def test_web_safari_hls_formats_accepted_and_provider_clients_expanded(self):
        self.assertEqual(api.YOUTUBE_CLIENTS_WITH_PROVIDER, ("mweb", "web_safari", "web", "web_embedded"))
        orig_ydl = api.YoutubeDL
        orig_prov = api._bgutil_provider_status
        orig_b64 = os.environ.pop("YOUTUBE_COOKIES_B64", None)
        api._bgutil_provider_status = lambda: {
            "enabled": True, "ready": True, "baseUrl": "http://127.0.0.1:4416",
            "clientBaseUrl": "http://127.0.0.1:4417", "telemetry": {}, "telemetryAvailable": True,
        }

        class _FakeYDL:
            def __init__(self, options):
                self.options = options
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=False):
                client = self.options["extractor_args"]["youtube"]["player_client"][0]
                if client == "mweb":
                    raise RuntimeError("No downloadable formats")
                return {
                    "id": "hls123", "title": "HLS Demo",
                    "formats": [{"format_id": "95", "url": "https://manifest.example/a.m3u8", "protocol": "m3u8_native", "ext": "mp4"}],
                }

        api.YoutubeDL = _FakeYDL
        try:
            info = api._extract_info_impl("https://youtu.be/hls12345678")
            self.assertEqual(info["_petik_youtube_client"], "web_safari")
            self.assertEqual(info["id"], "hls123")
        finally:
            api.YoutubeDL = orig_ydl
            api._bgutil_provider_status = orig_prov
            if orig_b64 is not None:
                os.environ["YOUTUBE_COOKIES_B64"] = orig_b64

    def test_burn_proxy_invalidates_bgutil_tokens(self):
        called = []
        orig_inv = api._bgutil_invalidate_tokens
        api._bgutil_invalidate_tokens = lambda: called.append(1) or "ok"
        try:
            api._burn_youtube_proxy("socks5h://127.0.0.1:40000")
            self.assertEqual(called, [1])
        finally:
            api._bgutil_invalidate_tokens = orig_inv
            api.YOUTUBE_PROXY_BURNED.pop("socks5h://127.0.0.1:40000", None)

    def test_public_health_is_lightweight_and_detail_requires_admin_token(self):
        orig_bg = api._bgutil_provider_status
        orig_wp = api._warp_pool_states
        orig_tok = os.environ.get("YOUTUBE_RESTART_TOKEN")
        probed = []
        api._bgutil_provider_status = lambda: probed.append("bgutil") or {"enabled": False, "ready": False, "serverAvailable": False, "pluginVersion": None, "serverVersion": None, "serverUptimeSeconds": None, "expectedVersion": "2.0.2", "baseUrl": "http://127.0.0.1:4416", "clientBaseUrl": "http://127.0.0.1:4416", "telemetryAvailable": False, "telemetry": {}}
        api._warp_pool_states = lambda: probed.append("warp") or {}
        try:
            pub = api.health(_FakeReq(), detail=0)
            self.assertEqual(probed, [])
            self.assertEqual(pub["version"], "1.33.10")
            self.assertNotIn("youtubeWarpPool", pub)
            self.assertNotIn("runtime", pub)
            self.assertNotIn("memory", pub)

            os.environ["YOUTUBE_RESTART_TOKEN"] = "adm-secret"
            denied = api.health(_FakeReq(), detail=1)
            self.assertEqual(denied.status_code, 403)
            allowed = api.health(_FakeReq({"x-petik-admin-token": "adm-secret"}), detail=1)
            self.assertIsInstance(allowed, dict)
            self.assertIn("youtubeDiagnostics", allowed)
            self.assertTrue(len(probed) >= 2)
        finally:
            api._bgutil_provider_status = orig_bg
            api._warp_pool_states = orig_wp
            if orig_tok is None:
                os.environ.pop("YOUTUBE_RESTART_TOKEN", None)
            else:
                os.environ["YOUTUBE_RESTART_TOKEN"] = orig_tok

    def test_preview_upstream_4xx_evicts_cache_and_returns_clean_error(self):
        orig_src = api._preview_source
        orig_dns = api._assert_public_host_dns
        orig_opener = api.urllib.request.build_opener
        source = "https://www.instagram.com/reel/CACHE123/"

        class _ErrUpstream:
            status = 403
            headers = {"Content-Type": "text/html"}
            def close(self): pass

        class _FakeOpener:
            def open(self, req, timeout=30): return _ErrUpstream()

        api._preview_source = lambda _u: ("https://cdn.example.com/v.mp4", {})
        api._assert_public_host_dns = lambda _u: None
        api.urllib.request.build_opener = lambda *a, **k: _FakeOpener()
        with api.state_lock:
            api.preview_cache[source] = ("https://cdn.example.com/v.mp4", {}, time.time() + 120)
        try:
            resp = api.preview_media(_FakeReq(), source)
            self.assertEqual(resp.status_code, 502)
            payload = self._resp_json(resp)
            self.assertEqual(payload["error"]["code"], "error.api.preview.upstream")
            self.assertNotIn(source, api.preview_cache)
        finally:
            api._preview_source = orig_src
            api._assert_public_host_dns = orig_dns
            api.urllib.request.build_opener = orig_opener

    def test_temp_disk_quota_evicts_oldest_active_files(self):
        orig_root = api.TEMP_ROOT
        orig_limit = api.MAX_TEMP_TOTAL_BYTES
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d1 = root / "old-job"; d1.mkdir()
            f1 = d1 / "a.bin"; f1.write_bytes(b"x" * 2000)
            d2 = root / "new-job"; d2.mkdir()
            f2 = d2 / "b.bin"; f2.write_bytes(b"y" * 2000)
            api.TEMP_ROOT = root
            api.MAX_TEMP_TOTAL_BYTES = 2500
            now = time.time()
            with api.state_lock:
                api.active_files.clear()
                api.active_files["old"] = (f1, "a.bin", now + 100)
                api.active_files["new"] = (f2, "b.bin", now + 500)
            try:
                api._enforce_temp_disk_quota()
                self.assertNotIn("old", api.active_files)
                self.assertIn("new", api.active_files)
                self.assertFalse(d1.exists())
                self.assertTrue(d2.exists())
            finally:
                with api.state_lock:
                    api.active_files.clear()
                api.TEMP_ROOT = orig_root
                api.MAX_TEMP_TOTAL_BYTES = orig_limit

    def test_reddit_error_isolated_from_global_diagnostics_race(self):
        with api.REDDIT_DIAGNOSTICS_LOCK:
            api.REDDIT_PUBLIC_DIAGNOSTICS["lastOutcome"] = "rate_limited"
            api.REDDIT_PUBLIC_DIAGNOSTICS["lastBlockType"] = "captcha"
        api._reset_reddit_request_diagnostics()
        resp = api._extract_error(RuntimeError("Postingan tidak tersedia."), "reddit")
        self.assertEqual(resp.status_code, 502)
        payload = self._resp_json(resp)
        self.assertNotEqual(payload["error"]["code"], "error.api.reddit.rate_limit")
        self.assertNotEqual(payload["error"]["code"], "error.api.reddit.challenge")

    def test_client_key_trusted_proxy_hops_and_enable_file_urls_false(self):
        orig_hops = api.TRUSTED_PROXY_HOPS
        try:
            api.TRUSTED_PROXY_HOPS = 2
            req = _FakeReq({"x-forwarded-for": "1.1.1.1, 2.2.2.2, 10.0.0.1"})
            self.assertEqual(api._client_key(req), "2.2.2.2")
        finally:
            api.TRUSTED_PROXY_HOPS = orig_hops
        opts = api._yt_common_options("web")
        self.assertIs(opts.get("enable_file_urls"), False)


if __name__ == "__main__":
    unittest.main()
