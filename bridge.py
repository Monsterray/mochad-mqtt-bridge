"""
Thin bridge orchestrator.

bridge.py wires the transport, protocol, state, and discovery layers together.
It does not own device state, parse mochad text directly, generate discovery
payloads, or construct MQTT topics.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import signal
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from config import (
    Config,
    ConfigError,
    ConfigFileWriteError,
    create_config_file_if_missing,
    load_config,
)
from device_registry import configured_profile_diagnostics
from discovery import DiscoveryManager
from discovery_registry import DiscoveryRegistry, DiscoveryRegistryError
from mochad_client import MochadClient
from models import (
    BridgeAction,
    BridgeCommand,
    Command,
    DeviceConfig,
    DiscoveryMessage,
    LogUnknownEventAction,
    IgnoredRfEvent,
    MochadDiagnostics,
    PhysicalConfirmation,
    PublishAttributesAction,
    PublishAvailabilityAction,
    PublishBridgeResponseAction,
    PublishCommandEventAction,
    PublishDiscoveryAction,
    PublishEventAction,
    PublishStateAction,
    PublishStatusAction,
    RequestStatusAction,
    SendDeviceCommandAction,
    SendMochadCommandAction,
    StateConfidence,
)
from mqtt_client import MqttBridgeCommandMessage, MqttClient, MqttCommandMessage
from protocol import ProtocolParser, encode_rf_command
from protocol.validation import normalize_address
from state import StateManager
from topics import Topics
from version import BRIDGE_NAME, BRIDGE_VERSION

_LOG = logging.getLogger(__name__)

DEFAULT_HEALTH_FILE = "/config/mqtt-mochad-bridge.health"
HEALTH_RECORD_VERSION = 1


COMMAND_PAYLOADS = {
    "ON": Command.ON,
    "OFF": Command.OFF,
    "DIM": Command.DIM,
    "BRIGHT": Command.BRIGHT,
}

BRIDGE_COMMAND_ALIASES = {
    "PRUNE_ENTITIES": BridgeCommand.PRUNE_DISCOVERY,
    "PRUNE": BridgeCommand.PRUNE_DISCOVERY,
}

REPEATABLE_COMMANDS = {
    Command.ON,
    Command.OFF,
}

MAX_QUEUED_DEVICE_COMMANDS = 100
MOCHAD_HEALTH_INTERVAL = 30.0
MOCHAD_HEALTH_MAX_AGE = 60.0
EXECUTOR_JOIN_TIMEOUT = 5.0


@dataclass(slots=True)
class BridgeClients:
    mqtt: MqttClient
    mochad: MochadClient


class Bridge:
    """
    Coordinate the bridge components without taking ownership of their logic.
    """

    def __init__(
        self,
        config: Config,
        mqtt_client: MqttClient | None = None,
        mochad_client: MochadClient | None = None,
        parser: ProtocolParser | None = None,
        state: StateManager | None = None,
        discovery: DiscoveryManager | None = None,
    ) -> None:
        started = time.monotonic()
        _LOG.info("Initializing bridge")
        self.config = config
        self._config_file_path = (
            Path(config.config_file) if config.config_file else None
        )
        self._config_file_signature = self._read_config_file_signature()
        self._reload_discovery_pending = False
        self._next_config_reload_check = (
            time.monotonic() + config.config_reload_interval_seconds
        )
        # self.devices is mutated from the paho MQTT callback thread
        # (_device_config's get-or-create insert) and read/replaced from the
        # main thread (run_forever's config-reload loop and the discovery/
        # diagnostics methods it calls). A plain dict offers no protection
        # against a resize landing mid-iteration on the other thread -- CPython
        # raises "RuntimeError: dictionary changed size during iteration" for
        # exactly this. Every mutation and every full iteration goes through
        # this lock; a bare len() or single-key lookup does not, since those
        # are individually atomic under the GIL and only used for logging or
        # as the first half of a check-then-act sequence that is itself
        # lock-guarded where it matters (_device_config).
        self._devices_lock = threading.RLock()
        self.devices = {
            address: device
            for address, device in config.devices.items()
            if self._address_allowed_by_config(address)
        }
        _LOG.info(
            "Loaded %d configured X10 device(s)",
            len(self.devices),
        )
        _LOG.info(
            "Friendly names enabled=%s",
            config.use_friendly_names,
        )
        if self._config_file_path is not None:
            _LOG.info(
                "Config file watching enabled path=%s interval=%.3fs",
                self._config_file_path,
                config.config_reload_interval_seconds,
            )
        self._ignored_rf_count = 0
        self._unknown_log_last = None
        self._unknown_log_suppressed = 0
        self.parser = parser or ProtocolParser()
        _LOG.info("Protocol parser ready")
        self.state = state or StateManager(
            devices=self.devices,
            optimistic_updates=config.optimistic_updates,
            allowed_housecodes=config.x10_housecodes,
        )
        _LOG.info(
            "State manager ready optimistic_updates=%s housecodes=%s",
            config.optimistic_updates,
            ",".join(sorted(config.x10_housecodes))
            if config.x10_housecodes is not None
            else "all",
        )
        self.discovery = discovery or DiscoveryManager(
            discovery_prefix=config.mqtt_discovery_prefix,
            base_topic=config.mqtt_base_topic,
            enable_maintenance_buttons=config.enable_maintenance_buttons,
        )
        _LOG.info(
            "Discovery manager ready prefix=%s base_topic=%s maintenance_buttons=%s",
            config.mqtt_discovery_prefix,
            config.mqtt_base_topic,
            config.enable_maintenance_buttons,
        )
        _LOG.info(
            "Configuring transports mqtt=%s:%s mochad=%s:%s",
            config.mqtt_host,
            config.mqtt_port,
            config.mochad_host,
            config.mochad_port,
        )
        self.clients = BridgeClients(
            mqtt=mqtt_client
            or MqttClient(
                host=config.mqtt_host,
                port=config.mqtt_port,
                username=config.mqtt_username,
                password=config.mqtt_password,
                tls_config=config.mqtt_tls,
                base_topic=config.mqtt_base_topic,
                debug_wire=config.debug_wire,
            ),
            mochad=mochad_client
            or MochadClient(
                host=config.mochad_host,
                port=config.mochad_port,
                debug_wire=config.debug_wire,
                idle_timeout=config.mochad_idle_timeout_seconds,
            ),
        )
        self.discovery_registry = DiscoveryRegistry(
            config.discovery_registry_path
        )
        self._ensure_runtime_config_files()
        self._mochad_diagnostics = MochadDiagnostics()
        self._last_health_request = 0.0
        self._health_lock = threading.Lock()
        self._disconnected_since: float | None = None
        self._last_event_time: float | None = None
        self._discovery_metadata: tuple | None = None
        _LOG.info(
            "Discovery cleanup enabled=%s registry_path=%s",
            config.discovery_cleanup,
            config.discovery_registry_path,
        )
        if config.debug_wire:
            _LOG.info("Wire debug logging enabled")

        self._running = False
        self._stopping = False
        self._shutdown_requested = False
        self._dropped_mqtt_publishes = 0
        self._drain_lock = threading.RLock()
        self._queued_device_commands: deque[SendDeviceCommandAction] = deque()
        self._dropped_device_commands = 0
        self._expired_device_commands = 0
        self._coalesced_device_commands = 0
        self._health_file = Path(
            os.getenv("BRIDGE_HEALTH_FILE", DEFAULT_HEALTH_FILE)
        )
        # Serialize admission with shutdown and connection transitions.
        self._admission = threading.Lock()
        self._closed = False
        self._generation = 0
        self._socket_active = self.clients.mochad.connected
        self._mqtt_generation = 0
        self._lost_line_at: float | None = None
        self._active_generation = 0
        self._socket_generation = getattr(self.clients.mochad, "generation", None)
        self._repeat: tuple[float, SendDeviceCommandAction, int] | None = None
        self._executor_queue: queue.Queue[Callable[[], None] | None] = queue.Queue(
            maxsize=256
        )
        self._executor_thread: threading.Thread | None = None
        self._wire_callbacks()
        _LOG.info(
            "Bridge initialized successfully elapsed=%.3fs",
            time.monotonic() - started,
        )

    def _ensure_runtime_config_files(self) -> None:
        try:
            created = create_config_file_if_missing(self.config)
        except ConfigFileWriteError as exc:
            _LOG.warning("%s", exc)
        else:
            if created:
                _LOG.info(
                    "Created editable bridge config file path=%s",
                    self.config.config_file,
                )

        if self.config.config_file is not None:
            try:
                created = self.discovery_registry.create_if_missing()
            except DiscoveryRegistryError as exc:
                _LOG.warning("%s", exc)
            else:
                if created:
                    _LOG.info(
                        "Created discovery registry file path=%s",
                        self.config.discovery_registry_path,
                    )

    def start(self) -> None:
        started = time.monotonic()
        _LOG.info("Starting bridge transports")
        self._running = True
        self._start_executor()
        _LOG.info(
            "Connecting to MQTT broker %s:%s",
            self.config.mqtt_host,
            self.config.mqtt_port,
        )
        self.clients.mqtt.connect()
        _LOG.info(
            "MQTT connection initiated elapsed=%.3fs",
            time.monotonic() - started,
        )
        _LOG.info(
            "Starting mochad client %s:%s",
            self.config.mochad_host,
            self.config.mochad_port,
        )
        self.clients.mochad.start()
        _LOG.info(
            "mochad client started elapsed=%.3fs",
            time.monotonic() - started,
        )
        _LOG.info(
            "Bridge Running elapsed=%.3fs",
            time.monotonic() - started,
        )
        self._write_health("starting")

    def stop(self) -> None:
        started = time.monotonic()
        _LOG.info("Bridge shutdown started")
        self._running = False
        with self._admission:
            self._stopping = True
            self._closed = True
        self.clients.mochad.stop()
        _LOG.info(
            "mochad client stopped elapsed=%.3fs",
            time.monotonic() - started,
        )
        self._stop_executor()
        if self._executor_thread is not None:
            # Never publish final retained state ahead of an in-flight task.
            self._executor_thread.join()
            self._executor_thread = None
        self._discard_pending()
        self._publish_shutdown_status()
        self.clients.mqtt.disconnect()
        _LOG.info(
            "MQTT client stopped elapsed=%.3fs",
            time.monotonic() - started,
        )
        self._write_health("stopped")
        _LOG.info("Bridge stopped elapsed=%.3fs", time.monotonic() - started)

    def _start_executor(self) -> None:
        thread = self._executor_thread
        if thread is not None and thread.is_alive():
            return
        self._executor_thread = threading.Thread(
            target=self._executor_loop,
            name="bridge-executor",
            daemon=True,
        )
        self._executor_thread.start()

    def _discard_pending(self) -> None:
        self._repeat = None
        with self._devices_lock:
            while self._queued_device_commands:
                self.state.command_discarded(self._queued_device_commands.popleft())
                self._dropped_device_commands += 1

    def _enqueue_control(self, task: Callable[[], None] | None) -> None:
        # Admission is locked. Make room for a transition or shutdown even
        # when the worker is blocked and the callback budget is exhausted.
        try:
            self._executor_queue.put_nowait(task)
        except queue.Full:
            try:
                self._executor_queue.get_nowait()
                _LOG.warning("Dropped queued task for control event")
            except queue.Empty:
                pass
            self._executor_queue.put_nowait(task)

    def _stop_executor(self) -> None:
        with self._admission:
            self._closed = True
            thread = self._executor_thread
            if thread is None:
                return
            self._enqueue_control(None)
        thread.join(timeout=EXECUTOR_JOIN_TIMEOUT)
        if thread.is_alive():
            dropped = 0
            try:
                while self._executor_queue.get_nowait() is not None:
                    dropped += 1
            except queue.Empty:
                pass
            self._executor_queue.put_nowait(None)
            _LOG.warning(
                "Bridge executor did not stop in %.1fs; dropped %d queued task(s)",
                EXECUTOR_JOIN_TIMEOUT,
                dropped,
            )
            return
        self._executor_thread = None

    def _executor_loop(self) -> None:
        while True:
            repeat = self._repeat
            timeout = max(0, repeat[0] - time.monotonic()) if repeat else None
            try:
                task = self._executor_queue.get(timeout=timeout)
            except queue.Empty:
                task = self._resume_repeat
            if task is None:
                return
            try:
                task()
            except Exception:
                _LOG.exception("Bridge executor task failed")

    def _submit(
        self, task: Callable[..., None], *args,
        transition: str | None = None,
        command: bool = False,
        received: float | None = None,
    ) -> None:
        if received is not None:
            args = (*args, received)
        else:
            received = time.monotonic()
        with self._admission:
            if self._closed or self._stopping:
                return
            if transition in ("connect", "disconnect"):
                self._generation += 1
            if transition == "mqtt":
                self._mqtt_generation += 1
            generation = self._generation
            mqtt_generation = self._mqtt_generation

            def run() -> None:
                if self._stopping:
                    return
                if (transition == "mqtt" or command) and mqtt_generation != self._mqtt_generation:
                    _LOG.warning("Discarding callback from previous MQTT connection")
                    return
                if transition not in ("mqtt", "disconnect") and generation != self._generation:
                    _LOG.warning("Discarding callback from previous mochad connection")
                    return
                if command and time.monotonic() - received >= self.config.command_queue_ttl_seconds:
                    with self._devices_lock:
                        self._expired_device_commands += 1
                    _LOG.warning("Discarding expired command before processing")
                    return
                if transition in ("connect", "disconnect"):
                    self._active_generation = generation
                task(*args)

            if self._executor_thread is not None:
                if transition:
                    self._enqueue_control(run)
                else:
                    try:
                        self._executor_queue.put_nowait(run)
                    except queue.Full:
                        if not command:
                            # A lost line could have revoked USB readiness.
                            self._lost_line_at = received
                        _LOG.warning("Dropped callback because bridge executor is full")
                return
        run()

    def _publish_shutdown_status(self) -> None:
        if not self.clients.mqtt.connected:
            _LOG.info("Skipping MQTT shutdown status because MQTT is disconnected")
            return

        payload = self._bridge_status_payload(
            status="shutdown",
            mqtt_connected=True,
            mochad_connected=False,
        )
        payload["available"] = False
        _LOG.info("MQTT publish shutdown status")
        self.clients.mqtt.publish_status(
            payload,
            retain=True,
            qos=1,
            wait=True,
        )
        self.clients.mqtt.publish_availability(
            False,
            retain=True,
            qos=1,
            wait=True,
        )

    def run_forever(self) -> None:
        try:
            self.start()
            while self._running and not self._shutdown_requested:
                for step in (
                    self._check_config_file_reload,
                    self._poll_mochad_health,
                    self._write_running_health,
                ):
                    if self._shutdown_requested:
                        break
                    try:
                        step()
                    except Exception:
                        _LOG.exception(
                            "Bridge maintenance step failed step=%s",
                            getattr(step, "__name__", step),
                        )
                if self._running and not self._shutdown_requested:
                    time.sleep(1)
        finally:
            if not self._stopping:
                self.stop()

    def _write_running_health(self) -> None:
        self._write_health("running" if self.state.available else "starting")

    def run(self) -> None:
        self._install_signal_handlers()
        self.run_forever()

    def execute_actions(
        self,
        actions: Iterable[BridgeAction],
    ) -> None:
        for action in actions:
            try:
                self.execute_action(action)
            except (ConnectionError, OSError) as exc:
                _LOG.warning(
                    "Bridge action failed action=%s error=%s",
                    type(action).__name__,
                    exc,
                )

                if isinstance(
                    action,
                    (
                        RequestStatusAction,
                        SendDeviceCommandAction,
                        SendMochadCommandAction,
                    ),
                ):
                    break

    def execute_action(
        self,
        action: BridgeAction,
    ) -> None:
        if self._drop_mqtt_publish_if_disconnected(action):
            return

        if isinstance(action, PublishStateAction):
            _LOG.info(
                "MQTT publish state address=%s state=%s retain=%s",
                action.address,
                action.state.name,
                action.retain,
            )
            self.clients.mqtt.publish_state(
                action.address,
                action.state,
                retain=action.retain,
            )
            return

        if isinstance(action, PublishEventAction):
            _LOG.info(
                "MQTT publish event address=%s command=%s",
                action.event.address,
                action.event.command.name,
            )
            self.clients.mqtt.publish_event(
                action.event.address,
                {
                    "timestamp": action.event.timestamp.isoformat(),
                    "direction": action.event.direction.name,
                    "transport": action.event.transport.name,
                    "device": action.event.address,
                    "command": action.event.command.name,
                    # A CM19A/CM15A Tx line confirms bridge transmission,
                    # not that the physical X10 device acted on it.
                    "confirmed": action.event.direction.name != "TX",
                },
                retain=False,
            )
            return

        if isinstance(action, PublishCommandEventAction):
            _LOG.info(
                "MQTT publish command event address=%s command=%s retain=%s",
                action.address,
                action.payload.get("command"),
                action.retain,
            )
            self.clients.mqtt.publish_event(
                action.address,
                action.payload,
                retain=action.retain,
            )
            return

        if isinstance(action, PublishAttributesAction):
            _LOG.info(
                "MQTT publish attributes address=%s retain=%s",
                action.address,
                action.retain,
            )
            self.clients.mqtt.publish_attributes(
                action.address,
                action.payload,
                retain=action.retain,
            )
            return

        if isinstance(action, PublishDiscoveryAction):
            if not self.config.discovery_enabled:
                _LOG.debug(
                    "MQTT discovery disabled; skipping address=%s",
                    action.address,
                )
                return

            device = self._device_config(action.address)

            for message in self.discovery.discovery_messages(
                device,
                self._mochad_diagnostics,
            ):
                _LOG.info(
                    "MQTT publish discovery address=%s topic=%s retain=%s",
                    action.address,
                    message.topic,
                    message.retain,
                )
                self.clients.mqtt.publish_discovery(message)

            return

        if isinstance(action, PublishAvailabilityAction):
            _LOG.info(
                "MQTT publish availability online=%s",
                action.online,
            )
            self.clients.mqtt.publish_availability(action.online)
            return

        if isinstance(action, PublishStatusAction):
            _LOG.info(
                "MQTT publish status status=%s mqtt_connected=%s mochad_connected=%s",
                action.status,
                action.mqtt_connected,
                action.mochad_connected,
            )
            self.clients.mqtt.publish_status(
                self._bridge_status_payload(
                    status=action.status,
                    mqtt_connected=action.mqtt_connected,
                    mochad_connected=action.mochad_connected,
                ),
                retain=action.retain,
            )
            return

        if isinstance(action, PublishBridgeResponseAction):
            payload = {
                "command": action.command.name
                if action.command is not None
                else None,
                "success": action.success,
                "message": action.message,
                "timestamp": time.time(),
            }
            payload.update(action.payload)
            _LOG.info(
                "MQTT publish bridge response command=%s success=%s",
                payload["command"],
                action.success,
            )
            self.clients.mqtt.publish_bridge_response(
                payload,
                retain=action.retain,
            )
            return

        if isinstance(action, SendMochadCommandAction):
            self.clients.mochad.send_line(action.command)
            return

        if isinstance(action, SendDeviceCommandAction):
            self._queue_device_command(action)
            return

        if isinstance(action, RequestStatusAction):
            self.clients.mochad.request_status()
            return

        if isinstance(action, LogUnknownEventAction):
            now = time.monotonic()
            if self._unknown_log_last is None or now - self._unknown_log_last >= 300:
                _LOG.warning("Unknown mochad packet: %r (suppressed=%d)",
                             action.event.raw, self._unknown_log_suppressed)
                self._unknown_log_last = now
                self._unknown_log_suppressed = 0
            else:
                self._unknown_log_suppressed += 1
            return

        raise TypeError(
            f"Unhandled bridge action {type(action).__name__}."
        )

    def _drop_mqtt_publish_if_disconnected(
        self,
        action: BridgeAction,
    ) -> bool:
        if not isinstance(
            action,
            (
                PublishAttributesAction,
                PublishAvailabilityAction,
                PublishBridgeResponseAction,
                PublishCommandEventAction,
                PublishDiscoveryAction,
                PublishEventAction,
                PublishStateAction,
                PublishStatusAction,
            ),
        ):
            return False

        if self.clients.mqtt.connected:
            return False

        if isinstance(action, (PublishAvailabilityAction, PublishStatusAction)):
            _LOG.debug(
                "Deferring replayable MQTT publication until reconnect action=%s",
                type(action).__name__,
            )
            return True

        self._dropped_mqtt_publishes += 1
        _LOG.warning(
            "Dropping MQTT publish while broker is disconnected action=%s dropped=%d",
            type(action).__name__,
            self._dropped_mqtt_publishes,
        )
        return True

    def _dropped_mqtt_publish_total(self) -> int:
        """Publishes dropped while disconnected plus those paho refused."""
        refused = getattr(self.clients.mqtt, "publish_failures", 0)
        return getattr(self, "_dropped_mqtt_publishes", 0) + (
            refused if isinstance(refused, int) else 0
        )

    def _send_device_command(
        self,
        action: SendDeviceCommandAction,
        first_attempt: int = 1,
    ) -> None:
        device = self._device_config(action.address)
        repeats = (
            device.command_repeats
            if action.command in REPEATABLE_COMMANDS
            else 1
        )
        delay_seconds = device.command_repeat_delay_ms / 1000.0
        line = encode_rf_command(
            action.address,
            action.command,
        )

        for attempt in range(first_attempt, repeats + 1):
            if attempt > 1 and (
                self._expired(action) or self._device_command_queue_reason()
            ):
                return
            _LOG.debug(
                "Executing SendDeviceCommandAction address=%s command=%s attempt=%d repeats=%d",
                action.address,
                action.command.name,
                attempt,
                repeats,
            )
            try:
                if self._socket_generation is None:
                    self.clients.mochad.send_line(line)
                else:
                    self.clients.mochad.send_line(line, generation=self._socket_generation)
            except (ConnectionError, OSError):
                if attempt == 1:
                    raise
                _LOG.warning("Stopping repeats after failed write for %s", action.address)
                return
            if attempt == 1:
                self.execute_actions(self.state.command_sent(action))

            if attempt < repeats:
                if self._executor_thread is not None:
                    self._repeat = (time.monotonic() + delay_seconds, action, attempt + 1)
                    return
                if delay_seconds:
                    time.sleep(delay_seconds)

    def _resume_repeat(self) -> None:
        if self._repeat is None or self._stopping:
            return
        _, action, attempt = self._repeat
        self._repeat = None
        self._send_device_command(action, attempt)
        self._flush_queued_device_commands()

    def _device_command_queue_reason(self) -> str | None:
        if self._stopping or self._active_generation != self._generation:
            return "mochad connection changing"
        if not self.clients.mochad.connected:
            return "mochad disconnected"

        with self._devices_lock:
            diagnostics = self._mochad_diagnostics
            if self._lost_line_at is not None and (
                diagnostics.health_updated_monotonic is None
                or diagnostics.health_updated_monotonic <= self._lost_line_at
            ):
                return "mochad input dropped; waiting for fresh health"
            if self._mochad_health_supported() and not self._mochad_health_fresh():
                return "mochad USB health awaiting fresh response"
            if diagnostics.usb_connected is False:
                return "mochad USB disconnected"

            if diagnostics.endpoints_ready is False:
                return "mochad USB endpoints not ready"

            if diagnostics.transfers_ready is False:
                return "mochad USB transfers not ready"

        return None

    def _expired(self, action: SendDeviceCommandAction) -> bool:
        return time.monotonic() - action.received_at >= self.config.command_queue_ttl_seconds

    def _queue_device_command(self, action: SendDeviceCommandAction) -> None:
        # Serialize writers through the drain. Status readers only take the
        # short devices lock, never waiting on a socket or a repeat delay.
        with self._drain_lock:
            self._expire_queued_device_commands()
            with self._devices_lock:
                pending = self._queued_device_commands
                if action.stateful and action.command in REPEATABLE_COMMANDS:
                    if self._repeat and self._repeat[1].address == action.address:
                        self._repeat = None
                    for older in tuple(pending):
                        if (older.address == action.address and older.stateful
                                and older.command in REPEATABLE_COMMANDS):
                            pending.remove(older)
                            self._coalesced_device_commands += 1
                            self.state.command_discarded(older)
                if len(pending) >= MAX_QUEUED_DEVICE_COMMANDS:
                    dropped = pending.popleft()
                    self._dropped_device_commands += 1
                    self.state.command_discarded(dropped)
                    _LOG.warning("Dropped oldest queued command for %s", dropped.address)
                pending.append(action)
            self._flush_queued_device_commands()
            if pending and self.clients.mqtt.connected:
                self.clients.mqtt.publish_status(self._bridge_status_payload(), retain=True)

    def _expire_queued_device_commands(self) -> None:
        pending = self._queued_device_commands
        while pending and self._expired(pending[0]):
            with self._devices_lock:
                action = pending.popleft()
                self._expired_device_commands += 1
            self.state.command_discarded(action)
            message = (
                f"Queued command {action.command.name} for {action.address} "
                f"expired after {time.monotonic() - action.received_at:.1f}s and was not sent"
            )
            _LOG.warning(message)
            if self.clients.mqtt.connected:
                self.clients.mqtt.publish_bridge_response(
                    {
                        "command": None,
                        "success": False,
                        "message": message,
                        "address": action.address,
                        "device_command": action.command.name,
                        "timestamp": time.time(),
                    },
                    retain=False,
                )

    def _flush_queued_device_commands(self) -> None:
        with self._drain_lock:
            pending = self._queued_device_commands
            while pending and self._repeat is None:
                self._expire_queued_device_commands()
                if not pending or self._device_command_queue_reason():
                    return
                with self._devices_lock:
                    action = pending.popleft()
                try:
                    self._send_device_command(action)
                except (ConnectionError, OSError) as exc:
                    with self._devices_lock:
                        pending.appendleft(action)
                    _LOG.warning("Paused command flush for %s: %s", action.address, exc)
                    return

    def _queue_status(self) -> dict:
        with self._devices_lock:
            pending = getattr(self, "_queued_device_commands", ())
            return {
                "queued_device_commands": len(pending),
                "dropped_device_commands": getattr(self, "_dropped_device_commands", 0),
                "expired_device_commands": getattr(self, "_expired_device_commands", 0),
                "coalesced_device_commands": getattr(self, "_coalesced_device_commands", 0),
                "queued_device_command_oldest_age_seconds": (
                    round(time.monotonic() - pending[0].received_at, 1) if pending else None
                ),
            }

    def _wire_callbacks(self) -> None:
        _LOG.info("Wiring bridge callbacks")
        self.clients.mqtt.set_command_callback(self._on_mqtt_command)
        self.clients.mqtt.set_bridge_command_callback(
            self._on_mqtt_bridge_command
        )
        self.clients.mqtt.set_connect_callback(self._on_mqtt_connected)
        self.clients.mqtt.set_disconnect_callback(self._on_mqtt_disconnected)
        self.clients.mochad.set_line_callback(self._on_mochad_line)
        self.clients.mochad.set_connect_callback(self._on_mochad_connected)
        self.clients.mochad.set_disconnect_callback(self._on_mochad_disconnected)
        _LOG.info("Bridge callbacks wired")

    def _install_signal_handlers(self) -> None:
        signal.signal(signal.SIGINT, self._handle_shutdown_signal)
        signal.signal(signal.SIGTERM, self._handle_shutdown_signal)

    def _handle_shutdown_signal(
        self,
        signum,
        frame,
    ) -> None:
        self._shutdown_requested = True

    def _on_mqtt_command(
        self,
        message: MqttCommandMessage,
    ) -> None:
        received = time.monotonic()
        self._submit(self._process_mqtt_command, message, command=True, received=received)

    def _process_mqtt_command(self, message: MqttCommandMessage, received: float) -> None:
        try:
            topic_address = Topics.parse_command_topic(
                message.topic,
                base_topic=self.config.mqtt_base_topic,
            )
        except ValueError:
            _LOG.warning(
                "Ignoring MQTT command with invalid topic %s",
                message.topic,
            )
            return

        if topic_address != message.device:
            _LOG.warning(
                "Ignoring MQTT command with mismatched topic device=%s topic=%s",
                message.device,
                message.topic,
            )
            return

        _LOG.info(
            "MQTT command received device=%s payload=%s topic=%s",
            message.device,
            repr(message.payload)[:64],
            message.topic,
        )
        command = self._parse_command_payload(message.payload)
        _LOG.debug(
            "MQTT payload parsed payload=%s command=%s",
            repr(message.payload)[:64],
            command.name if command is not None else None,
        )

        if command is None:
            _LOG.warning(
                "Ignoring unsupported MQTT command payload %s on %s",
                repr(message.payload)[:64],
                message.topic,
            )
            return

        try:
            address = normalize_address(message.device)
        except ValueError:
            _LOG.warning(
                "Ignoring MQTT command with invalid X10 address device=%s topic=%s",
                message.device,
                message.topic,
            )
            return

        if not self._address_allowed_by_config(address):
            # Do not create a device (or discovery) for an address the
            # operator excluded with X10_HOUSECODES.
            _LOG.warning(
                "Ignoring MQTT command for address excluded by X10_HOUSECODES device=%s command=%s",
                address,
                command.name,
            )
            if self.clients.mqtt.connected:
                self.clients.mqtt.publish_bridge_response(
                    {
                        "command": None,
                        "success": False,
                        "message": (
                            f"Address {address} is excluded by "
                            "X10_HOUSECODES; command ignored"
                        ),
                        "address": address,
                        "device_command": command.name,
                        "timestamp": time.time(),
                    },
                    retain=False,
                )
            return

        device = self._device_config(address)
        if command not in device.supported_commands:
            _LOG.warning(
                "Ignoring unsupported command device=%s type=%s command=%s",
                device.address,
                device.entity_type.name,
                command.name,
            )
            return

        try:
            encode_rf_command(address, command)
        except ValueError as exc:
            _LOG.warning(
                "Ignoring MQTT command that cannot be encoded device=%s command=%s error=%s",
                address,
                command.name,
                exc,
            )
            return

        self.execute_actions(self.state.request_command(address, command, received))

    def _on_mqtt_bridge_command(
        self,
        message: MqttBridgeCommandMessage,
    ) -> None:
        self._submit(self._process_mqtt_bridge_command, message, command=True)

    def _process_mqtt_bridge_command(
        self,
        message: MqttBridgeCommandMessage,
    ) -> None:
        _LOG.info(
            "MQTT bridge command received payload=%s topic=%s",
            repr(message.payload)[:64],
            message.topic,
        )
        command = self._parse_bridge_command_payload(message.payload)
        _LOG.debug(
            "MQTT bridge payload parsed payload=%s command=%s",
            repr(message.payload)[:64],
            command.name if command is not None else None,
        )

        if command is None:
            warning = (
                f"Ignoring unsupported MQTT bridge command payload "
                f"{repr(message.payload)[:64]} on {message.topic}"
            )
            _LOG.warning(warning)
            self.execute_action(
                self._bridge_response(
                    command=None,
                    success=False,
                    message=warning,
                )
            )
            return

        self._handle_bridge_command(command)

    def _handle_bridge_command(
        self,
        command: BridgeCommand,
    ) -> None:
        if command in {
            BridgeCommand.PRUNE_DISCOVERY,
            BridgeCommand.RESET_DISCOVERY,
        } and not self.config.enable_maintenance_buttons:
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=False,
                    message=(
                        "Maintenance command disabled; set "
                        "ENABLE_MAINTENANCE_BUTTONS=true to enable it."
                    ),
                )
            )
            return

        if command == BridgeCommand.PING:
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=True,
                    message="pong",
                )
            )
            return

        if command == BridgeCommand.STATUS:
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=True,
                    message="Bridge status returned.",
                    payload=self._bridge_status_payload(),
                )
            )
            return

        if command == BridgeCommand.SYNC:
            if not self.clients.mochad.connected:
                self.execute_action(
                    self._bridge_response(
                        command=command,
                        success=False,
                        message="Cannot sync because mochad is not connected.",
                    )
                )
                return

            try:
                self.execute_action(RequestStatusAction())
            except (ConnectionError, OSError) as exc:
                self.execute_action(
                    self._bridge_response(
                        command=command,
                        success=False,
                        message=f"Status sync request failed: {exc}",
                    )
                )
                return

            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=True,
                    message="Status sync requested from mochad.",
                )
            )
            return

        if command == BridgeCommand.REDISCOVER:
            published = self._publish_current_discovery()
            self._save_discovery_registry(self._desired_discovery_topics())
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=True,
                    message="Discovery messages republished.",
                    payload={"published": published},
                )
            )
            return

        if command == BridgeCommand.PRUNE_DISCOVERY:
            result = self._run_discovery_cleanup(force=True)
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=result.get("success", False),
                    message=result.get("message", "Discovery prune completed."),
                    payload=result,
                )
            )
            return

        if command == BridgeCommand.RESET_DISCOVERY:
            result = self._reset_discovery()
            self.execute_action(
                self._bridge_response(
                    command=command,
                    success=result.get("success", False),
                    message=result.get("message", "Discovery reset completed."),
                    payload=result,
                )
            )
            return

        raise TypeError(
            f"Unhandled bridge command {command.name}."
        )

    def _on_mqtt_connected(self) -> None:
        self._submit(self._process_mqtt_connected, transition="mqtt")

    def _process_mqtt_connected(self) -> None:
        _LOG.info("MQTT connected")
        self.execute_actions(self.state.mqtt_connected())
        self._publish_bridge_diagnostic_discovery()
        self._run_discovery_cleanup(force=False)
        self._write_health(
            "running" if self.state.available else "starting"
        )

    def _on_mqtt_disconnected(
        self,
        reason_code: int | None = None,
    ) -> None:
        if self._stopping:
            _LOG.info("MQTT connection closed during bridge shutdown")
            return
        self._submit(self._process_mqtt_disconnected, reason_code, transition="mqtt")

    def _process_mqtt_disconnected(
        self,
        reason_code: int | None = None,
    ) -> None:
        if self._stopping:
            _LOG.info("MQTT connection closed during bridge shutdown")
            return

        _LOG.warning("MQTT disconnected reason_code=%s", reason_code)

        self.execute_actions(self.state.mqtt_disconnected())
        self._write_health("starting")

    def _on_mochad_connected(self) -> None:
        self._submit(self._process_mochad_connected, transition="connect")

    def _process_mochad_connected(self) -> None:
        _LOG.info("mochad connected")
        # A processed disconnect already removed the previous socket's work.
        # Keep requests explicitly queued while offline.
        if self._socket_active:
            self._discard_pending()
        self._socket_active = True
        self._socket_generation = getattr(self.clients.mochad, "generation", None)
        self._last_health_request = time.monotonic()
        with self._devices_lock:
            self._mochad_diagnostics.health_updated_monotonic = None
        self.execute_actions(self.state.mochad_connected())
        self._request_mochad_diagnostics()
        self._write_health(
            "running" if self.state.available else "starting"
        )

    def _on_mochad_disconnected(
        self,
        error: Exception | None = None,
    ) -> None:
        if self._stopping:
            _LOG.info("mochad connection closed during bridge shutdown")
            return
        self._submit(self._process_mochad_disconnected, error, transition="disconnect")

    def _process_mochad_disconnected(
        self,
        error: Exception | None = None,
    ) -> None:
        if self._stopping:
            _LOG.info("mochad connection closed during bridge shutdown")
            return
        if error is not None:
            _LOG.warning("mochad disconnected: %s", error)
        else:
            _LOG.warning("mochad disconnected")

        self._discard_pending()
        self._socket_generation = None
        self._socket_active = False
        with self._devices_lock:
            self._mochad_diagnostics.usb_connected = None
            self._mochad_diagnostics.endpoints_ready = None
            self._mochad_diagnostics.transfers_ready = None
            self._mochad_diagnostics.health_updated_monotonic = None
            self._mochad_diagnostics.last_updated = time.time()
        self.execute_actions(self.state.mochad_disconnected())
        self._write_health("starting")

    def _on_mochad_line(
        self,
        line: str,
    ) -> None:
        received = time.monotonic()
        self._submit(self._process_mochad_line, line, received=received)

    def _process_mochad_line(
        self,
        line: str,
        received: float | None = None,
    ) -> None:
        line = line.strip("\r\n")
        _LOG.debug("mochad line received raw=%s", line)
        delay = 0 if received is None else time.monotonic() - received
        self._last_event_time = time.time() - delay

        if self._handle_mochad_diagnostic_line(line, received):
            return

        event = self.parser.parse_line(line)
        _LOG.debug(
            "mochad line parsed event_type=%s",
            type(event).__name__ if event is not None else "None",
        )
        if isinstance(event, IgnoredRfEvent):
            self._ignored_rf_count += 1
            _LOG.debug("Ignoring RF packet count=%d: %r", self._ignored_rf_count, event.raw)
            return
        self.execute_actions(self.state.apply(event))

    def _health_record(self, status: str, now: float) -> dict:
        mqtt_connected = bool(self.clients.mqtt.connected)
        mochad_connected = bool(self.clients.mochad.connected)
        if mqtt_connected and mochad_connected:
            self._disconnected_since = None
        elif self._disconnected_since is None:
            self._disconnected_since = now

        with self._devices_lock:
            diagnostics = self._mochad_diagnostics
            known = (
                diagnostics.usb_connected,
                diagnostics.endpoints_ready,
                diagnostics.transfers_ready,
            )
            usb_updated = diagnostics.health_updated_monotonic
            usb_age = None if usb_updated is None else round(time.monotonic() - usb_updated, 1)
            usb_ready = None if usb_age is None or None in known else all(known)
        return {
            "version": HEALTH_RECORD_VERSION,
            "status": status,
            "timestamp": round(now, 3),
            "mqtt_connected": mqtt_connected,
            "mochad_connected": mochad_connected,
            "disconnected_since": (
                None
                if self._disconnected_since is None
                else round(self._disconnected_since, 3)
            ),
            "usb_ready": usb_ready,
            "usb_health_age_seconds": usb_age,
            "last_event_timestamp": self._last_event_time,
            "dropped_mqtt_publishes": self._dropped_mqtt_publish_total(),
            "dropped_device_commands": self._dropped_device_commands,
            "expired_device_commands": self._expired_device_commands,
        }

    def _write_health(
        self,
        status: str,
    ) -> None:
        """Write the health record. One writer at a time; replace is atomic."""
        with self._health_lock:
            temp = self._health_file.with_name(
                f".{self._health_file.name}.tmp"
            )
            try:
                record = self._health_record(status, time.time())
                temp.write_text(
                    json.dumps(record, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                os.replace(temp, self._health_file)
            except OSError as exc:
                _LOG.warning(
                    "Could not write bridge health file path=%s error=%s",
                    self._health_file,
                    exc,
                )
                try:
                    temp.unlink()
                except OSError:
                    pass

    def _check_config_file_reload(
        self,
        force: bool = False,
    ) -> None:
        if self._config_file_path is None:
            return

        now = time.monotonic()

        if not force and now < self._next_config_reload_check:
            return

        self._next_config_reload_check = (
            now + self.config.config_reload_interval_seconds
        )
        signature = self._read_config_file_signature()

        if force or signature != self._config_file_signature:
            try:
                self._apply_runtime_config(load_config())
            except Exception as exc:
                _LOG.warning(
                    "Config file reload skipped, keeping the previous config path=%s error=%s",
                    self._config_file_path,
                    exc,
                    exc_info=not isinstance(exc, ConfigError),
                )
                return
            self._config_file_signature = signature

        if self._reload_discovery_pending and self.clients.mqtt.connected:
            try:
                self._publish_current_discovery()
                cleanup = self._run_discovery_cleanup(force=False)
                if not cleanup["success"]:
                    _LOG.warning("Config accepted. Discovery cleanup will retry")
                    return
                self.clients.mqtt.publish_status(self._bridge_status_payload(), retain=True)
            except Exception:
                _LOG.exception("Config accepted. Retrying discovery on the next reload check")
            else:
                self._reload_discovery_pending = False

    def _apply_runtime_config(
        self,
        new_config: Config,
    ) -> None:
        old_use_friendly_names = self.config.use_friendly_names
        old_allow_experimental = self.config.allow_experimental_profiles
        new_devices = {
            address: device
            for address, device in new_config.devices.items()
            if self._address_allowed_by_config(address)
        }

        with self._devices_lock:
            if (
                new_devices == self.devices
                and new_config.use_friendly_names == old_use_friendly_names
                and new_config.allow_experimental_profiles
                == old_allow_experimental
            ):
                _LOG.info("Config file reloaded with no runtime changes")
                return

            self.config = replace(
                self.config,
                devices=new_config.devices,
                use_friendly_names=new_config.use_friendly_names,
                allow_experimental_profiles=(
                    new_config.allow_experimental_profiles
                ),
            )
            self.devices = new_devices
            self._reload_discovery_pending = True
        _LOG.info(
            "Config file reloaded devices=%d friendly_names=%s "
            "allow_experimental_profiles=%s",
            len(self.devices),
            self.config.use_friendly_names,
            self.config.allow_experimental_profiles,
        )

    def _read_config_file_signature(
        self,
    ) -> tuple[int, int] | None:
        if self._config_file_path is None:
            return None

        try:
            stat = self._config_file_path.stat()
        except OSError:
            return None

        return (stat.st_mtime_ns, stat.st_size)

    def _devices_snapshot(self) -> dict[str, DeviceConfig]:
        with self._devices_lock:
            return dict(self.devices)

    def _device_config(
        self,
        address: str,
    ) -> DeviceConfig:
        address = address.strip().upper()

        with self._devices_lock:
            try:
                return self.devices[address]
            except KeyError:
                device = DeviceConfig(
                    address=address,
                    name=address,
                )
                self.devices[address] = device
                return device

    def _address_allowed_by_config(
        self,
        address: str,
    ) -> bool:
        if self.config.x10_housecodes is None:
            return True

        address = address.strip().upper()

        if not address:
            return False

        return address[0] in self.config.x10_housecodes

    def _publish_bridge_diagnostic_discovery(self) -> None:
        if not self.config.discovery_enabled:
            _LOG.info("MQTT discovery disabled; skipping bridge diagnostics")
            return

        for message in self.discovery.bridge_diagnostic_messages(
            self._mochad_diagnostics
        ):
            _LOG.info(
                "MQTT publish bridge discovery topic=%s retain=%s",
                message.topic,
                message.retain,
            )
            self.clients.mqtt.publish_discovery(message)

    def _publish_current_discovery(self) -> int:
        if not self.config.discovery_enabled:
            _LOG.info("MQTT discovery disabled; skipping entity publication")
            return 0

        messages: list[DiscoveryMessage] = []

        with self._devices_lock:
            devices = list(self.devices.values())

        for device in devices:
            messages.extend(
                self.discovery.discovery_messages(
                    device,
                    self._mochad_diagnostics,
                )
            )

        messages.extend(
            self.discovery.bridge_diagnostic_messages(
                self._mochad_diagnostics
            )
        )

        for message in messages:
            _LOG.info(
                "MQTT publish discovery topic=%s retain=%s",
                message.topic,
                message.retain,
            )
            if self.clients.mqtt.publish_discovery(message) is False:
                raise ConnectionError(f"MQTT rejected discovery for {message.topic}")

        self._discovery_metadata = self._current_discovery_metadata()
        return len(messages)

    def _run_discovery_cleanup(
        self,
        force: bool,
    ) -> dict:
        if not self.config.discovery_enabled:
            return {
                "success": True,
                "message": "MQTT discovery is disabled.",
                "desired": 0,
                "tracked": 0,
                "stale": 0,
                "obsolete": 0,
                "cleanup_enabled": self.config.discovery_cleanup,
            }

        desired_topics = self._desired_discovery_topics()
        obsolete_topics = self.discovery.obsolete_bridge_discovery_topics()

        # Older releases retained a prune button that published to a retired
        # topic. Tombstone it even when general discovery cleanup is disabled
        # so Home Assistant cannot keep presenting a control that cannot work.
        for topic in sorted(obsolete_topics):
            _LOG.info(
                "MQTT clear obsolete discovery topic=%s",
                topic,
            )
            if self.clients.mqtt.publish_discovery(self._empty_discovery_message(topic)) is False:
                return {"success": False, "message": f"MQTT rejected cleanup for {topic}"}

        if not force and not self.config.discovery_cleanup:
            try:
                previous_topics = self.discovery_registry.load()
            except DiscoveryRegistryError as exc:
                _LOG.warning(
                    "Discovery registry load failed while cleanup disabled: %s",
                    exc,
                )
                previous_topics = set()

            previous_topics -= obsolete_topics
            saved = self._save_discovery_registry(
                previous_topics | desired_topics
            )
            _LOG.info(
                "Discovery registry updated desired=%d tracked=%d cleanup_enabled=%s registry=%s",
                len(desired_topics),
                len(previous_topics | desired_topics),
                self.config.discovery_cleanup,
                self.config.discovery_registry_path,
            )
            return {
                "success": saved,
                "message": "Discovery registry updated.",
                "desired": len(desired_topics),
                "tracked": len(previous_topics | desired_topics),
                "stale": len(previous_topics - desired_topics),
                "obsolete": len(obsolete_topics),
                "cleanup_enabled": self.config.discovery_cleanup,
            }

        try:
            previous_topics = self.discovery_registry.load()
        except DiscoveryRegistryError as exc:
            _LOG.warning(
                "Discovery cleanup skipped: %s",
                exc,
            )
            return {
                "success": False,
                "message": f"Discovery cleanup skipped: {exc}",
                "desired": len(desired_topics),
                "stale": 0,
                "obsolete": len(obsolete_topics),
                "cleanup_enabled": self.config.discovery_cleanup,
            }

        previous_topics -= obsolete_topics
        stale_topics = sorted(previous_topics - desired_topics)

        for topic in stale_topics:
            _LOG.info(
                "MQTT clear stale discovery topic=%s",
                topic,
            )
            if self.clients.mqtt.publish_discovery(self._empty_discovery_message(topic)) is False:
                return {"success": False, "message": f"MQTT rejected cleanup for {topic}"}

        if not self._save_discovery_registry(desired_topics):
            return {
                "success": False,
                "message": "Discovery cleanup ran but registry save failed.",
                "desired": len(desired_topics),
                "stale": len(stale_topics),
                "cleanup_enabled": self.config.discovery_cleanup,
            }

        _LOG.info(
            "Discovery cleanup complete desired=%d stale=%d registry=%s",
            len(desired_topics),
            len(stale_topics),
            self.config.discovery_registry_path,
        )
        return {
            "success": True,
            "message": "Discovery cleanup complete.",
            "desired": len(desired_topics),
            "stale": len(stale_topics),
            "obsolete": len(obsolete_topics),
            "cleanup_enabled": self.config.discovery_cleanup,
        }

    def _reset_discovery(self) -> dict:
        if not self.config.discovery_enabled:
            return {
                "success": True,
                "message": "MQTT discovery is disabled.",
                "cleared": 0,
            }

        desired_topics = self._desired_discovery_topics()

        try:
            registry_topics = self.discovery_registry.load()
        except DiscoveryRegistryError as exc:
            _LOG.warning(
                "Discovery registry load failed before reset: %s",
                exc,
            )
            registry_topics = set()

        topics_to_clear = sorted(desired_topics | registry_topics)

        for topic in topics_to_clear:
            _LOG.info(
                "MQTT clear discovery topic=%s",
                topic,
            )
            self.clients.mqtt.publish_discovery(
                self._empty_discovery_message(topic)
            )

        saved = self._save_discovery_registry(set())

        return {
            "success": saved,
            "message": "Discovery reset complete."
            if saved
            else "Discovery reset ran but registry save failed.",
            "cleared": len(topics_to_clear),
        }

    def _desired_discovery_topics(self) -> set[str]:
        if not self.config.discovery_enabled:
            return set()

        messages = []

        with self._devices_lock:
            devices = list(self.devices.values())

        for device in devices:
            messages.extend(
                self.discovery.discovery_messages(
                    device,
                    self._mochad_diagnostics,
                )
            )

        messages.extend(
            self.discovery.bridge_diagnostic_messages(
                self._mochad_diagnostics
            )
        )

        return {message.topic for message in messages}

    def _save_discovery_registry(
        self,
        desired_topics: set[str],
    ) -> bool:
        if not self.config.discovery_enabled:
            return True

        try:
            self.discovery_registry.save(desired_topics)
        except DiscoveryRegistryError as exc:
            _LOG.warning(
                "Discovery registry save failed: %s",
                exc,
            )
            return False

        return True

    @staticmethod
    def _empty_discovery_message(
        topic: str,
    ) -> DiscoveryMessage:
        return DiscoveryMessage(
            topic=topic,
            payload="",
            retain=True,
        )

    def _request_mochad_diagnostics(self) -> None:
        for command in ("hello", "capabilities", "health"):
            try:
                _LOG.info("Requesting mochad diagnostic command=%s", command)
                self.execute_action(
                    SendMochadCommandAction(command=command)
                )
            except (ConnectionError, OSError) as exc:
                _LOG.warning(
                    "mochad diagnostic request failed command=%s error=%s",
                    command,
                    exc,
                )
                return

    def _mochad_health_supported(self) -> bool:
        diagnostics = self._mochad_diagnostics
        return (
            "health" in diagnostics.commands
            or diagnostics.health_last_updated is not None
        )

    def _mochad_health_fresh(self) -> bool:
        updated = self._mochad_diagnostics.health_updated_monotonic
        return updated is not None and time.monotonic() - updated < MOCHAD_HEALTH_MAX_AGE

    def _poll_mochad_health(self) -> None:
        if not self.clients.mochad.connected or not self._mochad_health_supported():
            return
        now = time.monotonic()
        if now - self._last_health_request < MOCHAD_HEALTH_INTERVAL:
            return
        self._last_health_request = now
        with self._devices_lock:
            stale = not self._mochad_health_fresh()
            if stale:
                self._mochad_diagnostics.usb_connected = None
                self._mochad_diagnostics.endpoints_ready = None
                self._mochad_diagnostics.transfers_ready = None
        if stale:
            _LOG.warning("mochad USB health is stale; commands wait for a fresh health response")
            if self.clients.mqtt.connected:
                self.clients.mqtt.publish_status(self._bridge_status_payload(), retain=True)
        try:
            self.clients.mochad.send_line("health", expect_reply=True)
        except (ConnectionError, OSError) as exc:
            _LOG.warning("mochad health refresh failed: %s", exc)

    def _current_discovery_metadata(self) -> tuple:
        diagnostics = self._mochad_diagnostics
        return (diagnostics.daemon, diagnostics.version, diagnostics.controller)

    def _handle_mochad_diagnostic_line(
        self,
        line: str,
        received: float | None = None,
    ) -> bool:
        if not line.startswith("{"):
            return False

        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return False

        if not isinstance(payload, dict):
            return False

        kind = self._mochad_diagnostic_kind(payload)

        if kind is None:
            return False

        with self._devices_lock:
            previous_health = (
                self._mochad_diagnostics.usb_connected,
                self._mochad_diagnostics.endpoints_ready,
                self._mochad_diagnostics.transfers_ready,
            )
            if (kind == "health" and received is not None
                    and time.monotonic() - received >= MOCHAD_HEALTH_MAX_AGE):
                _LOG.warning("Discarding stale mochad health response")
                return True
            self._merge_mochad_diagnostics(payload, received)
            health_changed = previous_health != (
                self._mochad_diagnostics.usb_connected,
                self._mochad_diagnostics.endpoints_ready,
                self._mochad_diagnostics.transfers_ready,
            )
        _LOG.log(
            logging.INFO if kind != "health" or health_changed else logging.DEBUG,
            "mochad diagnostic received kind=%s version=%s controller=%s usb_connected=%s",
            kind,
            self._mochad_diagnostics.version,
            self._mochad_diagnostics.controller,
            self._mochad_diagnostics.usb_connected,
        )

        if kind == "health":
            self._flush_queued_device_commands()

        if self.clients.mqtt.connected:
            self.clients.mqtt.publish_status(
                self._bridge_status_payload(),
                retain=True,
            )

            if kind in {"hello", "health"} and (
                self._current_discovery_metadata() != self._discovery_metadata
            ):
                self._publish_current_discovery()
                self._save_discovery_registry(
                    self._desired_discovery_topics()
                )

        return True

    @staticmethod
    def _mochad_diagnostic_kind(
        payload: dict,
    ) -> str | None:
        if payload.get("diagnostics") is True and "daemon" in payload:
            return "hello"

        if payload.get("json") is True and "commands" in payload:
            return "capabilities"

        if "usb_connected" in payload or "controller" in payload:
            return "health"

        return None

    def _merge_mochad_diagnostics(
        self,
        payload: dict,
        received: float | None = None,
    ) -> None:
        diagnostics = self._mochad_diagnostics
        diagnostics.last_updated = time.time()
        if self._mochad_diagnostic_kind(payload) == "health":
            ready_fields = ("usb_connected", "endpoints_ready", "transfers_ready")
            valid = type(payload.get("usb_connected")) is bool and all(
                type(payload[field]) is bool for field in ready_fields if field in payload
            )
            sample = time.monotonic() if received is None else received
            diagnostics.health_updated_monotonic = sample if valid else None
            if valid:
                diagnostics.health_last_updated = diagnostics.last_updated - (time.monotonic() - sample)

        for field_name in (
            "daemon",
            "version",
            "upstream_base",
            "diagnostics",
            "json",
            "single_line",
            "raw_data",
            "uptime_seconds",
            "usb_connected",
            "controller",
            "endpoints_ready",
            "transfers_ready",
            "clients_total",
            "listeners",
        ):
            if field_name in payload:
                value = payload[field_name]
                if field_name in {"usb_connected", "endpoints_ready", "transfers_ready"}:
                    value = value if type(value) is bool else None
                setattr(diagnostics, field_name, value)

        for field_name in ("commands", "legacy_commands"):
            if field_name in payload and isinstance(payload[field_name], list):
                setattr(
                    diagnostics,
                    field_name,
                    tuple(str(item) for item in payload[field_name]),
                )

    def _bridge_status_payload(
        self,
        status: str | None = None,
        mqtt_connected: bool | None = None,
        mochad_connected: bool | None = None,
    ) -> dict:
        snapshot = self.state.snapshot()
        status = status or ("online" if self.state.available else "offline")

        return {
            "bridge": {
                "name": BRIDGE_NAME,
                "version": BRIDGE_VERSION,
            },
            "status": status,
            "available": self.state.available,
            "mqtt_connected": (
                self.clients.mqtt.connected
                if mqtt_connected is None
                else mqtt_connected
            ),
            "mochad_connected": (
                self.clients.mochad.connected
                if mochad_connected is None
                else mochad_connected
            ),
            "configured_devices": len(self.devices),
            "known_devices": len(snapshot),
            "state_evidence": {
                "confidence": {
                    confidence.value: sum(
                        state.confidence is confidence
                        for state in snapshot.values()
                    )
                    for confidence in StateConfidence
                },
                "stale": sum(state.stale for state in snapshot.values()),
                "physical_confirmation": {
                    confirmation.value: sum(
                        state.physical_confirmation is confirmation
                        for state in snapshot.values()
                    )
                    for confirmation in PhysicalConfirmation
                },
            },
            "dropped_mqtt_publishes": self._dropped_mqtt_publish_total(),
            **self._queue_status(),
            "mqtt": self._mqtt_status_payload(),
            "mochad": self._mochad_diagnostics_payload(),
            "device_profiles": {
                "allow_experimental": (
                    getattr(
                        self.config,
                        "allow_experimental_profiles",
                        False,
                    )
                ),
                "configured": configured_profile_diagnostics(self._devices_snapshot()),
            },
        }

    def _mqtt_status_payload(self) -> dict:
        tls_config = self.config.mqtt_tls

        return {
            "tls": {
                "enabled": tls_config.enabled,
                "custom_ca": bool(tls_config.ca_file),
                "client_certificate": bool(
                    tls_config.cert_file and tls_config.key_file
                ),
            },
        }

    def _mochad_diagnostics_payload(self) -> dict:
        diagnostics = self._mochad_diagnostics

        return {
            "daemon": diagnostics.daemon,
            "version": diagnostics.version,
            "upstream_base": diagnostics.upstream_base,
            "features": {
                "diagnostics": diagnostics.diagnostics,
                "json": diagnostics.json,
                "single_line": diagnostics.single_line,
                "raw_data": diagnostics.raw_data,
            },
            "health": {
                "last_updated": diagnostics.health_last_updated,
                "fresh": self._mochad_health_fresh(),
                "uptime_seconds": diagnostics.uptime_seconds,
                "usb_connected": diagnostics.usb_connected,
                "controller": diagnostics.controller,
                "endpoints_ready": diagnostics.endpoints_ready,
                "transfers_ready": diagnostics.transfers_ready,
            },
            "last_updated": diagnostics.last_updated,
        }

    @staticmethod
    def _bridge_response(
        command: BridgeCommand | None,
        success: bool,
        message: str,
        payload: dict | None = None,
    ) -> PublishBridgeResponseAction:
        return PublishBridgeResponseAction(
            command=command,
            success=success,
            message=message,
            payload=payload or {},
        )

    @staticmethod
    def _parse_command_payload(
        payload: str,
    ) -> Command | None:
        return COMMAND_PAYLOADS.get(
            payload.strip().upper()
        )

    @staticmethod
    def _parse_bridge_command_payload(
        payload: str,
    ) -> BridgeCommand | None:
        normalized = payload.strip().upper()

        if not normalized:
            return None

        normalized = normalized.replace("-", "_").replace(" ", "_")

        try:
            return BridgeCommand[normalized]
        except KeyError:
            return BRIDGE_COMMAND_ALIASES.get(normalized)
