import threading
import time

import pytest

from mochad_client import MAX_READ_BUFFER_CHARS, MochadClient
from tests.test_mqtt_client import FakePahoClient, FakePublishResult
from mqtt_client import MqttClient


class SlowSocket:
    """sendall() writes in two halves with a pause, so overlap would show."""

    def __init__(self):
        self.wire = []

    def sendall(self, data):
        mid = len(data) // 2
        self.wire.append(data[:mid])
        time.sleep(0.01)
        self.wire.append(data[mid:])


def test_concurrent_send_line_never_interleaves():
    client = MochadClient(host="mochad")
    client._socket = SlowSocket()
    lines = ["pl A1 on", "pl B2 off", "health", "pl C3 dim 5"]

    threads = [
        threading.Thread(target=client.send_line, args=(line,))
        for line in lines * 3
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wire = b"".join(client._socket.wire).decode().split("\n")[:-1]
    assert sorted(wire) == sorted(lines * 3)


class FloodSocket:
    def __init__(self):
        self.reads = 0

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        self.reads += 1
        return b"x" * size


def test_read_buffer_without_newline_is_capped_and_reconnects():
    client = MochadClient(host="mochad")
    sock = FloodSocket()
    client._socket = sock
    client._running = True

    with pytest.raises(ConnectionError, match="without a newline"):
        client._read_loop()

    assert sock.reads * 4096 <= MAX_READ_BUFFER_CHARS + 4096


def test_oversized_buffer_with_newlines_is_not_rejected():
    client = MochadClient(host="mochad")
    lines = []
    client.set_line_callback(lines.append)
    chunks = [(b"a" * 100 + b"\n") * 40, b""]

    class Sock:
        def recv(self, size):
            return chunks.pop(0)

    client._socket = Sock()
    client._running = True
    client._read_loop()
    assert len(lines) == 40


class RejectingPaho(FakePahoClient):
    rc_value = 4

    def publish(self, topic, payload=None, qos=0, retain=False):
        result = FakePublishResult(self)
        result.rc = self.rc_value
        return result


def test_publish_rc_nonzero_is_counted():
    client = MqttClient(host="h", client_factory=lambda _id: RejectingPaho())
    client.publish("x10/a", "1")
    client.publish("x10/b", "2", wait=True)
    assert client.publish_failures == 2


def test_publish_rc_zero_is_not_counted():
    paho = RejectingPaho()
    paho.rc_value = 0
    client = MqttClient(host="h", client_factory=lambda _id: paho)
    client.publish("x10/a", "1")
    assert client.publish_failures == 0
