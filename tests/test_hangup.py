"""Stopping a stream another thread is reading (hangup.py): it's shut down, never closed under its reader.

Closing it would free its file descriptor while the reader is still in it; the next file opened (the database, every
few seconds) takes the number, and the reader reads that file and writes its TLS alert into it. These run a real
stream from a server on this machine that stalls after its first chunk, as a provider does while it thinks."""

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import httpx2
import pytest
from openai import OpenAI

from voice_assistant import hangup, llm, usage
from voice_assistant.usage import Meter

CHUNK = {
    "id": "c",
    "object": "chat.completion.chunk",
    "created": 0,
    "model": "qwen",
    "choices": [{"index": 0, "delta": {"content": "It's "}, "finish_reason": None}],
}


@pytest.fixture
def stalling():
    """A server's address; it sends one chunk of a streamed reply, then nothing until the test is over."""
    over = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.do_POST()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"data: {json.dumps(CHUNK)}\n\n".encode())
            self.wfile.flush()
            over.wait(10)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    over.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def meter(log):
    made = Meter(log.store)
    usage.install(made)
    yield made
    usage.install(None)


@pytest.fixture
def closes(monkeypatch):
    """The threads each HTTP response was closed on."""
    found: list[str] = []
    for response in (httpx.Response, httpx2.Response):  # httpx2: the OpenAI and Anthropic SDKs' fork of httpx
        close = response.close

        def recorded(self, close=close):
            found.append(threading.current_thread().name)
            close(self)

        monkeypatch.setattr(response, "close", recorded)
    return found


def read_on_a_thread(stream) -> tuple[threading.Thread, threading.Event, list]:
    """Reads `stream` on a thread named "reader"; the event is set once it has its first piece."""
    first, ended = threading.Event(), []

    def read():
        try:
            for _ in stream:
                first.set()
        except Exception as e:  # noqa: BLE001 - what ended it is the test's to look at
            ended.append(e)
        else:
            ended.append(None)

    thread = threading.Thread(target=read, name="reader", daemon=True)
    thread.start()
    return thread, first, ended


def test_hanging_up_leaves_the_socket_open_for_its_reader_to_close(stalling):
    with httpx.Client() as client, client.stream("GET", stalling) as response:
        sock = hangup.socket_of(response)
        assert sock is not None
        hangup.hang_up(response)
        assert sock.fileno() != -1  # still its own: nothing else can be given its number
        started = time.monotonic()
        with contextlib.suppress(httpx.HTTPError):  # an end, or an error: either way, at once
            for _ in response.iter_raw():
                pass
        assert time.monotonic() - started < 2  # it ends at once, though the server would send nothing for 10 s


def test_a_reader_mid_read_wakes_at_once_and_is_the_one_to_close(stalling, closes):
    with httpx.Client() as client, client.stream("GET", stalling) as response:
        reader, first, ended = read_on_a_thread(response.iter_raw())
        assert first.wait(5)
        hangup.hang_up(response)
        reader.join(2)
        assert not reader.is_alive() and ended
        assert closes[:1] == ["reader"]  # its reader closed it; hanging up didn't


def test_a_draft_interrupted_from_another_thread_is_closed_and_counted_by_its_reader(stalling, closes, meter):
    """The cancelled draft: Cerebras' stream, being read on the draft's thread, closed by the listener's."""
    client = OpenAI(api_key="x", base_url=f"{stalling}/v1", max_retries=0)
    stream = client.chat.completions.create(model="qwen", messages=[{"role": "user", "content": "hi"}], stream=True)
    counted = usage.CountedChat(stream, "Cerebras", "qwen", {"messages": "m" * 40})
    reader, first, ended = read_on_a_thread(counted)
    assert first.wait(5)
    counted.close()  # the interrupt: from this thread, while the reader waits on the network
    reader.join(2)
    assert not reader.is_alive() and ended
    assert closes and set(closes) == {"reader"}  # never closed under the reader
    meter.flush()
    [row] = meter.store.rows("SELECT * FROM usage")
    assert (row["service"], row["reported"]) == ("Cerebras", 0)  # counted once, by the reader, as it left
    client.close()


def test_a_stream_off_the_network_is_simply_closed():
    class Made:
        closed = False

        def close(self):
            self.closed = True

    made = Made()
    hangup.hang_up(made)
    assert made.closed


def test_stopping_a_reply_on_an_sdks_own_stream_hangs_up_on_it(stalling, closes):
    """Claude's stream isn't wrapped by usage.py: llm._stop hangs up on it, and its reader closes it."""
    with httpx.Client() as client, client.stream("GET", stalling) as response:
        reader, first, _ = read_on_a_thread(response.iter_raw())
        assert first.wait(5)
        writing = llm._Writing()
        writing.stream = response
        llm._stop(writing, "interrupted")
        reader.join(2)
        assert not reader.is_alive() and writing.stopped == "interrupted"
        assert closes[:1] == ["reader"]
