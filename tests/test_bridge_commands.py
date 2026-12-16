import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from bridge import Bridge
from config import Config, MqttTlsConfig
from discovery_registry import DiscoveryRegistry
from models import (
    BridgeCommand,
    DeviceConfig,
    DeviceType,
    PublishDiscoveryAction,
)
from mqtt_client import MqttCommandMessage


class FakeMqttClient:
    connected = True

    def __init__(self):
        self.discovery_messages = []
        self.states = []
        self.attributes = []
        self.events = []
        self.status_payloads = []
        self.availability = []
        self.bridge_responses = []
        self.disconnected = False

    def set_command_callback(self, callback):
        self.command_callback = callback

    def set_bridge_command_callback(self, callback):
        self.bridge_command_callback = callback

    def set_connect_callback(self, callback):
        self.connect_callback = callback

    def set_disconnect_callback(self, callback):
        self.disconnect_callback = callback

    def publish_discovery(self, message):
        self.discovery_messages.append(message)

    def publish_state(self, device, state, retain=True):
        self.states.append((device, state, retain))

    def publish_attributes(self, device, payload, retain=True):
        self.attributes.append((device, payload, retain))

    def publish_event(self, device, payload, retain=False):
        self.events.append((device, payload, retain))

    def connect(self):
        self.connected = True

    def publish_status(self, payload, retain=True, qos=0, wait=False):
        self.status_payloads.append((payload, retain, qos, wait))

    def publish_availability(self, online, retain=True, qos=0, wait=False):
        self.availability.append((online, retain, qos, wait))

    def publish_bridge_response(self, payload, retain=False):
        self.bridge_responses.append((payload, retain))

    def disconnect(self):
        self.connected = False
        self.disconnected = True


class FakeMochadClient:
    connected = True

    def __init__(self):
        self.sent_lines = []
        self.stopped = False

    def set_line_callback(self, callback):
        self.line_callback = callback

    def set_connect_callback(self, callback):
        self.connect_callback = callback

    def set_disconnect_callback(self, callback):
        self.disconnect_callback = callback

    def send_line(self, line, *, expect_reply=False):
        self.sent_lines.append(line)

    def start(self):
        self.connected = True

    def stop(self):
        self.connected = False
        self.stopped = True


def minimal_config(
    devices=None,
) -> Config:
    return Config(
        mochad_host="mochad",
        mochad_port=1099,
        mqtt_host="mosquitto",
        mqtt_port=1883,
        mqtt_username=None,
        mqtt_password=None,
        mqtt_tls=MqttTlsConfig(),
        mqtt_base_topic="x10",
        mqtt_discovery_prefix="homeassistant",
        log_level="INFO",
        devices=devices or {},
    )


class BridgeCommandParsingTests(unittest.TestCase):
    def test_parses_supported_bridge_commands(self):
        self.assertEqual(
            Bridge._parse_bridge_command_payload("STATUS"),
            BridgeCommand.STATUS,
        )
        self.assertEqual(
            Bridge._parse_bridge_command_payload("sync"),
            BridgeCommand.SYNC,
        )
        self.assertEqual(
            Bridge._parse_bridge_command_payload("prune-discovery"),
            BridgeCommand.PRUNE_DISCOVERY,
        )

    def test_parses_legacy_prune_payload_alias(self):
        self.assertEqual(
            Bridge._parse_bridge_command_payload("PRUNE_ENTITIES"),
            BridgeCommand.PRUNE_DISCOVERY,
        )

    def test_rejects_unknown_bridge_command(self):
        self.assertIsNone(
            Bridge._parse_bridge_command_payload("not-a-command")
        )


