#!/usr/bin/env python3
"""
Docker health check for the MQTT mochad bridge.

The bridge writes a small JSON health record from its runtime loop. This
script checks that the record exists, has a live status, is recent, and that
the bridge has not been disconnected from MQTT or mochad for longer than the
grace period. Set BRIDGE_HEALTH_REQUIRE_CONNECTED=false for liveness only.

The older "<status> <timestamp>" format is still read, so a new image can start
while the previous bridge version is still writing the old file. It can only
prove liveness.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

DEFAULT_HEALTH_FILE = "/config/mqtt-mochad-bridge.health"
DEFAULT_MAX_AGE_SECONDS = 30.0
DEFAULT_DISCONNECT_GRACE_SECONDS = 120.0


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _fail(message: str) -> int:
    print(f"unhealthy: {message}", file=sys.stderr)
    return 1


def _parse(text: str) -> dict | None:
    """Return the record; old two-field files become a record with no detail."""
    if text.startswith("{"):
        try:
            record = json.loads(text)
        except ValueError:
            return None
        return record if isinstance(record, dict) else None

    parts = text.split()
    if len(parts) != 2:
        return None
    return {"status": parts[0], "timestamp": parts[1], "legacy": True}


def main() -> int:
    health_file = Path(
        os.getenv("BRIDGE_HEALTH_FILE", DEFAULT_HEALTH_FILE)
    )
    max_age = float(
        os.getenv(
            "BRIDGE_HEALTH_MAX_AGE_SECONDS",
            str(DEFAULT_MAX_AGE_SECONDS),
        )
    )
    grace = float(
        os.getenv(
            "BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS",
            str(DEFAULT_DISCONNECT_GRACE_SECONDS),
        )
    )
    require_connected = _env_bool("BRIDGE_HEALTH_REQUIRE_CONNECTED", True)

    try:
        text = health_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return _fail(f"cannot read health file {health_file}: {exc}")

    record = _parse(text)
    if record is None:
        return _fail(f"invalid health file content {text!r}")

    status = record.get("status")
    if status not in {"starting", "running"}:
        return _fail(f"status={status}")

    try:
        now = time.time()
        age = now - float(record.get("timestamp"))
    except (TypeError, ValueError):
        return _fail(f"invalid timestamp {record.get('timestamp')!r}")

    if age > max_age:
        return _fail(f"heartbeat stale age={age:.1f}s max={max_age:.1f}s")

    if require_connected and not record.get("legacy"):
        since = record.get("disconnected_since")
        if since is not None:
            try:
                down = now - float(since)
            except (TypeError, ValueError):
                return _fail(f"invalid disconnected_since {since!r}")
            if down > grace:
                return _fail(
                    f"disconnected for {down:.0f}s grace={grace:.0f}s "
                    f"mqtt_connected={record.get('mqtt_connected')} "
                    f"mochad_connected={record.get('mochad_connected')}"
                )

    print(f"healthy: heartbeat age={age:.1f}s status={status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
