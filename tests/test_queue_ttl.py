import json
from unittest.mock import patch

import pytest

from bridge import Bridge
from config import ConfigError, load_config
from mqtt_client import MqttCommandMessage
from tests.test_bridge_commands import FakeMochadClient, FakeMqttClient, minimal_config


def usb(ready):
    return json.dumps({
        "usb_connected": ready,
        "controller": "CM19A",
        "endpoints_ready": ready,
        "transfers_ready": ready,
    })


def make_bridge(config=None):
    return Bridge(
        config or minimal_config(),
        mqtt_client=FakeMqttClient(),
        mochad_client=FakeMochadClient(),
    )


def command(device, payload):
    return MqttCommandMessage(device, payload, f"x10/{device}/command")


def test_on_then_off_coalesces_to_last_command():
    bridge = make_bridge()
    with patch("bridge.time.monotonic", return_value=100):
        bridge._on_mochad_line(usb(False))
        bridge._on_mqtt_command(command("A1", "ON"))
        bridge._on_mqtt_command(command("A2", "ON"))
        bridge._on_mqtt_command(command("A1", "OFF"))
    assert len(bridge._queued_device_commands) == 2
    with patch("bridge.time.monotonic", return_value=110):
        bridge._on_mochad_line(usb(True))
    assert bridge.clients.mochad.sent_lines == ["rf A2 on", "rf A1 off"]
    assert bridge._bridge_status_payload()["coalesced_device_commands"] == 1


def test_command_past_ttl_is_dropped_with_response_and_counter():
    bridge = make_bridge()
    with patch("bridge.time.monotonic", return_value=100):
        bridge._on_mochad_line(usb(False))
        bridge._on_mqtt_command(command("A1", "ON"))
        payload = bridge._bridge_status_payload()
    assert payload["queued_device_command_oldest_age_seconds"] == 0.0
    with patch("bridge.time.monotonic", return_value=161):
        bridge._on_mochad_line(usb(True))
        status = bridge._bridge_status_payload()
    assert bridge.clients.mochad.sent_lines == []
    assert status["expired_device_commands"] == 1
    assert status["queued_device_commands"] == 0
    response = bridge.clients.mqtt.bridge_responses[-1][0]
    assert response["success"] is False
    assert response["address"] == "A1"
    assert "expired" in response["message"]


def test_command_within_ttl_is_sent():
    bridge = make_bridge()
    with patch("bridge.time.monotonic", return_value=100):
        bridge._on_mochad_line(usb(False))
        bridge._on_mqtt_command(command("A1", "ON"))
    with patch("bridge.time.monotonic", return_value=159):
        bridge._on_mochad_line(usb(True))
    assert bridge.clients.mochad.sent_lines == ["rf A1 on"]


def test_ttl_env_var_default_and_override(monkeypatch):
    monkeypatch.delenv("BRIDGE_COMMAND_QUEUE_TTL_SECONDS", raising=False)
    assert load_config().command_queue_ttl_seconds == 60.0
    monkeypatch.setenv("BRIDGE_COMMAND_QUEUE_TTL_SECONDS", "15")
    assert load_config().command_queue_ttl_seconds == 15.0
    monkeypatch.setenv("BRIDGE_COMMAND_QUEUE_TTL_SECONDS", "0")
    with pytest.raises(ConfigError):
        load_config()


def test_ttl_env_var_documented_everywhere():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for name in (".env.example", "docker-compose.yml", "docs/configuration.md"):
        assert "BRIDGE_COMMAND_QUEUE_TTL_SECONDS" in (root / name).read_text(), name


def test_command_for_excluded_housecode_creates_no_device_or_discovery():
    from dataclasses import replace
    config = replace(minimal_config(), x10_housecodes=frozenset({"A"}))
    bridge = make_bridge(config)
    before = dict(bridge.devices)
    discovery_before = len(bridge.clients.mqtt.discovery_messages)
    bridge._on_mqtt_command(command("C5", "ON"))
    assert bridge.devices == before
    assert "C5" not in bridge.devices
    assert len(bridge.clients.mqtt.discovery_messages) == discovery_before
    assert bridge.clients.mochad.sent_lines == []
    response = bridge.clients.mqtt.bridge_responses[-1][0]
    assert response["success"] is False
    assert "X10_HOUSECODES" in response["message"]


def test_command_for_allowed_housecode_still_works():
    from dataclasses import replace
    config = replace(minimal_config(), x10_housecodes=frozenset({"A"}))
    bridge = make_bridge(config)
    bridge._on_mochad_line(usb(True))
    bridge._on_mqtt_command(command("A3", "ON"))
    assert bridge.clients.mochad.sent_lines[-1] == "rf A3 on"
