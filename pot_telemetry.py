"""Loopback-only telemetry proxy for BgUtils PO Token requests.

The proxy forwards requests but never persists request/response bodies, URL
paths, query strings, visitor data, cookies or token values. For POST /get_pot
it retains a bounded ring of metadata-only events so one serialized YouTube
attempt can be distinguished from earlier attempts.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen


class Metrics:
    def __init__(self, max_events: int = 100):
        self.lock = threading.Lock()
        self.request_count = 0
        self.http_success_count = 0
        self.http_failure_count = 0
        self.token_response_count = 0
        self.last_status_code = None
        self.last_request_at = None
        self.last_request_outcome = None
        self.last_token_response_at = None
        self.next_event_id = 1
        self.events = deque(maxlen=max(10, int(max_events)))

    def record(self, status_code: int, token_present: bool, elapsed_ms: int = 0) -> dict:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.lock:
            event_id = self.next_event_id
            self.next_event_id += 1
            self.request_count += 1
            if 200 <= status_code < 300:
                self.http_success_count += 1
                outcome = "http-success"
            else:
                self.http_failure_count += 1
                outcome = "http-failure"
            self.last_status_code = int(status_code)
            self.last_request_at = now
            self.last_request_outcome = outcome
            if token_present:
                self.token_response_count += 1
                self.last_token_response_at = now
            event = {
                "eventId": event_id,
                "at": now,
                "statusCode": int(status_code),
                "outcome": outcome,
                "tokenPresent": bool(token_present),
                "elapsedMs": max(0, int(elapsed_ms)),
            }
            self.events.append(event)
            return dict(event)

    def snapshot(self, since: int | None = None) -> dict:
        with self.lock:
            events = list(self.events)
            if since is not None:
                events = [event for event in events if event["eventId"] > since]
            return {
                "requestCount": self.request_count,
                "httpSuccessCount": self.http_success_count,
                "httpFailureCount": self.http_failure_count,
                "tokenResponseCount": self.token_response_count,
                "lastStatusCode": self.last_status_code,
                "lastRequestAt": self.last_request_at,
                "lastRequestOutcome": self.last_request_outcome,
                "lastTokenResponseAt": self.last_token_response_at,
                "lastEventId": self.next_event_id - 1,
                "events": events[-25:],
            }


def make_handler(upstream: str, metrics: Metrics):
    upstream = upstream.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format, *_args):
            # Never write paths, query strings, payloads, or provider responses.
            return

        def _send(self, status: int, payload: bytes, content_type: str = "application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path == "/stats":
                params = parse_qs(parsed.query)
                try:
                    since = int(params.get("since", [""])[0]) if params.get("since") else None
                    if since is not None and since < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self._send(400, b'{"error":"invalid_since"}')
                    return
                payload = json.dumps(metrics.snapshot(since), separators=(",", ":")).encode()
                self._send(200, payload)
                return
            self._forward()

        def do_HEAD(self):
            self._forward()

        def do_POST(self):
            self._forward()

        def do_PUT(self):
            self._forward()

        def do_OPTIONS(self):
            self._forward()

        def _forward(self):
            if not self.path.startswith("/") or self.path.startswith("//"):
                self._send(400, b'{"error":"invalid_path"}')
                return
            try:
                self.connection.settimeout(15)
            except Exception:
                pass
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self._send(400, b'{"error":"invalid_content_length"}')
                return
            if length < 0 or length > 1024 * 1024:
                self._send(413, b'{"error":"request_too_large"}')
                return
            body = self.rfile.read(length) if length else None
            headers = {}
            for key in ("Content-Type", "Accept", "User-Agent"):
                value = self.headers.get(key)
                if value:
                    headers[key] = value
            # The upstream path is forwarded but never included in logs/metrics.
            url = upstream + self.path
            request = Request(url, data=body, headers=headers, method=self.command)
            opener = build_opener(ProxyHandler({}))
            status = 502
            response_body = b'{"error":"provider_unreachable"}'
            content_type = "application/json"
            started = time.monotonic()
            try:
                with opener.open(request, timeout=35) as response:
                    status = int(response.status)
                    response_body = response.read(1024 * 1024)
                    content_type = response.headers.get("Content-Type", content_type)
            except HTTPError as exc:
                status = int(exc.code)
                response_body = exc.read(1024 * 1024)
                content_type = exc.headers.get("Content-Type", content_type) if exc.headers else content_type
            except (URLError, TimeoutError, OSError):
                status = 502
            except Exception:
                status = 502

            parsed_path = urlsplit(self.path).path.rstrip("/")
            is_get_pot = self.command == "POST" and parsed_path == "/get_pot"
            if is_get_pot:
                token_present = False
                if 200 <= status < 300:
                    try:
                        result = json.loads(response_body.decode("utf-8", errors="replace"))
                        token_present = (
                            isinstance(result, dict)
                            and isinstance(result.get("poToken"), str)
                            and bool(result["poToken"].strip())
                        )
                    except Exception:
                        token_present = False
                metrics.record(status, token_present, int((time.monotonic() - started) * 1000))
            self._send(status, response_body, content_type)

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4417)
    parser.add_argument("--upstream", default="http://127.0.0.1:4416")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        raise SystemExit("Telemetry proxy must bind to loopback only")
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.upstream, Metrics()))
    server.daemon_threads = True
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
