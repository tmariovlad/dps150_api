"""A stand-in for an interlock receiver: records each report and answers with
the alarm the test sets (None, or a latched alarm)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeReceiver:
    path = "/interlock/report"

    def __init__(self):
        self.posts = []
        self.alarm = None
        self.raw = None        # bytes: answer this instead of {"ok": true, "alarm": ...}
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                receiver.posts.append((self.path, body))
                out = receiver.raw if receiver.raw is not None else \
                    json.dumps({"ok": True, "alarm": receiver.alarm}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}{self.path}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def bodies(self):
        return [b for path, b in self.posts if path == self.path]

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


def closed_port_url():
    """A local URL nobody listens on."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/interlock/report"


ALARM = {"zone": "z1", "name": "INA1", "value": 61.2, "limit": 60.0, "t": 1.0}
