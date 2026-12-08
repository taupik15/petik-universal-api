"""Mocked/unit regression tests for the v1.31 YouTube recovery work.

These are MOCK tests: no real YouTube, BgUtils, WARP or network is used. When
fastapi/httpx/yt_dlp are not installed (e.g. offline sandbox) minimal stubs are
injected so app.py can be imported; with real packages installed they are unused.
Run: python -m unittest tests.test_youtube_recovery   (or pytest)
"""
from __future__ import annotations

import importlib
import sys
import threading
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _install_stubs() -> None:
    try:
        import fastapi  # noqa: F401
        import httpx  # noqa: F401
        import yt_dlp  # noqa: F401
        return
    except ModuleNotFoundError:
        pass

    class _App:
        def __init__(self, *a, **k): pass
        def add_middleware(self, *a, **k): pass
        def _deco(self, *a, **k):
            return lambda fn: fn
        get = post = exception_handler = _deco

    class _Resp:
        def __init__(self, content=None, status_code=200, headers=None, **k):
            self.content, self.status_code, self.headers = content, status_code, headers or {}

    fastapi = types.ModuleType("fastapi"); fastapi.FastAPI = _App; fastapi.Request = object
    fexc = types.ModuleType("fastapi.exceptions"); fexc.RequestValidationError = type("RequestValidationError", (Exception,), {})
    mw = types.ModuleType("fastapi.middleware"); cors = types.ModuleType("fastapi.middleware.cors")
    cors.CORSMiddleware = object
    resp = types.ModuleType("fastapi.responses")
    for name in ("FileResponse", "HTMLResponse", "JSONResponse", "StreamingResponse"):
        setattr(resp, name, type(name, (_Resp,), {}))
    httpx = types.ModuleType("httpx")
    for name in ("Client", "Response", "Timeout", "HTTPError"):
        setattr(httpx, name, type(name, (), {}))
    ydl = types.ModuleType("yt_dlp"); ydl.YoutubeDL = object
    sys.modules.update({
        "fastapi": fastapi, "fastapi.exceptions": fexc, "fastapi.middleware": mw, "fastapi.middleware.cors": cors,
        "fastapi.responses": resp, "httpx": httpx, "yt_dlp": ydl,
    })


_install_stubs()
api = importlib.import_module("app")

