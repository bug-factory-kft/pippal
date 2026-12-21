from __future__ import annotations

import socket

from pippal.web_ui.server import _Handler, _WebUiServer


def test_page_load_burst_is_queued_while_the_accept_loop_is_busy() -> None:
    """No accept loop runs here: every connection has to fit the backlog."""
    server = _WebUiServer(("127.0.0.1", 0), _Handler)
    clients: list[socket.socket] = []
    try:
        for _ in range(32):
            clients.append(socket.create_connection(server.server_address, timeout=5))
    finally:
        for client in clients:
            client.close()
        server.server_close()

    assert len(clients) == 32
