"""The fixer's only way out (src/voice_assistant/fixer.py): an HTTPS proxy that opens tunnels to ALLOWED_HOSTS on
port 443 and nothing else. The fixer's container sits on an internal Docker network with no route out; this one is
on that network and the default one. What goes through the tunnel stays encrypted end to end: it only sees the host.
"""

import os
import select
import socket
import socketserver

ALLOWED = {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "api.anthropic.com").split(",") if h.strip()}
PORT = int(os.environ.get("PORT", "3128"))
IDLE_S = 600


class Tunnel(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline(4096).decode("latin-1").split()
        while self.rfile.readline(8192) not in (b"\r\n", b"\n", b""):  # the headers, unread
            pass
        if len(line) < 2 or line[0].upper() != "CONNECT":
            self.wfile.write(b"HTTP/1.1 405 Only CONNECT\r\n\r\n")
            return
        host, _, port = line[1].rpartition(":")
        if host.lower() not in ALLOWED or port != "443":
            print(f"refused {line[1]}", flush=True)
            self.wfile.write(b"HTTP/1.1 403 Not allowed\r\n\r\n")
            return
        try:
            upstream = socket.create_connection((host, 443), timeout=30)
        except OSError:
            self.wfile.write(b"HTTP/1.1 502 Unreachable\r\n\r\n")
            return
        self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        self.wfile.flush()
        ends = [self.connection, upstream]
        try:
            while True:
                ready, _, _ = select.select(ends, [], [], IDLE_S)
                if not ready:
                    return
                for end in ready:
                    data = end.recv(65536)
                    if not data:
                        return
                    (upstream if end is self.connection else self.connection).sendall(data)
        finally:
            upstream.close()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    print(f"letting through {', '.join(sorted(ALLOWED))} on {PORT}", flush=True)
    Server(("0.0.0.0", PORT), Tunnel).serve_forever()  # nosec B104 - its own container, on the fixer's network
