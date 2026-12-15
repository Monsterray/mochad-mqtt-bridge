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
    release.set()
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
        reconnect_delay=30.0,  # keep the second attempt out of the test window
        read_timeout=0.01,
        idle_timeout=0.1,
        socket_factory=factory,
    )
    client.set_connect_callback(lambda: connects.append(1))
    client.set_disconnect_callback(disconnects.append)
    client.start()
    try:
        assert wait_until(lambda: len(disconnects) == 1)
        assert len(sockets) == 1 and sockets[0].closed
        assert len(connects) == 1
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
