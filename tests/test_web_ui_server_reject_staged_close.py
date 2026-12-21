"""A bridge rejection that leaves the body unread must still reach the client.

``http.client`` (and other clients) send the headers and the body in two
writes. On a loaded machine the client thread can be descheduled between
them: the server has then already rejected the request and closed. The late
body meets a closed socket, the Windows stack answers with a reset, and the
client loses the 400 it has not read yet (``ConnectionAbortedError``,
WinError 10053). That is what failed
``test_bridge_rejects_any_transfer_encoding_without_read_or_dispatch`` on the
loaded CI runner.

These tests make the gap explicit (a fixed pause between the two writes), so
they reproduce it on every run instead of only under load. The server must
answer, never parse or dispatch the body, and stay bounded against a client
that keeps the connection open.
"""

from __future__ import annotations

import json
import socket
import time

import pytest

from pippal.web_ui import server as server_mod
from tests.test_web_ui_server_bridge_drain import _wait_for_request
from tests.test_web_ui_server_bridge_drain import tracked_server as tracked_server

_BODY = json.dumps({"method": "mutate", "args": ["value"]}).encode()
_CLIENT_GAP_S = 0.2


def _head(port: int, extra: list[str], content_length: str | None) -> bytes:
    lines = [
        "POST /bridge HTTP/1.1",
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
    extra: list[str],
    content_length: str,
    expected: int,
) -> None:
    bridge, server, port = tracked_server
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        client.sendall(_head(port, extra, content_length))
        time.sleep(_CLIENT_GAP_S)  # the client is descheduled between the writes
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


def test_unread_rejection_discard_is_bounded_in_bytes(tracked_server) -> None:
    """A client that keeps streaming after the rejection cannot make the
    handler discard more than the byte cap."""
    bridge, server, port = tracked_server
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    sent = 0
    try:
        client.sendall(_head(port, ["Transfer-Encoding: chunked"], None))
        response = client.recv(4096)
        payload = b"x" * 16 * 1024
        deadline = time.monotonic() + server_mod._REJECT_DISCARD_SECONDS + 2.0
        try:
            while time.monotonic() < deadline and not server.request_done.is_set():  # type: ignore[attr-defined]
                client.sendall(payload)
                sent += len(payload)
        except OSError:
            pass  # the server closed after the cap: expected
        assert server.request_done.wait(2.0), "the handler kept discarding"  # type: ignore[attr-defined]
    finally:
        client.close()

    assert response.startswith(b"HTTP/1.0 400 ")
    assert server.read_observations[-1] == (0, [])  # type: ignore[attr-defined]
    assert bridge.calls == []
