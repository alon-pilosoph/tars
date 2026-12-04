"""Stopping a network stream that another thread is reading, without closing it under that thread.

Closing a socket frees its file descriptor at once, and the next file opened takes the same number, the database
most often. A thread still reading the stream then reads that file, and TLS answers what it read with an alert
written back into it. So a stream another thread may be reading is only shut down: its reader wakes at once to an
ended stream, the descriptor stays its own, and the reader closes it as it leaves."""

from __future__ import annotations

import contextlib
import socket

DEPTH = 5  # how many wrappers deep (ours, then the SDK's) the response is looked for
NETWORK = "network_stream"  # where httpx's response (and httpx2's, the SDKs' fork) keeps its connection


def _network_of(response):
    extensions = getattr(response, "extensions", None)
    return extensions.get(NETWORK) if isinstance(extensions, dict) else None


def network_of(stream):
    """The connection under an HTTP response, an SDK stream (OpenAI's, Anthropic's) or one of ours wrapping it; None
    for anything else, such as a stream made up in a test. The SDKs use httpx or its fork httpx2, so it's found by
    what it has, not its class."""
    for _ in range(DEPTH):
        if stream is None:
            return None
        if (network := _network_of(stream)) is not None:
            return network
        try:
            response = getattr(stream, "response", None)
        except Exception:  # noqa: BLE001 - a stream that can't say has no response to find
            response = None
        if (network := _network_of(response)) is not None:
            return network
        stream = getattr(stream, "_stream", None)
    return None


def socket_of(stream) -> socket.socket | None:
    if (network := network_of(stream)) is None:
        return None
    try:
        sock = network.get_extra_info("socket")
    except Exception:  # noqa: BLE001 - a connection that can't say has no socket to reach
        return None
    return sock if isinstance(sock, socket.socket) else None


def hang_up(stream) -> None:
    """Stops `stream` from any thread. A network stream is shut down, never closed: whoever reads it closes it. One
    that isn't on the network (nothing to free under a reader) is closed."""
    if network_of(stream) is None:
        with contextlib.suppress(Exception):
            stream.close()
        return
    if (sock := socket_of(stream)) is not None:
        # The plain socket's shutdown: an SSL socket's own would also let go of its TLS state under the reader.
        with contextlib.suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
    # No socket to reach (a connection that isn't plain HTTP/1.1): nothing is freed either; the reader stops at
    # its next event, or at the client's timeout.
