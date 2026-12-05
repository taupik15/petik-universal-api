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
            # Consume stream generator (which triggers close() -> OSError)
            if hasattr(resp, "content") and hasattr(resp.content, "__iter__"):
                list(resp.content)
            self.assertEqual(sem._value, 2)
        finally:
            api.preview_slots = orig_sem
            api._preview_source = orig_src
            api._assert_public_host_dns = orig_dns
            api.urllib.request.build_opener = orig_opener


if __name__ == "__main__":
    unittest.main()
