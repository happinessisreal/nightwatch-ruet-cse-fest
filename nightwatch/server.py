"""The HTTP service: GET /health and POST /decide.

Standard library only - `http.server` with a threading server, because the
grader runs several nights at once and bursts of up to about 30 requests
(Problem Statement §12).

The service is deliberately small and stateless across requests: all the state
lives in the engine, keyed by session_id.

The grader calls a public HTTPS base URL. TLS is done in two ways, both
standard library only:

* Behind a TLS-terminating proxy (the usual way to deploy): run this service
  on plain HTTP behind Caddy, nginx, Cloudflare Tunnel or a platform router.
* Directly: set `NIGHTWATCH_TLS_CERT` and `NIGHTWATCH_TLS_KEY` to a
  certificate and its key, and the server speaks HTTPS itself.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .engine import NightWatchEngine

#: The engine is shared by every request thread; it has its own lock.
ENGINE = NightWatchEngine()

#: A body larger than this is refused rather than buffered.
MAX_BODY_BYTES = 4 * 1024 * 1024


class NightWatchHandler(BaseHTTPRequestHandler):
    """Handles the two endpoints the grader calls."""

    protocol_version = "HTTP/1.1"
    server_version = "NightWatch/1.0"
    #: Close idle HTTP/1.1 keep-alive connections so worker threads don't leak.
    timeout = 15.0

    # -- routing ---------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if self._path() == "/health":
            self._send_json(200, {"status": "ok"})
            return
        self._send_json(404, {"error": "NOT_FOUND"})

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if self._path() != "/decide":
            self._send_json(404, {"error": "NOT_FOUND"})
            return

        body = self._read_body()
        if body is None:
            self._send_json(400, {"error": "MALFORMED_JSON"})
            return

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "MALFORMED_JSON"})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"error": "MALFORMED_JSON"})
            return

        try:
            status, response = ENGINE.handle(payload)
        except Exception as exc:
            sys.stderr.write(f"Night Watch unhandled error on /decide: {exc!r}\n")
            sys.stderr.flush()
            self._send_json(500, {"error": "INTERNAL_ERROR"})
            return
        self._send_json(status, response)

    # -- helpers ---------------------------------------------------------------

    def _path(self) -> str:
        path = self.path.split("?", 1)[0]
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        return path or "/"

    def _read_body(self) -> bytes | None:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            return self._read_chunked_body()

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            return None
        if length < 0 or length > MAX_BODY_BYTES:
            return None
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _read_chunked_body(self) -> bytes | None:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                return None
            size_part = line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_part, 16)
            except ValueError:
                return None
            if chunk_size < 0:
                return None
            if chunk_size == 0:
                # Consume trailing headers up to the empty line.
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                return b"".join(chunks)
            total += chunk_size
            if total > MAX_BODY_BYTES:
                return None
            data = self.rfile.read(chunk_size)
            if len(data) != chunk_size:
                return None
            chunks.append(data)
            # Consume trailing CRLF after chunk payload.
            crlf = self.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                return None

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt: str, *args: Any) -> None:
        """Quiet by default; set NIGHTWATCH_LOG=1 to see the traffic."""
        if os.environ.get("NIGHTWATCH_LOG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def create_server(
    host: str = "0.0.0.0",
    port: int = 8080,
    cert_file: str | None = None,
    key_file: str | None = None,
) -> ThreadingHTTPServer:
    """Build the HTTP server. Bind it before use.

    With a certificate and a key the server speaks HTTPS itself; without them
    it speaks plain HTTP, which is what a TLS-terminating proxy in front of
    it expects.
    """
    server = ThreadingHTTPServer((host, port), NightWatchHandler)
    server.daemon_threads = True
    if cert_file and key_file:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert_file, keyfile=key_file)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def _load_local_dotenv() -> None:
    """Load key=value pairs from a local .env file if present (never overrides env)."""
    env_path = os.path.join(os.getcwd(), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


def main() -> int:
    _load_local_dotenv()
    host = os.environ.get("NIGHTWATCH_HOST", "0.0.0.0")
    port = int(
        os.environ.get("NIGHTWATCH_PORT")
        or os.environ.get("PORT")
        or os.environ.get("WEBSITES_PORT")
        or "8080"
    )
    cert_file = os.environ.get("NIGHTWATCH_TLS_CERT") or None
    key_file = os.environ.get("NIGHTWATCH_TLS_KEY") or None

    if bool(cert_file) != bool(key_file):
        sys.stderr.write(
            "NIGHTWATCH_TLS_CERT and NIGHTWATCH_TLS_KEY must be set together\n"
        )
        return 2

    server = create_server(host, port, cert_file, key_file)
    scheme = "https" if cert_file else "http"
    sys.stderr.write(f"Night Watch listening on {scheme}://{host}:{port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
