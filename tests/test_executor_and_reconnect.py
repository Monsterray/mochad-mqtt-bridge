"""B7/B8 (single action executor) and B11/B12 (mochad socket liveness, reconnect)."""

import socket
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from bridge import Bridge
from config import ConfigError, load_config
from mochad_client import MochadClient
from models import Command
from mqtt_client import MqttCommandMessage
from tests.test_bridge_commands import FakeMochadClient, FakeMqttClient, minimal_config


def command(device, payload):
    return MqttCommandMessage(device, payload, f"x10/{device}/command")


def make_bridge():
    return Bridge(
        minimal_config(),
        mqtt_client=FakeMqttClient(),
        mochad_client=FakeMochadClient(),
    )


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# ---- B7 / B8 -----------------------------------------------------------

def test_callback_does_not_sleep_for_command_repeats():
    bridge = make_bridge()
    device = bridge._device_config("A1")
    bridge.devices["A1"] = replace(
        device, command_repeats=3, command_repeat_delay_ms=400
    )
    bridge._start_executor()
    try:
        started = time.monotonic()
        bridge._on_mqtt_command(command("A1", "ON"))
        elapsed = time.monotonic() - started
        assert elapsed < 0.2, f"callback blocked for {elapsed:.3f}s"
        # The repeats (2 x 400 ms of sleep) happen on the executor thread.
        assert wait_until(
            lambda: bridge.clients.mochad.sent_lines == ["rf A1 on"] * 3
        )
    finally:
        bridge._stop_executor()


def test_callback_returns_while_executor_is_busy():
    bridge = make_bridge()
    release = threading.Event()
    bridge._start_executor()
    try:
        bridge._executor_queue.put(lambda: release.wait(5))
        started = time.monotonic()
        bridge._on_mqtt_command(command("A1", "ON"))
        bridge._on_mochad_line("01/01 00:00:00 Rx RF HouseUnit: A1 Func: On")
        assert time.monotonic() - started < 0.2
    finally:
        release.set()
        bridge._stop_executor()


def test_two_threads_publish_in_order_and_last_state_equals_snapshot():
    for _ in range(5):
        bridge = make_bridge()
        bridge._start_executor()
        barrier = threading.Barrier(2)
        on = "01/01 00:00:00 Rx RF HouseUnit: A1 Func: On"
        off = "01/01 00:00:00 Rx RF HouseUnit: A1 Func: Off"

        def paho():
            barrier.wait()
            for _ in range(100):
                bridge._on_mqtt_command(command("A1", "ON"))
                bridge._on_mqtt_command(command("A1", "OFF"))

        def reader():
            barrier.wait()
            for _ in range(100):
                bridge._on_mochad_line(on)
                bridge._on_mochad_line(off)

        threads = [threading.Thread(target=paho), threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        bridge._stop_executor()  # drains queued work before returning

        published = [s for d, s, _ in bridge.clients.mqtt.states if d == "A1"]
        assert published, "nothing was published"
        assert published[-1] == bridge.state.snapshot()["A1"].current_state


def test_stop_drains_queue_then_joins():
    bridge = make_bridge()
    bridge._start_executor()
    done = []
    for i in range(20):
        bridge._executor_queue.put(lambda i=i: done.append(i))
    bridge._stop_executor()
    assert done == list(range(20))
    assert bridge._executor_thread is None


def test_stop_with_stuck_task_drops_and_logs(monkeypatch, caplog):
    import bridge as bridge_module

    monkeypatch.setattr(bridge_module, "EXECUTOR_JOIN_TIMEOUT", 0.1)
    bridge = make_bridge()
    release = threading.Event()
    bridge._start_executor()
    bridge._executor_queue.put(lambda: release.wait(5))
    bridge._executor_queue.put(lambda: None)
    with caplog.at_level("WARNING"):
        bridge._stop_executor()
    worker = bridge._executor_thread
    assert worker is not None and worker.is_alive()
    release.set()
    worker.join(2)
    assert not worker.is_alive()
    assert "dropped 1 queued task" in caplog.text


def test_tasks_run_inline_without_executor():
    bridge = make_bridge()
    ran = []
    bridge._submit(ran.append, 1)
    assert ran == [1]


# ---- B11 ---------------------------------------------------------------

class SilentSocket:
    """Connects, then never delivers data (half-open peer)."""

    def __init__(self):
        self.closed = False
        self.options = []

    def settimeout(self, timeout):
        pass

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))

    def recv(self, size):
        time.sleep(0.01)
        raise TimeoutError

    def sendall(self, data):
        pass

    def close(self):
        self.closed = True