URL = "https://youtu.be/abcdefghijk"
GOOD = {"id": "demo", "title": "Demo", "formats": [
    {"format_id": "18", "url": "https://media.example/d.mp4", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"}]}


def _reset():
    api.YOUTUBE_MIN_ATTEMPT_INTERVAL_SECONDS = 0.0
    api.YOUTUBE_CLIENT_FALLBACK_INTERVAL_SECONDS = 0.0
    with api.YOUTUBE_RATE_LOCK:
        api.youtube_last_attempt_monotonic = 0.0
        api.youtube_cooldown_until_monotonic = 0.0
    with api.state_lock:
        api.YOUTUBE_INFO_CACHE.clear(); api.youtube_client_cache.clear()
        api.YOUTUBE_DOWNLOAD_INFO.clear()
    with api.YOUTUBE_JOBS_LOCK:
        api.YOUTUBE_ACTIVE_JOBS.clear()
        api.YOUTUBE_JOB_COUNTERS.update({"started": 0, "succeeded": 0, "failed": 0})
        api.YOUTUBE_TOKEN_RECOVERY.update({"attempts": 0, "succeeded": 0, "failed": 0, "unsupported": False, "lastOutcome": None})


class ClientChain(unittest.TestCase):
    def setUp(self): _reset()

    def test_chain_is_small_and_ordered(self):
        self.assertEqual(api._youtube_client_candidates(True), ["mweb", "web_safari", "tv_samsung"])
        self.assertEqual(api._youtube_client_candidates(False), ["tv_samsung", "web_safari"])
        self.assertNotIn("web_embedded", api._youtube_client_candidates(True))

    def test_botcheck_exhaustion_is_trailing_run_only(self):
        api.YOUTUBE_BOTCHECK_CLIENT_LIMIT = 2
        try:
            self.assertFalse(api._youtube_botcheck_exhausted(["bot_check"]))
            self.assertTrue(api._youtube_botcheck_exhausted(["bot_check", "bot_check"]))
            self.assertFalse(api._youtube_botcheck_exhausted(["bot_check", "http_403", "bot_check"]))
        finally:
            api.YOUTUBE_BOTCHECK_CLIENT_LIMIT = 3


class ErrorClassification(unittest.TestCase):
    def test_js_challenge_is_not_bot_check(self):
        self.assertEqual(api._youtube_error_code("n challenge solving failed"), "js_challenge")
        self.assertEqual(api._youtube_error_code("Sign in to confirm you're not a bot"), "bot_check")
        self.assertEqual(api._youtube_error_code("HTTP Error 403: Forbidden"), "http_403")
        self.assertEqual(api._youtube_error_code("po token provider failed"), "po_token")

    def test_gvs_stage_and_403(self):
        self.assertEqual(api._classify_youtube_stage("[download] Destination: x.mp4"), "gvs_media_download")
        self.assertTrue(api._youtube_is_gvs_403("http_403", "gvs_media_download"))
        self.assertFalse(api._youtube_is_gvs_403("bot_check", "innertube_player_api"))
        self.assertFalse(api._youtube_is_gvs_403("http_403", "innertube_player_api"))


class Concurrency(unittest.TestCase):
    def setUp(self): _reset()

    def test_two_downloads_run_concurrently_and_inspect_is_independent(self):
        started = threading.Barrier(3, timeout=5)  # 2 downloads + test thread
        release = threading.Event()
        seen_inspect_lock_free = []

        def fake_impl(url, mode, quality, reuse_info=None, output_format="original", audio_quality="best"):
            started.wait()
            release.wait(5)
            return Path("/tmp/x.mp4"), "x.mp4", {}

        orig = api._download_media_impl
        api._download_media_impl = fake_impl
        try:
            threads = [threading.Thread(target=api._download_media, args=(URL, "video", "max")) for _ in range(2)]
            for t in threads: t.start()
            started.wait()  # both downloads are inside _download_media_impl at the same time
            self.assertEqual(api._youtube_jobs_snapshot()["active"], 2)
            seen_inspect_lock_free.append(not api.YOUTUBE_INSPECT_LOCK.locked())
            release.set()
            for t in threads: t.join(5)
        finally:
            api._download_media_impl = orig
        self.assertEqual(seen_inspect_lock_free, [True])
        snap = api._youtube_jobs_snapshot()
        self.assertEqual(snap["active"], 0)
        self.assertEqual(snap["counters"]["succeeded"], 2)

    def test_job_is_unregistered_on_failure(self):
        orig = api._download_media_impl
        api._download_media_impl = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with self.assertRaises(RuntimeError):
                api._download_media(URL, "video", "max")
        finally:
            api._download_media_impl = orig
        snap = api._youtube_jobs_snapshot()
        self.assertEqual((snap["active"], snap["counters"]["failed"]), (0, 1))

    def test_third_slot_gets_busy_response_and_capacity_returns(self):
        sem = threading.BoundedSemaphore(2)
        orig_slots, orig_rl, orig_ck = api.download_slots, api._rate_limited, api._client_key
        api.download_slots = sem
        api._rate_limited = lambda key: False
        api._client_key = lambda request: "t"
        try:
            self.assertIsNone(api._acquire(None)); self.assertIsNone(api._acquire(None))
            busy = api._acquire(None)
            self.assertEqual(busy.status_code, 429)
            self.assertEqual(busy.headers.get("Retry-After"), "5")
            sem.release()
            self.assertIsNone(api._acquire(None))
        finally:
            api.download_slots, api._rate_limited, api._client_key = orig_slots, orig_rl, orig_ck

    def test_stale_job_is_flagged_not_removed(self):
        with api.YOUTUBE_JOBS_LOCK:
            api.YOUTUBE_ACTIVE_JOBS["old"] = {"kind": "download", "startedMonotonic": time.monotonic() - api.YOUTUBE_JOB_STALE_SECONDS - 5}
        snap = api._youtube_jobs_snapshot()
        self.assertTrue(snap["jobs"][0]["possiblyStale"])
        self.assertEqual(snap["active"], 1)


class TokenRecovery(unittest.TestCase):
    def setUp(self): _reset()

    def _run_download(self, fail_times, invalidate):
        calls = []
        api._bgutil_invalidate_tokens = invalidate
        api._bgutil_provider_status = lambda: {"ready": True, "baseUrl": "http://127.0.0.1:4416", "telemetry": {}}
        tmp = Path("/tmp/petik-test-recovery"); tmp.mkdir(exist_ok=True)

        class FakeYDL:
            def __init__(self, options): self.options = options
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=False):
                calls.append(self.options["extractor_args"]["youtube"]["player_client"][0])
                lg = self.options["logger"]
                lg.debug("Generating a gvs PO Token for mweb client")
                lg.debug("[download] Destination: x")
                if len(calls) <= fail_times:
                    lg.error("HTTP Error 403: Forbidden")
                    raise RuntimeError("HTTP Error 403: Forbidden")
                out = Path(self.options["outtmpl"].replace("%(id)s.%(ext)s", "demo.mp4"))
                out.write_bytes(b"v"); return {"id": "demo", "title": "D"}
        api.YoutubeDL = FakeYDL
        api._update_youtube_diagnostics(tokenGenerationObserved=True)
        return calls

    def test_recovery_is_bounded_to_one_retry(self):
        orig = (api.YoutubeDL, api._bgutil_invalidate_tokens, api._bgutil_provider_status)
        n = {"c": 0}
        def inval(): n["c"] += 1; return "ok"
        try:
            calls = self._run_download(fail_times=99, invalidate=inval)
            with self.assertRaises(RuntimeError):
                api._download_media_impl(URL, "video", "max")
        finally:
            api.YoutubeDL, api._bgutil_invalidate_tokens, api._bgutil_provider_status = orig
        self.assertEqual(n["c"], 1)  # invalidated once, never a loop
        self.assertEqual(calls[:2], ["mweb", "mweb"])  # one same-client retry after invalidation

    def test_unsupported_endpoint_does_not_retry(self):
        orig = (api.YoutubeDL, api._bgutil_invalidate_tokens, api._bgutil_provider_status)
        try:
            calls = self._run_download(fail_times=1, invalidate=lambda: "unsupported")
            api._download_media_impl(URL, "video", "max")
        finally:
            api.YoutubeDL, api._bgutil_invalidate_tokens, api._bgutil_provider_status = orig
        self.assertEqual(calls, ["mweb", "web_safari"])  # normal fallback, no extra same-client retry

    def test_no_invalidation_for_player_bot_check(self):
        orig = (api.YoutubeDL, api._bgutil_provider_status)
        called = []
        api._bgutil_provider_status = lambda: {"ready": True, "baseUrl": "x", "telemetry": {}}
        orig_inv = api._bgutil_invalidate_tokens
        api._bgutil_invalidate_tokens = lambda: called.append(1) or "ok"

        class FakeYDL:
            def __init__(self, o): self.o = o
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def extract_info(self, url, download=False):
                self.o["logger"].debug("Downloading player API JSON")
                raise RuntimeError("Sign in to confirm you're not a bot")
        api.YoutubeDL = FakeYDL
        api._update_youtube_diagnostics(tokenGenerationObserved=True)
        try:
            with self.assertRaises(RuntimeError):
                api._download_media_impl(URL, "video", "max")
        finally:
            api.YoutubeDL, api._bgutil_provider_status = orig; api._bgutil_invalidate_tokens = orig_inv
        self.assertEqual(called, [])


class Limits(unittest.TestCase):
    def test_youtube_role_limits(self):
        limits = api._role_limits("youtube", {})
        self.assertEqual((limits["max_file_mb"], limits["max_duration_seconds"], limits["max_concurrent_downloads"]), (1024, 7200, 1))

    def test_runtime_status_has_no_secret_fields(self):
        text = str(api._runtime_dependency_status(force=True)).lower()
        for bad in ("token=", "cookie", "authorization"):
            self.assertNotIn(bad, text)
        self.assertIn("ytdlp", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
