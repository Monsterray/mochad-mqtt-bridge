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


def test_good_multi_level_topic_is_accepted():
    assert load(MQTT_BASE_TOPIC="home/x10").mqtt_base_topic == "home/x10"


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
