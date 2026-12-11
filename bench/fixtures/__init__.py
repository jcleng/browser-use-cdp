"""Deterministic fixture pages for the browser-use-cdp benchmark.

The pages are served from an in-process HTTP server bound to 127.0.0.1, so a run
never touches the public internet and answers are reproducible.

Two host spellings are served, both on the same listener: 127.0.0.1 and
localhost. They resolve to the same loopback socket but are *different origins*
for the browser, which is what gives the benchmark a real cross-origin iframe
without needing a second machine.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

FIXTURES = Path(__file__).resolve().parent

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".txt": "text/plain; charset=utf-8"}

# A small file the upload tests attach. It lives next to the fixtures so the
# path is stable and absolute by the time the benchmark sends it to Chrome.
UPLOAD_FILE = FIXTURES / "upload.txt"


class _FixtureHandler(BaseHTTPRequestHandler):
    server_version = "cdp-bench-fixture/1.0"

    def log_message(self, fmt, *args):  # noqa: D401 - stdlib signature
        pass

    def do_GET(self):  # noqa: N802 - stdlib signature
        path = urlsplit(self.path).path
        if path == "/health":
            self._send(200, "text/plain; charset=utf-8", b"ok")
            return
        name = path.strip("/") or "static.html"
        target = (FIXTURES / name).resolve()
        if target.parent != FIXTURES or not target.is_file():
            self._send(404, "text/plain; charset=utf-8", b"fixture not found")
            return
        body = target.read_bytes()
        content_type = CONTENT_TYPES.get(target.suffix, "application/octet-stream")
        # frames.html embeds an absolute URL for the cross-origin child; the
        # placeholder is filled in at request time so the port is dynamic.
        if target.name == "frames.html":
            cross = self.server.cross_origin_base  # type: ignore[attr-defined]
            body = body.replace(b"{CROSS_ORIGIN_BASE}", cross.encode("utf-8"))
        self._send(200, content_type, body)

    def _send(self, status: int, content_type: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class FixtureServer:
    """A threaded fixture server with two origins on one loopback port."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self._server = ThreadingHTTPServer((host, port), _FixtureHandler)
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None
        self.port = self._server.server_address[1]
        # Served verbatim to the browser: 127.0.0.1 and localhost are the same
        # socket but different origins, so the iframe is genuinely cross-origin.
        self.origin = f"http://127.0.0.1:{self.port}"
        self.cross_origin = f"http://localhost:{self.port}"
        self._server.cross_origin_base = self.cross_origin  # type: ignore[attr-defined]

    @property
    def page(self) -> str:
        return f"{self.origin}/static.html"

    @property
    def dyn_page(self) -> str:
        return f"{self.origin}/dyn.html"

    @property
    def frames_page(self) -> str:
        return f"{self.origin}/frames.html"

    def start(self) -> "FixtureServer":
        self._thread = threading.Thread(target=self._server.serve_forever, name="cdp-bench-fixture")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
