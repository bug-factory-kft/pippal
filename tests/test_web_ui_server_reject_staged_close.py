"""A bridge rejection that leaves the body unread must still reach the client.

``http.client`` (and other clients) send the headers and the body in two
writes. On a loaded machine the client thread can be descheduled between
them: the server has then already rejected the request and closed. The late
body meets a closed socket, the Windows stack answers with a reset, and the
client loses the 400 it has not read yet (``ConnectionAbortedError``,
WinError 10053). That is what failed
``test_bridge_rejects_any_transfer_encoding_without_read_or_dispatch`` on the
loaded CI runner.

These tests make the gap explicit: the client sends the body only after the
server has answered and is discarding, or, if it does not discard, has closed.
So they reproduce it on every run instead of only under load. The server must
answer, never parse or dispatch the body, and stay bounded against a client
that keeps the connection open or keeps sending.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.client import HTTPConnection
from typing import Any

import pytest

from pippal.web_ui import server as server_mod
from tests.test_web_ui_server_bridge_drain import _wait_for_request
from tests.test_web_ui_server_bridge_drain import tracked_server as tracked_server

_BODY = json.dumps({"method": "mutate", "args": ["value"]}).encode()
_WATCHDOG_S = 30.0  # only ends a hung test, never decides a result


class _ObservedConnection:
    """The accepted socket; records what is read from it directly, which is
    what the discard loop does (request parsing goes through ``rfile``)."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self.discarding = threading.Event()
        self.discarded = 0

    def recv(self, size: int) -> bytes:
        self.discarding.set()
        data = self._sock.recv(size)
        self.discarded += len(data)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


@pytest.fixture
def observed(tracked_server, monkeypatch: pytest.MonkeyPatch):
    """``tracked_server`` plus the server side of its last connection."""
    _bridge, server, _port = tracked_server
    connections: list[_ObservedConnection] = []
    handler = server.RequestHandlerClass
    real_setup = handler.setup
    real_shutdown_request = server.shutdown_request

    def setup(self: Any) -> None:
        real_setup(self)
        self.connection = _ObservedConnection(self.connection)
        connections.append(self.connection)

    def shutdown_request(request: Any) -> None:
        real_shutdown_request(request)
        # Closed: whoever waits for the discard need not wait any longer.
        connections[-1].discarding.set()

    monkeypatch.setattr(handler, "setup", setup)
    monkeypatch.setattr(server, "shutdown_request", shutdown_request)
    return connections


def _wait_until_answered(connections: list[_ObservedConnection], client: socket.socket) -> None:
    """Return once the server sent its response and is discarding or closed."""
    client.recv(1, socket.MSG_PEEK)  # the response is here, and stays unread
    assert connections[-1].discarding.wait(_WATCHDOG_S), "neither discarding nor closed"


def _head(
    port: int, extra: list[str], content_length: str | None, path: str = "/bridge"
) -> bytes:
    lines = [
        f"POST {path} HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Content-Type: application/json",
    ]
    if content_length is not None:
        lines.append(f"Content-Length: {content_length}")
    lines.extend(extra)
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _recv_all(client: socket.socket) -> bytes:
    data = b""
    while True:
        chunk = client.recv(4096)
        if not chunk:
            return data
        data += chunk


_UNREAD_REJECTIONS = [
    pytest.param(["Transfer-Encoding: identity"], str(len(_BODY)), 400, id="te-identity"),
    pytest.param(["Transfer-Encoding: chunked"], str(len(_BODY)), 400, id="te-chunked"),
    pytest.param([f"Content-Length: {len(_BODY)}"], str(len(_BODY)), 400, id="duplicate-cl"),
    pytest.param([], "12abc", 400, id="non-digit-cl"),
    pytest.param([], "9" * 20, 413, id="huge-cl"),
]


@pytest.mark.parametrize("extra,content_length,expected", _UNREAD_REJECTIONS)
def test_unread_rejection_reaches_a_client_whose_body_arrives_late(
    tracked_server,
    observed: list[_ObservedConnection],
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
    content_length: str,
    expected: int,
) -> None:
    bridge, server, port = tracked_server
    # The time bound has its own test; here it must not race the client.
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_SECONDS", _WATCHDOG_S)
    client = socket.create_connection(("127.0.0.1", port), timeout=_WATCHDOG_S)
    try:
        client.sendall(_head(port, extra, content_length))
        _wait_until_answered(observed, client)
        client.sendall(_BODY)
        response = _recv_all(client)
    finally:
        client.close()

    _wait_for_request(server)
    assert response.startswith(f"HTTP/1.0 {expected} ".encode()), response[:80]
    assert b"Connection: close" in response
    # The body was never read through the request stream or dispatched.
    assert server.error_observations[-1] == (expected, 0, [])  # type: ignore[attr-defined]
    assert server.read_observations[-1] == (0, [])  # type: ignore[attr-defined]
    assert bridge.calls == []


