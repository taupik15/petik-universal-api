"""Bounded operational diagnostic ring-buffer with URL/secret redaction."""
import logging
import re
import threading
import time

_OPS_LOGGER = logging.getLogger("uvicorn.error")
_OPS_DIAG_LOCK = threading.Lock()
_OPS_DIAG_RING: list[dict] = []
_OPS_DIAG_MAX = 50


def _sanitize_ops_message(exc: BaseException) -> str:
    raw = f"{type(exc).__name__}: {exc}".strip()
    raw = re.sub(r"https?://[^\s\"'<>]+", "[url]", raw, flags=re.IGNORECASE)
    raw = re.sub(
        r"(?:authorization[:=]\s*(?:bearer\s+)?|bearer\s+|token=|key=|auth=)[^\s&,;\"']+",
        "[redacted]",
        raw,
        flags=re.IGNORECASE,
    )
    raw = " ".join(raw.split())
    return raw[:180] if len(raw) > 180 else raw


def _log_ops_exception(scope: str, exc: BaseException) -> None:
    """Record operational fallback/probe exceptions without leaking URLs or secrets."""
    msg = _sanitize_ops_message(exc)
    entry = {"ts": int(time.time()), "scope": str(scope)[:48], "msg": msg}
    with _OPS_DIAG_LOCK:
        _OPS_DIAG_RING.append(entry)
        if len(_OPS_DIAG_RING) > _OPS_DIAG_MAX:
            del _OPS_DIAG_RING[:-_OPS_DIAG_MAX]
    _OPS_LOGGER.debug("[Petik Ops] %s -> %s", entry["scope"], msg)


def _get_ops_diag_recent() -> list[dict]:
    with _OPS_DIAG_LOCK:
        return list(_OPS_DIAG_RING)