class BridgeDiscoveryPruneTests(unittest.TestCase):
    def test_disabled_discovery_publishes_nothing_and_preserves_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_path = f"{directory}/discovery_registry.json"
            tracked_topic = "homeassistant/light/x10_A1/config"
            registry = DiscoveryRegistry(registry_path)
            registry.save({tracked_topic})
            mqtt = FakeMqttClient()
            config = replace(
                minimal_config(
                    devices={
                        "A1": DeviceConfig(
                            address="A1",
                            name="Lamp",
                            entity_type=DeviceType.LIGHT,
                        )
                    }
                ),
                discovery_enabled=False,
            )
            bridge = Bridge(
                config,
                mqtt_client=mqtt,
                mochad_client=FakeMochadClient(),
            )
            bridge.discovery_registry = registry

            self.assertEqual(bridge._publish_current_discovery(), 0)
            bridge._publish_bridge_diagnostic_discovery()
            bridge.execute_action(PublishDiscoveryAction(address="A1"))
            cleanup = bridge._run_discovery_cleanup(force=True)
            reset = bridge._reset_discovery()
            bridge._handle_bridge_command(BridgeCommand.REDISCOVER)

            self.assertEqual(mqtt.discovery_messages, [])
            self.assertEqual(bridge._desired_discovery_topics(), set())
            self.assertEqual(cleanup["message"], "MQTT discovery is disabled.")
            self.assertEqual(reset["cleared"], 0)
            self.assertEqual(registry.load(), {tracked_topic})

    def test_obsolete_prune_button_is_cleared_without_general_cleanup(self):
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                with tempfile.TemporaryDirectory() as directory:
                    registry_path = f"{directory}/discovery_registry.json"
                    obsolete_topic = (
                        "homeassistant/button/"
                        "mqtt_mochad_bridge_prune_entities/config"
                    )
                    unrelated_stale_topic = (
                        "homeassistant/switch/x10_A2/config"
                    )
                    registry = DiscoveryRegistry(registry_path)
                    registry.save(
                        {unrelated_stale_topic}
                        | ({obsolete_topic} if tracked else set())
                    )
                    mqtt = FakeMqttClient()
                    bridge = Bridge(
                        minimal_config(),
                        mqtt_client=mqtt,
                        mochad_client=FakeMochadClient(),
                    )
                    bridge.discovery_registry = registry

                    result = bridge._run_discovery_cleanup(force=False)

                    self.assertTrue(result["success"])
                    self.assertEqual(result["obsolete"], 1)
                    self.assertIn(
                        obsolete_topic,
                        {
                            message.topic
                            for message in mqtt.discovery_messages
                            if message.payload == "" and message.retain
                        },
                    )
                    self.assertNotIn(obsolete_topic, registry.load())
                    self.assertIn(unrelated_stale_topic, registry.load())

    def test_cleanup_disabled_preserves_stale_registry_topics_for_manual_prune(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_path = f"{directory}/discovery_registry.json"
            registry = DiscoveryRegistry(registry_path)
            registry.save(
                {
                    "homeassistant/light/x10_A1/config",
                    "homeassistant/switch/x10_A2/config",
                }
            )
            bridge = Bridge(
                minimal_config(
                    devices={
                        "A1": DeviceConfig(
                            address="A1",
                            name="Lamp",
                            entity_type=DeviceType.LIGHT,
                        )
                    }
                ),
                mqtt_client=FakeMqttClient(),
                mochad_client=FakeMochadClient(),
            )
            bridge.discovery_registry = registry

            result = bridge._run_discovery_cleanup(force=False)

            self.assertTrue(result["success"])
            self.assertEqual(result["stale"], 1)
            self.assertIn(
                "homeassistant/switch/x10_A2/config",
                registry.load(),
            )

    def test_prune_button_clears_stale_registry_topics_and_saves_desired(self):
        with tempfile.TemporaryDirectory() as directory:
            registry_path = f"{directory}/discovery_registry.json"
            registry = DiscoveryRegistry(registry_path)
            registry.save(
                {
                    "homeassistant/light/x10_A1/config",
                    "homeassistant/switch/x10_A2/config",
                }
            )
            mqtt = FakeMqttClient()
            bridge = Bridge(
                minimal_config(
                    devices={
                        "A1": DeviceConfig(
                            address="A1",
                            name="Lamp",
                            entity_type=DeviceType.LIGHT,
                        )
                    }
                ),
                mqtt_client=mqtt,
                mochad_client=FakeMochadClient(),
            )
            bridge.config = replace(
                bridge.config,
                enable_maintenance_buttons=True,
            )
            bridge.discovery_registry = registry

            bridge._handle_bridge_command(BridgeCommand.PRUNE_DISCOVERY)

            cleared = [
                message
                for message in mqtt.discovery_messages
                if message.topic == "homeassistant/switch/x10_A2/config"
                and message.payload == ""
                and message.retain
            ]
            self.assertEqual(len(cleared), 1)
            self.assertNotIn(
                "homeassistant/switch/x10_A2/config",
                registry.load(),
            )
            self.assertTrue(mqtt.bridge_responses[-1][0]["success"])


class DeviceCommandRoutingTests(unittest.TestCase):
    def test_mqtt_device_command_sends_mochad_rf_command(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge._on_mqtt_command(
            MqttCommandMessage(
                device="A1",
                payload="ON",
                topic="x10/A1/command",
            )
        )

        self.assertIn("rf A1 on", mochad.sent_lines)
        self.assertEqual(mqtt.states[-1][0], "A1")
        self.assertEqual(mqtt.attributes[-1][0], "A1")
        self.assertEqual(
            mqtt.attributes[-1][1]["last_command_sent"],
            "ON",
        )
        self.assertTrue(mqtt.attributes[-1][1]["optimistic"])

    def test_repeats_on_off_commands_for_configured_device(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(
                devices={
                    "A1": DeviceConfig(
                        address="A1",
                        name="Lamp",
                        entity_type=DeviceType.LIGHT,
                        command_repeats=3,
                        command_repeat_delay_ms=150,
                    )
                }
            ),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        with patch("bridge.time.sleep") as sleep:
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device="A1",
                    payload="OFF",
                    topic="x10/A1/command",
                )
            )

        self.assertEqual(
            mochad.sent_lines,
            [
                "rf A1 off",
                "rf A1 off",
                "rf A1 off",
            ],
        )
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(0.15)

    def test_does_not_repeat_dim_or_bright_commands(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(
                devices={
                    "A1": DeviceConfig(
                        address="A1",
                        name="Lamp",
                        entity_type=DeviceType.LIGHT,
                        command_repeats=3,
                        command_repeat_delay_ms=150,
                    )
                }
            ),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        with patch("bridge.time.sleep") as sleep:
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device="A1",
                    payload="DIM",
                    topic="x10/A1/command",
                )
            )

        self.assertEqual(mochad.sent_lines, ["rf A1 dim"])
        sleep.assert_not_called()

    def test_device_command_queues_until_usb_is_ready(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge._on_mochad_line(
            '{"usb_connected": false, "controller": "CM19A", '
            '"endpoints_ready": false, "transfers_ready": false}'
        )
        bridge._on_mqtt_command(
            MqttCommandMessage(
                device="A1",
                payload="ON",
                topic="x10/A1/command",
            )
        )

        self.assertEqual(mochad.sent_lines, [])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(
            bridge._bridge_status_payload()["queued_device_commands"],
            1,
        )

        bridge._on_mochad_line(
            '{"usb_connected": true, "controller": "CM19A", '
            '"endpoints_ready": true, "transfers_ready": true}'
        )

        self.assertEqual(mochad.sent_lines, ["rf A1 on"])
        self.assertEqual(mqtt.states[-1][0], "A1")
        self.assertEqual(
            bridge._bridge_status_payload()["queued_device_commands"],
            0,
        )

    def test_queued_device_commands_flush_in_order(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge._on_mochad_line(
            '{"usb_connected": false, "controller": "CM19A"}'
        )
        for device, payload in (("A1", "ON"), ("A2", "OFF")):
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device=device,
                    payload=payload,
                    topic=f"x10/{device}/command",
                )
            )

        self.assertEqual(mochad.sent_lines, [])

        bridge._on_mochad_line(
            '{"usb_connected": true, "controller": "CM19A", '
            '"endpoints_ready": true, "transfers_ready": true}'
        )

        self.assertEqual(
            mochad.sent_lines,
            ["rf A1 on", "rf A2 off"],
        )

    def test_chime_repeated_on_commands_each_reach_mochad(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(
                devices={
                    "A2": DeviceConfig(
                        address="A2",
                        name="Door Chime",
                        entity_type=DeviceType.CHIME,
                    )
                }
            ),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        for _ in range(2):
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device="A2",
                    payload="ON",
                    topic="x10/A2/command",
                )
            )

        self.assertEqual(mochad.sent_lines, ["rf A2 on", "rf A2 on"])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(mqtt.attributes, [])
        self.assertEqual(len(mqtt.events), 2)
        self.assertEqual(mqtt.events[0][0], "A2")
        self.assertFalse(mqtt.events[0][2])
        self.assertEqual(
            mqtt.events[0][1]["transmission"],
            "unconfirmed",
        )
        self.assertFalse(mqtt.events[0][1]["confirmed"])

    def test_chime_rejects_non_on_commands(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(
                devices={
                    "A2": DeviceConfig(
                        address="A2",
                        name="Door Chime",
                        entity_type=DeviceType.CHIME,
                    )
                }
            ),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        for payload in ("OFF", "DIM", "BRIGHT"):
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device="A2",
                    payload=payload,
                    topic="x10/A2/command",
                )
            )

        self.assertEqual(mochad.sent_lines, [])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(mqtt.events, [])

    def test_chime_mochad_echo_does_not_publish_state(self):
        mqtt = FakeMqttClient()
        bridge = Bridge(
            minimal_config(
                devices={
                    "A2": DeviceConfig(
                        address="A2",
                        name="Door Chime",
                        entity_type=DeviceType.CHIME,
                    )
                }
            ),
            mqtt_client=mqtt,
            mochad_client=FakeMochadClient(),
        )

        bridge._on_mochad_line(
            "07/10 15:28:31 Tx RF HouseUnit: A2 Func: On"
        )

        self.assertEqual(mqtt.states, [])
        self.assertEqual(len(mqtt.events), 1)
        self.assertEqual(mqtt.events[0][0], "A2")

    def test_invalid_address_does_not_mutate_state_or_send_command(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge._on_mqtt_command(
            MqttCommandMessage(
                device="A17",
                payload="ON",
                topic="x10/A17/command",
            )
        )

        self.assertEqual(mochad.sent_lines, [])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(bridge.state.snapshot(), {})

    def test_invalid_payload_does_not_mutate_state_or_send_command(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge._on_mqtt_command(
            MqttCommandMessage(
                device="A1",
                payload="not-a-command",
                topic="x10/A1/command",
            )
        )

        self.assertEqual(mochad.sent_lines, [])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(bridge.state.snapshot(), {})

    def test_encode_failure_does_not_mutate_state_or_send_command(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        with patch("bridge.encode_rf_command", side_effect=ValueError("bad")):
            bridge._on_mqtt_command(
                MqttCommandMessage(
                    device="A1",
                    payload="ON",
                    topic="x10/A1/command",
                )
            )

        self.assertEqual(mochad.sent_lines, [])
        self.assertEqual(mqtt.states, [])
        self.assertEqual(bridge.state.snapshot(), {})


class BridgeShutdownTests(unittest.TestCase):
    def test_expected_transport_closures_are_logged_as_shutdown(self):
        bridge = Bridge(
            minimal_config(),
            mqtt_client=FakeMqttClient(),
            mochad_client=FakeMochadClient(),
        )
        bridge._stopping = True

        with self.assertLogs("bridge", level="INFO") as logs:
            bridge._on_mochad_disconnected()
            bridge._on_mqtt_disconnected(reason_code=135)

        output = " ".join(logs.output)
        self.assertIn("mochad connection closed during bridge shutdown", output)
        self.assertIn("MQTT connection closed during bridge shutdown", output)
        self.assertNotIn("WARNING", output)

    def test_stop_publishes_retained_shutdown_status_before_disconnect(self):
        mqtt = FakeMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge.stop()

        self.assertTrue(mochad.stopped)
        self.assertTrue(mqtt.disconnected)
        self.assertEqual(len(mqtt.status_payloads), 1)
        status_payload, status_retain, status_qos, status_wait = (
            mqtt.status_payloads[0]
        )
        self.assertEqual(status_payload["status"], "shutdown")
        self.assertFalse(status_payload["available"])
        self.assertTrue(status_payload["mqtt_connected"])
        self.assertFalse(status_payload["mochad_connected"])
        self.assertTrue(status_retain)
        self.assertEqual(status_qos, 1)
        self.assertTrue(status_wait)
        self.assertEqual(
            mqtt.availability,
            [(False, True, 1, True)],
        )

    def test_intentional_mqtt_disconnect_does_not_publish_after_disconnect(self):
        mqtt = FakeMqttClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=FakeMochadClient(),
        )
        bridge._stopping = True
        mqtt.connected = False

        bridge._on_mqtt_disconnected(reason_code=0)

        self.assertEqual(mqtt.status_payloads, [])
        self.assertEqual(mqtt.availability, [])


class BridgeDegradedModeTests(unittest.TestCase):
    def test_drops_mqtt_publish_actions_while_disconnected(self):
        mqtt = FakeMqttClient()
        mqtt.connected = False
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=FakeMochadClient(),
        )

        bridge._on_mochad_line(
            "07/10 15:28:31 Tx RF HouseUnit: A1 Func: On"
        )

        self.assertEqual(mqtt.events, [])
        self.assertEqual(mqtt.states, [])
        self.assertGreaterEqual(
            bridge._bridge_status_payload()["dropped_mqtt_publishes"],
            1,
        )

    def test_start_continues_when_transports_are_degraded(self):
        class FailingMqttClient(FakeMqttClient):
            connected = False

            def connect(self):
                self.connected = False

        mqtt = FailingMqttClient()
        mochad = FakeMochadClient()
        bridge = Bridge(
            minimal_config(),
            mqtt_client=mqtt,
            mochad_client=mochad,
        )

        bridge.start()

        self.assertTrue(bridge._running)
        self.assertTrue(mochad.connected)
        self.assertFalse(mqtt.connected)


if __name__ == "__main__":
    unittest.main()