def test_unread_rejection_discard_is_bounded_in_time(tracked_server) -> None:
    """A client that sends a rejected request and then holds the connection
    open does not hold the handler beyond the discard deadline."""
    bridge, server, port = tracked_server
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        started = time.monotonic()
        client.sendall(_head(port, ["Transfer-Encoding: chunked"], str(len(_BODY))))
        response = client.recv(4096)
        assert server.request_done.wait(  # type: ignore[attr-defined]
            server_mod._REJECT_DISCARD_SECONDS + 2.0
        ), "the handler did not finish while the client held the connection"
        elapsed = time.monotonic() - started
    finally:
        client.close()

    assert response.startswith(b"HTTP/1.0 400 ")
    assert elapsed < server_mod._REJECT_DISCARD_SECONDS + 2.0
    assert bridge.calls == []


def test_unread_rejection_discard_is_bounded_in_bytes(
    tracked_server,
    observed: list[_ObservedConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that keeps streaming after the rejection cannot make the
    handler discard more than the byte cap. The time bound is out of reach
    here, so only the byte cap can end the discard."""
    bridge, server, port = tracked_server
    # The shipped cap: room for a too-large body, but still a bound.
    assert (
        server_mod._MAX_BRIDGE_BODY_BYTES
        < server_mod._REJECT_DISCARD_MAX_BYTES
        <= 64 * 1024 * 1024
    )
    cap = 100_000  # not a multiple of the read size
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_MAX_BYTES", cap)
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_SECONDS", 10 * _WATCHDOG_S)
    client = socket.create_connection(("127.0.0.1", port), timeout=_WATCHDOG_S)
    stop = threading.Event()
    sent = 0

    def stream() -> None:
        nonlocal sent
        payload = b"x" * 16 * 1024
        try:
            while not stop.is_set():
                client.sendall(payload)
                sent += len(payload)
        except OSError:
            pass  # the server closed after the cap: expected

    sender = threading.Thread(target=stream, daemon=True)
    try:
        client.sendall(_head(port, ["Transfer-Encoding: chunked"], None))
        response = client.recv(4096)
        sender.start()
        finished = server.request_done.wait(_WATCHDOG_S)
    finally:
        stop.set()
        client.close()
        sender.join(_WATCHDOG_S)

    assert finished, f"the handler kept discarding ({sent} bytes sent)"
    assert observed[-1].discarded == cap
    assert response.startswith(b"HTTP/1.0 400 ")
    assert server.read_observations[-1] == (0, [])
    assert bridge.calls == []


def test_413_reaches_a_client_that_really_sends_the_large_body(
    tracked_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``http.client`` sends the whole body before it reads the response, so
    the server has to take it all (to nowhere) for the 413 to arrive."""
    bridge, server, port = tracked_server
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_SECONDS", _WATCHDOG_S)
    body = b"x" * (3 * server_mod._MAX_BRIDGE_BODY_BYTES)
    connection = HTTPConnection("127.0.0.1", port, timeout=_WATCHDOG_S)
    try:
        connection.request("POST", "/bridge", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
    finally:
        connection.close()

    _wait_for_request(server)
    assert response.status == 413
    assert server.error_observations[-1] == (413, 0, [])
    assert bridge.calls == []


def test_404_reaches_a_client_whose_body_arrives_late(
    tracked_server,
    observed: list[_ObservedConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same staged close on a POST to any other path."""
    bridge, server, port = tracked_server
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_SECONDS", _WATCHDOG_S)
    client = socket.create_connection(("127.0.0.1", port), timeout=_WATCHDOG_S)
    try:
        client.sendall(_head(port, [], str(len(_BODY)), path="/other"))
        _wait_until_answered(observed, client)
        client.sendall(_BODY)
        response = _recv_all(client)
    finally:
        client.close()

    _wait_for_request(server)
    assert response.startswith(b"HTTP/1.0 404 ")
    assert server.read_observations[-1] == (0, [])
    assert bridge.calls == []


def test_body_read_deadline_answer_reaches_a_client_that_is_late(
    tracked_server,
    observed: list[_ObservedConnection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid request whose body misses the read deadline gets its 400 even
    if the body arrives right after the server gave up on it."""
    bridge, server, port = tracked_server
    monkeypatch.setattr(server_mod, "_BRIDGE_BODY_READ_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(server_mod, "_REJECT_DISCARD_SECONDS", _WATCHDOG_S)
    client = socket.create_connection(("127.0.0.1", port), timeout=_WATCHDOG_S)
    try:
        client.sendall(_head(port, [], str(len(_BODY))))
        _wait_until_answered(observed, client)
        client.sendall(_BODY)
        response = _recv_all(client)
    finally:
        client.close()

    _wait_for_request(server)
    assert response.startswith(b"HTTP/1.0 400 ")
    assert bridge.calls == []