def test_idle_socket_reconnects_once_and_reports_one_disconnect():
    sockets = []

    def factory(address, timeout):
        sock = SilentSocket()
        sockets.append(sock)
        return sock

    connects, disconnects = [], []
    client = MochadClient(
        "mochad",
        reconnect_delay=0.01,
        read_timeout=0.01,
        idle_timeout=0.1,
        socket_factory=factory,
    )
    def probe():
        connects.append(1)
        client.send_line("health", expect_reply=True)

    client.set_connect_callback(probe)
    client.set_disconnect_callback(disconnects.append)
    client.start()
    try:
        assert wait_until(lambda: len(connects) == 2)
        assert sockets[0].closed and not sockets[1].closed
        assert len(disconnects) == 1
        assert "no data from mochad" in str(disconnects[0])
    finally:
        client.stop()


def test_keepalive_is_enabled_on_the_socket():
    sock = SilentSocket()
    client = MochadClient("mochad", socket_factory=lambda a, t: sock)
    client.connect()
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1) in sock.options
    assert len(sock.options) >= 2
    client.disconnect()


def test_data_resets_idle_timer():
    class Chatty(SilentSocket):
        def __init__(self):
            super().__init__()
            self.n = 0

        def recv(self, size):
            time.sleep(0.04)
            self.n += 1
            return b"x\n" if self.n < 8 else (_ for _ in ()).throw(TimeoutError)

    client = MochadClient(
        "mochad", read_timeout=0.01, idle_timeout=0.1,
        socket_factory=lambda a, t: Chatty(),
    )
    errors = []
    client.set_connect_callback(lambda: client.send_line("health", expect_reply=True))
    client.set_disconnect_callback(errors.append)
    client.start()
    try:
        time.sleep(0.25)  # > idle_timeout, but data kept arriving
        assert errors == []
    finally:
        client.stop()


# ---- B12 ---------------------------------------------------------------

def test_refusing_socket_gives_one_callback_and_growing_delays(monkeypatch):
    attempts = []

    def factory(address, timeout):
        attempts.append(1)
        raise ConnectionRefusedError("refused")

    client = MochadClient("mochad", reconnect_delay=5.0, socket_factory=factory)
    delays = []
    callbacks = []
    client.set_disconnect_callback(callbacks.append)

    def fake_wait(delay):
        delays.append(delay)
        if len(delays) >= 8:
            client._running = False

    monkeypatch.setattr(client, "_wait_before_reconnect", fake_wait)
    client._running = True
    client._run()

    assert len(attempts) == 8
    assert len(callbacks) == 1
    assert all(5.0 <= d <= 60.0 for d in delays)
    assert delays[3] > delays[0]
    assert max(delays) > 30.0


def test_failure_log_at_most_once_per_minute(caplog):
    client = MochadClient("mochad")
    with caplog.at_level("DEBUG", logger="mochad_client"):
        for _ in range(5):
            client._log_failure(ConnectionRefusedError("x"))
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


