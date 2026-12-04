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
        self.assertEqual(api.APP_VERSION, "1.31.4")
        self.assertIn("web", api.ALL_SERVICES)

    def test_public_web_url_accepted_on_social_and_all(self):
        for role in ("social", "all"):
            api.SERVICE_ROLE = role
            url, platform = api._normalise_and_validate("https://streamable.com/abc123")
            self.assertEqual(platform, "web")
            self.assertEqual(url, "https://streamable.com/abc123")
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
        resp = api._extract_error(RuntimeError("ERROR: [generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge"), "web")
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.content["error"]["code"], "error.api.web.cloudflare")
        self.assertIn("Cloudflare", resp.content["error"]["context"]["message"])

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

    def test_known_platforms_unchanged(self):
        self.assertEqual(api._normalise_and_validate("https://www.instagram.com/p/ABC/")[1], "instagram")
        self.assertEqual(api._normalise_and_validate("https://www.tiktok.com/@a/video/1")[1], "tiktok")
        self.assertEqual(api._normalise_and_validate("https://vimeo.com/123456")[1], "vimeo")


if __name__ == "__main__":
    unittest.main()
