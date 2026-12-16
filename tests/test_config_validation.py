import os
from unittest.mock import patch

import pytest

from bridge import Bridge
from config import ConfigError, load_config
from tests.test_bridge_commands import FakeMochadClient, FakeMqttClient, minimal_config


def load(**env):
    with patch.dict(os.environ, env, clear=True):
        return load_config()


@pytest.mark.parametrize("name", ["MOCHAD_PORT", "MQTT_PORT"])
@pytest.mark.parametrize("value", ["0", "-1", "99999", "65536"])
def test_bad_ports_are_rejected(name, value):
    with pytest.raises(ConfigError, match=name):
        load(**{name: value})


@pytest.mark.parametrize("value", ["1", "1099", "65535"])
def test_good_ports_are_accepted(value):
    assert load(MQTT_PORT=value).mqtt_port == int(value)


@pytest.mark.parametrize("name", ["MQTT_BASE_TOPIC", "MQTT_DISCOVERY_PREFIX"])
@pytest.mark.parametrize(
    "value",
    ["x10/#", "a+b", "#", "+", "/x10", "x10/", "$SYS/x10", "a//b", "a b"],
)
def test_bad_topics_are_rejected(name, value):
    with pytest.raises(ConfigError, match=name):
        load(**{name: value})


def test_multilevel_command_base_rejected_but_discovery_prefix_allowed():
    with pytest.raises(ConfigError, match="MQTT_BASE_TOPIC"):
        load(MQTT_BASE_TOPIC="home/x10")
    assert load(MQTT_DISCOVERY_PREFIX="home/ha").mqtt_discovery_prefix == "home/ha"


def test_loaded_namespace_round_trips_both_command_topics():
    from topics import Topics

    base = load(MQTT_BASE_TOPIC="lab").mqtt_base_topic
    assert Topics.parse_command_topic(Topics.command("D1", base), base) == "D1"
    assert Topics.parse_bridge_command_topic(Topics.bridge_command(base), base) is None


def test_unknown_log_level_is_a_config_error():
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        load(LOG_LEVEL="loud")


@pytest.mark.parametrize("level", ["debug", "INFO", "Warning", "error", "critical"])
def test_known_log_levels_are_accepted(level):
    assert load(LOG_LEVEL=level).log_level == level


def make_bridge():
    return Bridge(
        minimal_config(),
        mqtt_client=FakeMqttClient(),
        mochad_client=FakeMochadClient(),
    )


def test_reload_exception_keeps_old_config(tmp_path):
    bridge = make_bridge()
    bridge._config_file_path = tmp_path / "bridge.json"
    bridge._next_config_reload_check = 0.0
    old_config = bridge.config

    with patch.object(
        bridge, "_read_config_file_signature", return_value=(1, 2)
    ), patch("bridge.load_config", side_effect=AttributeError("boom")):
        bridge._check_config_file_reload(force=True)

    assert bridge.config is old_config


def test_run_forever_survives_a_failing_reload():
    bridge = make_bridge()
    calls = {"n": 0}

    def failing_reload():
        calls["n"] += 1
        if calls["n"] >= 3:
            bridge._running = False
        raise RuntimeError("reload exploded")

    def start():
        bridge._running = True

    with patch.object(bridge, "start", side_effect=start), patch.object(
        bridge, "_check_config_file_reload", side_effect=failing_reload
    ), patch("bridge.time.sleep"):
        bridge.run_forever()

    assert calls["n"] == 3


@pytest.mark.parametrize("failure", [OSError("broker unavailable"), False])
def test_reload_retries_failed_discovery_without_a_new_signature(tmp_path, failure):
    from dataclasses import replace
    from models import DeviceConfig

    bridge = make_bridge()
    bridge._config_file_path = tmp_path / "bridge.json"
    bridge._config_file_path.write_text("{}")
    new = replace(bridge.config, devices={"D1": DeviceConfig("D1", "Lamp")})
    mqtt = bridge.clients.mqtt
    publish = mqtt.publish_discovery
    attempts = []

    def flaky(message):
        attempts.append(message)
        if len(attempts) == 1:
            if isinstance(failure, Exception):
                raise failure
            return failure
        publish(message)

    with patch("bridge.load_config", return_value=new) as load_config, patch.object(
        mqtt, "publish_discovery", side_effect=flaky
    ), patch.object(bridge, "_run_discovery_cleanup", return_value={"success": True}):
        bridge._check_config_file_reload(force=True)
        assert bridge.devices["D1"].name == "Lamp"
        assert bridge._reload_discovery_pending
        bridge._next_config_reload_check = 0
        bridge._check_config_file_reload()
        assert not bridge._reload_discovery_pending
        assert attempts[0] in mqtt.discovery_messages
        assert load_config.call_count == 1
        count = len(attempts)
        bridge._next_config_reload_check = 0
        bridge._check_config_file_reload()
        assert len(attempts) == count