def test_disconnect_after_connect_then_failures_reports_once_each_outage(monkeypatch):
    results = iter(["ok", "fail", "fail", "ok", "fail"])

    class Eof(SilentSocket):
        def recv(self, size):
            return b""

    def factory(address, timeout):
        if next(results) == "fail":
            raise ConnectionRefusedError("refused")
        return Eof()

    client = MochadClient("mochad", reconnect_delay=5.0, socket_factory=factory)
    events = []
    client.set_connect_callback(lambda: events.append("up"))
    client.set_disconnect_callback(lambda e: events.append("down"))
    count = []

    def fake_wait(delay):
        count.append(delay)
        if len(count) >= 5:
            client._running = False

    monkeypatch.setattr(client, "_wait_before_reconnect", fake_wait)
    client._running = True
    client._run()
    assert events == ["up", "down", "up", "down"]


# ---- env var rule ------------------------------------------------------

def test_idle_timeout_env_var_parser(monkeypatch):
    monkeypatch.delenv("MOCHAD_IDLE_TIMEOUT_SECONDS", raising=False)
    assert load_config().mochad_idle_timeout_seconds == 120.0
    monkeypatch.setenv("MOCHAD_IDLE_TIMEOUT_SECONDS", "45")
    assert load_config().mochad_idle_timeout_seconds == 45.0
    monkeypatch.setenv("MOCHAD_IDLE_TIMEOUT_SECONDS", "0")
    with pytest.raises(ConfigError):
        load_config()


def test_idle_timeout_env_var_documented_everywhere():
    root = Path(__file__).resolve().parent.parent
    for name in (".env.example", "docker-compose.yml", "docs/configuration.md"):
        assert "MOCHAD_IDLE_TIMEOUT_SECONDS" in (root / name).read_text(), name


def test_blocked_executor_bounds_admission_and_rejects_expired_work(monkeypatch):
    from tests.test_queue_ttl import usb

    bridge = make_bridge()
    entered, release = threading.Event(), threading.Event()
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    bridge._start_executor()
    try:
        bridge._submit(lambda: (entered.set(), release.wait(3)))
        assert entered.wait(2)
        bridge._on_mochad_line(usb(True))
        for _ in range(300):
            bridge._on_mqtt_command(command("D1", "ON"))
        assert 0 < bridge._executor_queue.qsize() <= 256
        clock[0] = 161.0
    finally:
        release.set()
        bridge._stop_executor()
    assert "D1" not in bridge.devices
    assert bridge.state.snapshot() == {}
    assert not bridge.clients.mochad.sent_lines
    assert bridge._mochad_diagnostics.health_updated_monotonic is None
    assert bridge._queue_status()["expired_device_commands"] > 0


def test_delayed_command_and_ready_reply_cannot_cross_reconnect(tmp_path):
    from tests.test_queue_ttl import usb

    bridge = make_bridge()
    bridge._health_file = tmp_path / "health"
    bridge.clients.mochad.request_status = lambda: None
    bridge._on_mochad_line(usb(False))
    bridge._on_mqtt_command(command("D2", "ON"))
    release = threading.Event()
    bridge._start_executor()
    try:
        bridge._submit(lambda: release.wait(3))
        bridge._on_mqtt_command(command("D1", "ON"))
        bridge._on_mochad_line(usb(True))
        bridge._on_mochad_disconnected()
        bridge._on_mochad_connected()
        bridge._on_mochad_line(usb(True))
    finally:
        release.set()
        bridge._stop_executor()
    assert "D1" not in bridge.state.snapshot()
    assert bridge.state.snapshot()["D2"].pending_command is None
    assert not any(line.startswith("rf") for line in bridge.clients.mochad.sent_lines)


