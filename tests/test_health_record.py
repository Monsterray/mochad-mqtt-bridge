import json
import os
import re
import time
from pathlib import Path

import pytest

import healthcheck
from bridge import Bridge
from tests.test_bridge_commands import FakeMochadClient, FakeMqttClient, minimal_config

ROOT = Path(__file__).resolve().parent.parent
NEW_VARS = (
    "BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS",
    "BRIDGE_HEALTH_REQUIRE_CONNECTED",
)


def make_bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_HEALTH_FILE", str(tmp_path / "bridge.health"))
    return Bridge(
        minimal_config(),
        mqtt_client=FakeMqttClient(),
        mochad_client=FakeMochadClient(),
    )


def run_check(monkeypatch, path, **env):
    monkeypatch.setenv("BRIDGE_HEALTH_FILE", str(path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return healthcheck.main()


def write(path, **fields):
    record = {"status": "running", "timestamp": time.time(), **fields}
    path.write_text(json.dumps(record), encoding="utf-8")


def test_bridge_writes_json_record_atomically(tmp_path, monkeypatch):
    bridge = make_bridge(tmp_path, monkeypatch)
    bridge._write_health("running")
    record = json.loads((tmp_path / "bridge.health").read_text())
    for key in (
        "status", "mqtt_connected", "mochad_connected", "usb_ready",
        "usb_health_age_seconds", "last_event_timestamp", "timestamp",
        "dropped_mqtt_publishes", "dropped_device_commands",
    ):
        assert key in record
    assert record["status"] == "running"
    assert [p.name for p in tmp_path.iterdir()] == ["bridge.health"]


def test_write_uses_os_replace_from_same_directory(tmp_path, monkeypatch):
    bridge = make_bridge(tmp_path, monkeypatch)
    calls = []
    real = os.replace
    monkeypatch.setattr(
        "bridge.os.replace", lambda a, b: (calls.append((a, b)), real(a, b))[1]
    )
    bridge._write_health("running")
    (src, dst), = calls
    assert Path(src).parent == Path(dst).parent == tmp_path


def test_failed_write_leaves_previous_file_and_no_temp(tmp_path, monkeypatch):
    bridge = make_bridge(tmp_path, monkeypatch)
    bridge._write_health("running")
    before = (tmp_path / "bridge.health").read_text()

    def boom(a, b):
        raise OSError("disk full")

    monkeypatch.setattr("bridge.os.replace", boom)
    bridge._write_health("starting")
    assert (tmp_path / "bridge.health").read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == ["bridge.health"]


def test_disconnected_since_tracks_connection(tmp_path, monkeypatch):
    bridge = make_bridge(tmp_path, monkeypatch)
    bridge.clients.mqtt.connected = False
    bridge._write_health("starting")
    first = json.loads((tmp_path / "bridge.health").read_text())["disconnected_since"]
    assert first is not None
    bridge._write_health("starting")
    assert json.loads((tmp_path / "bridge.health").read_text())["disconnected_since"] == first
    bridge.clients.mqtt.connected = True
    bridge.clients.mochad.connected = True
    bridge._write_health("running")
    assert json.loads((tmp_path / "bridge.health").read_text())["disconnected_since"] is None


def test_connected_record_is_healthy(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, disconnected_since=None)
    assert run_check(monkeypatch, path) == 0


def test_short_disconnect_is_within_grace(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, disconnected_since=time.time() - 30)
    assert run_check(monkeypatch, path) == 0


def test_long_disconnect_fails_after_grace(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, disconnected_since=time.time() - 300)
    assert run_check(monkeypatch, path) == 1


def test_grace_is_configurable(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, disconnected_since=time.time() - 300)
    assert run_check(
        monkeypatch, path, BRIDGE_HEALTH_DISCONNECT_GRACE_SECONDS="600"
    ) == 0


def test_liveness_only_mode_ignores_disconnect(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, disconnected_since=time.time() - 300)
    assert run_check(
        monkeypatch, path, BRIDGE_HEALTH_REQUIRE_CONNECTED="false"
    ) == 0


def test_stale_json_record_fails(tmp_path, monkeypatch):
    path = tmp_path / "h"
    write(path, timestamp=time.time() - 100, disconnected_since=None)
    assert run_check(monkeypatch, path) == 1


def test_old_format_is_still_read(tmp_path, monkeypatch):
    path = tmp_path / "h"
    path.write_text(f"running {time.time():.3f}\n")
    assert run_check(monkeypatch, path) == 0
    path.write_text(f"stopped {time.time():.3f}\n")
    assert run_check(monkeypatch, path) == 1


@pytest.mark.parametrize("text", ["{not json", "[]", "a b c"])
def test_garbage_fails(tmp_path, monkeypatch, text):
    path = tmp_path / "h"
    path.write_text(text)
    assert run_check(monkeypatch, path) == 1


@pytest.mark.parametrize("name", NEW_VARS)
def test_new_env_vars_are_wired_everywhere(name):
    for relative in (".env.example", "docker-compose.yml", "Dockerfile", "docs/configuration.md", "healthcheck.py"):
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert re.search(rf"\b{name}\b", text), (relative, name)
