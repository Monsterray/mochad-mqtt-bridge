"""
mochad TCP transport client.

This module owns TCP connection management, line-oriented reading, sending raw
commands, and callbacks. It does not parse the mochad protocol or modify state.
"""

from __future__ import annotations

import logging
import random
import socket
import threading
import time
from collections.abc import Callable

_LOG = logging.getLogger(__name__)
_LOG.addHandler(logging.NullHandler())


LineCallback = Callable[[str], None]
ConnectionCallback = Callable[[], None]
DisconnectCallback = Callable[[Exception | None], None]
SocketFactory = Callable[[tuple[str, int], float | None], socket.socket]

DEFAULT_IDLE_TIMEOUT_SECONDS = 120.0
MAX_RECONNECT_DELAY_SECONDS = 60.0
FAILURE_LOG_INTERVAL_SECONDS = 60.0
KEEPALIVE_IDLE_SECONDS = 30
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3
MAX_READ_BUFFER_CHARS = 64 * 1024


class MochadIdleError(ConnectionError):
    """Raised when nothing was received from mochad within the idle limit."""


class MochadClient:
    """
    Thin line-oriented TCP client for mochad.
    """

    def __init__(
        self,
        host: str,
        port: int = 1099,
        reconnect_delay: float = 5.0,
        connect_timeout: float = 2.0,
        read_timeout: float = 1.0,
        debug_wire: bool = False,
        socket_factory: SocketFactory | None = None,
        idle_timeout: float | None = DEFAULT_IDLE_TIMEOUT_SECONDS,
        max_reconnect_delay: float = MAX_RECONNECT_DELAY_SECONDS,
    ) -> None:
        self.host = host
        self.port = port
        self.reconnect_delay = reconnect_delay
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.debug_wire = debug_wire
        self.idle_timeout = idle_timeout
        self.max_reconnect_delay = max_reconnect_delay
        self._socket_factory = socket_factory or socket.create_connection
        self._socket: socket.socket | None = None
        self._socket_lock = threading.Lock()
        self.generation = 0
        self._awaiting_since: float | None = None
        # Serializes writes so two threads never interleave bytes of two lines.
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._thread: threading.Thread | None = None
        self._line_callback: LineCallback | None = None
        self._connect_callback: ConnectionCallback | None = None
        self._disconnect_callback: DisconnectCallback | None = None
        # None = nothing reported yet, True = connect reported, False =
        # disconnect reported. The disconnect callback fires only on a
        # transition into False, so failed reconnect attempts stay quiet.
        self._reported_connected: bool | None = None
        self._failures = 0
        self._last_failure_log = float("-inf")

    @property
    def connected(self) -> bool:
        with self._socket_lock:
            return self._socket is not None

    def set_line_callback(
        self,
        callback: LineCallback,
    ) -> None:
        self._line_callback = callback

    def set_connect_callback(
        self,
        callback: ConnectionCallback,
    ) -> None:
        self._connect_callback = callback

    def set_disconnect_callback(
        self,
        callback: DisconnectCallback,
    ) -> None:
        self._disconnect_callback = callback

    def start(self) -> None:
        if self._running:
            return

        self._running = True
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="mochad-client",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        self.disconnect()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def connect(self) -> None:
        sock = self._socket_factory(
            (self.host, self.port),
            self.connect_timeout,
        )
        sock.settimeout(self.read_timeout)
        self._configure_keepalive(sock)

        with self._socket_lock:
            if self._stop_event.is_set():
                sock.close()
                return

            self._socket = sock
            self.generation += 1
            self._awaiting_since = None

        self._reported_connected = True

        if self._connect_callback:
            try:
                self._connect_callback()
            except Exception:
                _LOG.exception("mochad connect callback failed")

    @staticmethod
    def _configure_keepalive(sock: socket.socket) -> None:
        """Ask the OS to probe an idle connection so a dead peer is noticed."""
        setsockopt = getattr(sock, "setsockopt", None)
        if setsockopt is None:
            return

        try:
            setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # Linux names the idle option TCP_KEEPIDLE; macOS uses TCP_KEEPALIVE.
            idle_option = getattr(
                socket,
                "TCP_KEEPIDLE",
                getattr(socket, "TCP_KEEPALIVE", None),
            )
            for option, value in (
                (idle_option, KEEPALIVE_IDLE_SECONDS),
                (getattr(socket, "TCP_KEEPINTVL", None), KEEPALIVE_INTERVAL_SECONDS),
                (getattr(socket, "TCP_KEEPCNT", None), KEEPALIVE_PROBES),
            ):
                if option is not None:
                    setsockopt(socket.IPPROTO_TCP, option, value)
        except OSError as exc:
            _LOG.debug("mochad TCP keepalive option not applied: %s", exc)

    def disconnect(self) -> None:
        with self._socket_lock:
            sock = self._socket
            self._socket = None

        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def send_line(
        self,
        line: str,
        *,
        expect_reply: bool = False,
        generation: int | None = None,
    ) -> None:
        line = line.rstrip("\r\n")

        # No caller passes attacker-controlled text through this today --
        # encode_rf_command() builds structured commands from an address and
        # a closed enum, and the diagnostic path uses hardcoded literals. But
        # this is the exact primitive the CGI x10.pl command-injection finding
        # exploited: an embedded newline smuggles a second mochad command
        # after the first. Reject it here so the guarantee holds regardless
        # of what future caller reaches this method, rather than depending on
        # every future caller remembering not to.
        if "\n" in line or "\r" in line:
            raise ValueError(
                f"mochad command line must not contain an embedded newline: {line!r}"
            )

        with self._socket_lock:
            sock = self._socket
            if generation is not None and generation != self.generation:
                raise ConnectionError("mochad connection changed")
            if expect_reply and self._awaiting_since is None:
                self._awaiting_since = time.monotonic()

        if sock is None:
            raise ConnectionError("mochad is not connected.")

        if self.debug_wire:
            _LOG.info("mochad tcp write line=%s", line)

        with self._send_lock:
            sock.sendall((line + "\n").encode("utf-8"))

    def request_status(self) -> None:
        self.send_line("st")

    def _run(self) -> None:
        while self._running and not self._stop_event.is_set():
            error: Exception | None = None

            try:
                self.connect()
                if self.connected:
                    self._read_loop()
            except Exception as exc:
                error = exc
            finally:
                self.disconnect()

            if self._stop_event.is_set():
                self._report_disconnect(error)
                break

            if self._reported_connected:
                # Only incoming data resets backoff. An immediate EOF is a failure.
                if error is not None:
                    _LOG.warning("mochad transport disconnected: %s", error)
            else:
                self._log_failure(error)
            self._report_disconnect(error)
            self._failures += 1

            if self._running:
                self._wait_before_reconnect(self._next_delay())

    def _report_disconnect(self, error: Exception | None) -> None:
        if self._reported_connected is False:
            return

        self._reported_connected = False

        if self._disconnect_callback:
            try:
                self._disconnect_callback(error)
            except Exception:
                _LOG.exception("mochad disconnect callback failed")

    def _log_failure(self, error: Exception | None) -> None:
        now = time.monotonic()
        if now - self._last_failure_log >= FAILURE_LOG_INTERVAL_SECONDS:
            self._last_failure_log = now
            _LOG.warning(
                "mochad connect failed attempts=%d error=%s",
                self._failures + 1,
                error,
            )
        else:
            _LOG.debug("mochad connect failed error=%s", error)

    def _next_delay(self) -> float:
        """Exponential backoff with jitter, between reconnect_delay and max."""
        raw = self.reconnect_delay * (2 ** min(self._failures - 1, 16))
        jittered = raw * random.uniform(0.75, 1.25)
        return max(self.reconnect_delay, min(self.max_reconnect_delay, jittered))

    def _wait_before_reconnect(self, delay: float) -> None:
        self._stop_event.wait(delay)

    def _read_loop(self) -> None:
        buffer = ""

        while self._running and not self._stop_event.is_set():
            with self._socket_lock:
                sock = self._socket

            if sock is None:
                return

            try:
                data = sock.recv(4096)
            except TimeoutError:
                with self._socket_lock:
                    awaiting = self._awaiting_since
                if (
                    self.idle_timeout
                    and awaiting is not None
                    and time.monotonic() - awaiting > self.idle_timeout
                ):
                    raise MochadIdleError(
                        f"no data from mochad for {self.idle_timeout:g} s"
                    ) from None
                continue

            if not data:
                return

            self._failures = 0
            with self._socket_lock:
                self._awaiting_since = None

            chunk = data.decode("utf-8", errors="replace")

            if self.debug_wire:
                _LOG.info(
                    "mochad tcp read bytes=%d data=%r",
                    len(data),
                    chunk,
                )

            buffer += chunk

            if "\n" not in buffer and len(buffer) > MAX_READ_BUFFER_CHARS:
                raise ConnectionError(
                    f"mochad sent {len(buffer)} chars without a newline; "
                    "resetting the connection"
                )

            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip("\r\n")

                if self.debug_wire:
                    _LOG.info(
                        "mochad tcp line line=%s",
                        line,
                    )

                if self._line_callback:
                    try:
                        self._line_callback(line)
                    except Exception:
                        _LOG.exception("mochad line callback failed")