def test_control_event_runs_between_repeats_and_shutdown_interrupts_delay(tmp_path):
    from tests.test_queue_ttl import usb

    bridge = make_bridge()
    bridge._health_file = tmp_path / "health"
    bridge.devices["D1"] = replace(
        bridge._device_config("D1"), command_repeats=3, command_repeat_delay_ms=5000
    )
    bridge._start_executor()
    try:
        bridge._on_mqtt_command(command("D1", "ON"))
        assert wait_until(lambda: bridge._repeat is not None, timeout=1)
        bridge._on_mochad_line(usb(False))
        assert wait_until(lambda: bridge._mochad_diagnostics.usb_connected is False, timeout=1)
    finally:
        start = time.monotonic()
        bridge.stop()
    assert time.monotonic() - start < 1
    assert bridge.clients.mochad.sent_lines == ["rf D1 on"]


def test_shutdown_closes_admission_before_final_retained_publish(monkeypatch, tmp_path):
    import bridge as module

    monkeypatch.setattr(module, "EXECUTOR_JOIN_TIMEOUT", 0.05)
    bridge = make_bridge()
    bridge._health_file = tmp_path / "health"
    entered, release = threading.Event(), threading.Event()
    bridge._start_executor()
    worker = bridge._executor_thread
    bridge._submit(lambda: (entered.set(), release.wait(3)))
    assert entered.wait(2)
    bridge._on_mqtt_command(command("D1", "ON"))
    stopping = threading.Thread(target=bridge.stop)
    stopping.start()
    try:
        assert wait_until(lambda: bridge._stopping)
        time.sleep(0.1)
        assert bridge._executor_thread is worker and worker.is_alive()
        assert not bridge.clients.mqtt.availability
        bridge._on_mqtt_command(command("D2", "ON"))
        bridge._on_mqtt_connected()
    finally:
        release.set()
        stopping.join(2)
    assert not stopping.is_alive()
    bridge._on_mqtt_command(command("D3", "ON"))
    assert not bridge.clients.mochad.sent_lines
    assert bridge.state.snapshot() == {}
    assert bridge.clients.mqtt.availability == [(False, True, 1, True)]
    assert bridge.clients.mqtt.status_payloads[-1][0]["status"] == "shutdown"


def test_quiet_legacy_and_short_timeout_between_polls(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    class Quiet(SilentSocket):
        def recv(self, size):
            now[0] += 30
            if now[0] == 150:
                client.send_line("health", expect_reply=True)
                return b"reply\n"
            if now[0] == 210:
                return b""
            raise TimeoutError

    client = MochadClient("mochad", idle_timeout=10, socket_factory=lambda a, t: Quiet())
    client.connect()
    client._running = True
    client._read_loop()
    assert now[0] == 210
    client.disconnect()


def test_accept_then_close_keeps_backing_off(monkeypatch):
    class Eof(SilentSocket):
        def recv(self, size):
            return b""

    client = MochadClient("mochad", socket_factory=lambda a, t: Eof())
    delays = []

    def wait(delay):
        delays.append(delay)
        if len(delays) == 5:
            client._running = False

    monkeypatch.setattr(client, "_wait_before_reconnect", wait)
    monkeypatch.setattr("mochad_client.random.uniform", lambda a, b: 1)
    client._running = True
    client._run()
    assert delays == [5, 10, 20, 40, 60]


def test_delayed_ready_reply_keeps_original_sample_time(monkeypatch):
    from tests.test_queue_ttl import usb

    bridge = make_bridge()
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    release = threading.Event()
    bridge._start_executor()
    try:
        bridge._submit(lambda: release.wait(2))
        bridge._on_mochad_line(usb(True))
        now[0] = 149
    finally:
        release.set()
        bridge._stop_executor()
    assert bridge._mochad_diagnostics.health_updated_monotonic == 100
    now[0] = 161
    assert bridge._device_command_queue_reason() is not None


def test_transport_refuses_old_socket_generation():
    client = MochadClient("mochad", socket_factory=lambda a, t: SilentSocket())
    client.connect()
    old = client.generation
    client.disconnect()
    client.connect()
    with pytest.raises(ConnectionError, match="connection changed"):
        client.send_line("rf D1 on", generation=old)
    client.disconnect()
