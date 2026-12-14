"""Cloudflare WARP rotation signal & status helpers."""
import json
import os
from pathlib import Path

from petik_core.ops_diag import _log_ops_exception

WARP_STATE_DIR = Path(os.getenv("WARP_STATE_DIR", "/tmp/warp") or "/tmp/warp")


def _warp_signal(name: str, state_dir: Path | None = None) -> None:
    """Touch a small marker file read by warp_rotate.sh (v1.20). Never raises."""
    if os.getenv("YOUTUBE_WARP_ACTIVE") != "1":
        return
    target_dir = state_dir or WARP_STATE_DIR
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / name).touch()
    except OSError as exc:
        _log_ops_exception("warp.signal", exc)


def _warp_rotation_status(state_dir: Path | None = None) -> dict:
    enabled = os.getenv("YOUTUBE_WARP_ACTIVE") == "1" and os.getenv("WARP_ROTATE_ENABLED", "1") != "0"
    status: dict = {"enabled": False}
    if not enabled:
        return status
    target_dir = state_dir or WARP_STATE_DIR
    status = {"enabled": True, "rotations": 0, "failures": 0}
    try:
        data = json.loads((target_dir / "rotate-status.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in (
                "intervalSeconds", "minGapSeconds", "graceSeconds",
                "rotations", "failures", "lastRotationEpoch", "lastFailureEpoch",
            ):
                if isinstance(data.get(key), int):
                    status[key] = data[key]
    except (OSError, ValueError) as exc:
        _log_ops_exception("warp.status", exc)
    return status
