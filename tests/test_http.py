"""The HTTP service (Problem Statement §5).

`GET /health` and `POST /decide`. The smoke test starts the real server on a
loopback port and drives the sample night through it over HTTP, so it covers
the startup and the availability of the endpoint in one run.
"""

from __future__ import annotations

import json
import pathlib
import socket
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

from nightwatch.server import create_server


def _free_port() -> int:
    """A port nothing is listening on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestHttpService(unittest.TestCase):
    """The service, over real HTTP."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.port = _free_port()
        cls.server = create_server("127.0.0.1", cls.port)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    # -- helpers ---------------------------------------------------------------

    def get(self, path: str) -> tuple[int, Any]:
        request = urllib.request.Request(self.base + path, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def post(self, path: str, payload: Any) -> tuple[int, Any]:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    # -- the tests -------------------------------------------------------------

    def test_health_answers_ok(self) -> None:
        """The grader waits up to 90 seconds for this before the first night."""
        status, body = self.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})

    def test_an_unknown_path_is_not_found(self) -> None:
        status, body = self.get("/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body, {"error": "NOT_FOUND"})

    def test_the_sample_night_replays_over_http(self) -> None:
        """The whole of Night 0, over HTTP, against the recorded answers."""
        with open("problem_set/Night_Watch_Night_0.json", encoding="utf-8") as handle:
            night = json.load(handle)

        for delivery in night["deliveries"]:
            status, body = self.post("/decide", delivery["event"])
            expected = delivery.get("body") or {}
            self.assertEqual(status, delivery.get("status", 200), delivery["event"]["type"])
            for field in ("decision", "reason_codes", "matched_rules", "actions"):
                self.assertEqual(body.get(field), expected.get(field), delivery["event"]["type"])
            if "balance_after" in expected:
                self.assertEqual(body.get("balance_after"), expected["balance_after"])
            for key, value in (expected.get("facts") or {}).items():
                self.assertEqual((body.get("facts") or {}).get(key), value, key)

    def test_a_malformed_body_is_rejected(self) -> None:
        request = urllib.request.Request(
            self.base + "/decide",
            data=b"not json",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                status, body = response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            status, body = error.code, json.loads(error.read().decode("utf-8"))
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "MALFORMED_JSON"})


class TestHttpsService(unittest.TestCase):
    """The service speaks HTTPS when it is given a certificate.

    The certificate is made with the `cryptography` package, which the
    service itself does not need: it is only used to try the TLS path out.
    """

    def setUp(self) -> None:
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("the 'cryptography' package is needed to make a certificate")

    def test_https_answers_the_health_check(self) -> None:
        import ssl
        import tempfile

        from nightwatch.server import create_server

        with tempfile.TemporaryDirectory() as folder:
            certificate = pathlib.Path(folder) / "cert.pem"
            exit_code = subprocess.call(
                [sys.executable, "tools/make_cert.py", str(certificate)]
            )
            self.assertEqual(exit_code, 0)

            port = _free_port()
            server = create_server("127.0.0.1", port, str(certificate), str(certificate))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                with urllib.request.urlopen(
                    f"https://127.0.0.1:{port}/health", context=context, timeout=5
                ) as response:
                    status = response.status
                    body = json.loads(response.read().decode("utf-8"))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
