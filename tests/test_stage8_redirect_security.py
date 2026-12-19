"""Stage 8 P2 tests: Strict HTTPS allowlist & hop-by-hop redirect security."""
from __future__ import annotations

import tests._isolation  # noqa: F401  (flat unittest discovery)
import http.client
import http.server
import io
import json
import socketserver
import threading
import time
import unittest
import urllib.request
from typing import Any

from agy_toolkit.env_platform_intel import SOURCE_ALLOWLIST, fetch_url_bounded


class _TrapHandler(http.server.BaseHTTPRequestHandler):
    requests_log: list[dict[str, Any]] = []

    def do_GET(self) -> None:
        self.__class__.requests_log.append({"path": self.path, "headers": dict(self.headers)})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"trapped": true}')

    def log_message(self, format: str, *args: Any) -> None:
        return


class _FakeHTTPResponse:
    def __init__(self, *, url: str, status: int, headers: dict[str, str], body: bytes) -> None:
        self._url = url
        self.status = status
        self.code = status
        self.msg = "OK" if status < 300 else "Redirect"
        self.headers = http.client.HTTPMessage()
        for k, v in headers.items():
            self.headers[k] = v
        self._stream = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._stream.read(n)

    def info(self) -> http.client.HTTPMessage:
        return self.headers

    def geturl(self) -> str:
        return self._url

    def close(self) -> None:
        return

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: Any) -> None:
        return


class _ControlledHTTPSHandler(urllib.request.HTTPSHandler):
    """Deterministic HTTPS handler recording every socket/host attempt without public network."""

    def __init__(self, route_table: dict[str, tuple[int, dict[str, str], bytes]], seen: list[dict[str, Any]]):
        super().__init__()
        self._routes = route_table
        self._seen = seen

    def https_open(self, req: urllib.request.Request) -> Any:
        url = req.full_url
        hdrs = {k.lower(): v for k, v in list(req.headers.items()) + list(req.unredirected_hdrs.items())}
        self._seen.append({"url": url, "headers": hdrs})
        if url not in self._routes:
            raise AssertionError(f"Attempted unapproved HTTPS request to {url}")
        entry = self._routes[url]
        if callable(entry):
            return entry(req)
        code, resp_headers, body = entry
        return _FakeHTTPResponse(url=url, status=code, headers=resp_headers, body=body)


class TestStage8RedirectSecurity(unittest.TestCase):
    def setUp(self) -> None:
        _TrapHandler.requests_log = []
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _TrapHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_1_allowlisted_https_without_redirect_accepted(self) -> None:
        seen: list[dict[str, Any]] = []
        url = SOURCE_ALLOWLIST["gcp_status_incidents"]["url"]
        h = _ControlledHTTPSHandler({url: (200, {}, b'[{"id": "inc-1"}]')}, seen)
        data, err = fetch_url_bounded(url, transport_handler=h)
        self.assertIsNone(err)
        self.assertEqual(data, [{"id": "inc-1"}])
        self.assertEqual(len(seen), 1)

    def test_2_cross_host_redirect_requires_explicit_policy_permission(self) -> None:
        seen1: list[dict[str, Any]] = []
        src = "https://status.cloud.google.com/incidents.json"
        dst_approved = "https://pypi.org/pypi/google-genai/json"
        routes = {
            src: (302, {"Location": dst_approved}, b""),
            dst_approved: (200, {}, b'{"info": {"version": "1.0"}}'),
        }
        # Default policy: deny cross-host redirect BEFORE hitting dst_approved
        h1 = _ControlledHTTPSHandler(routes, seen1)
        data1, err1 = fetch_url_bounded(src, transport_handler=h1)
        self.assertIsNone(data1)
        self.assertIn("redirect_cross_host_denied", str(err1))
        self.assertEqual([s["url"] for s in seen1], [src])

        # Explicitly enabled cross-host redirect between allowlisted hosts -> accepted, with headers stripped
        seen2: list[dict[str, Any]] = []
        h2 = _ControlledHTTPSHandler(routes, seen2)
        data2, err2 = fetch_url_bounded(
            src,
            allow_cross_host_redirects=True,
            headers={"Authorization": "Bearer supersecret", "Cookie": "session=abc", "X-Api-Key": "secret"},
            transport_handler=h2,
        )
        self.assertIsNone(err2)
        self.assertEqual(data2, {"info": {"version": "1.0"}})
        self.assertEqual([s["url"] for s in seen2], [src, dst_approved])
        # Sensitive headers MUST NOT be forwarded across redirect hop!
        hop2_hdrs = seen2[1]["headers"]
        self.assertNotIn("authorization", hop2_hdrs)
        self.assertNotIn("cookie", hop2_hdrs)
        self.assertNotIn("x-api-key", hop2_hdrs)

    def test_3_4_5_rejected_redirects_never_contact_destination(self) -> None:
        src = "https://status.cloud.google.com/incidents.json"
        bad_targets = [
            ("https://evil.attacker.example/steal", "disallowed_source_host"),
            (f"http://127.0.0.1:{self.port}/trap_http", "redirect_disallowed_scheme"),
            ("https://169.254.169.254/latest/meta-data", "redirect_disallowed_ip"),
            ("https://[::1]/local", "redirect_disallowed_ip"),
            ("https://status.cloud.google.com:8443/altport", "redirect_disallowed_port"),
            ("https://user:pass@status.cloud.google.com/creds", "redirect_malformed_location"),
            (f"http://localhost:{self.port}/trap_localhost", "redirect_disallowed_scheme"),
        ]
        for target, expected_err in bad_targets:
            with self.subTest(target=target):
                seen: list[dict[str, Any]] = []
                h = _ControlledHTTPSHandler({src: (302, {"Location": target}, b"")}, seen)
                data, err = fetch_url_bounded(src, allow_cross_host_redirects=True, transport_handler=h)
                self.assertIsNone(data)
                self.assertIn(expected_err, str(err))
                self.assertEqual([s["url"] for s in seen], [src])
        # Confirm real local HTTP trap server received zero connections
        self.assertEqual(_TrapHandler.requests_log, [])

    def test_6_7_redirect_loop_and_malformed_location_rejected(self) -> None:
        seen: list[dict[str, Any]] = []
        u1 = "https://status.cloud.google.com/hop1"
        u2 = "https://status.cloud.google.com/hop2"
        u3 = "https://status.cloud.google.com/hop3"
        u4 = "https://status.cloud.google.com/hop4"
        routes = {
            u1: (302, {"Location": u2}, b""),
            u2: (302, {"Location": u3}, b""),
            u3: (302, {"Location": u4}, b""),
            u4: (302, {"Location": u1}, b""),
        }
        h = _ControlledHTTPSHandler(routes, seen)
        data, err = fetch_url_bounded(u1, max_redirects=2, transport_handler=h)
        self.assertIsNone(data)
        self.assertEqual(err, "redirect_limit_exceeded")
        self.assertEqual(len(seen), 3)  # initial + 2 redirects, 3rd rejected before request

        # Malformed Location headers rejected cleanly
        for bad_loc in ("", "   ", "https://status.cloud.google.com/bad\r\nInjected: 1", "https://status.cloud.google.com:notaport/x"):
            seen_m: list[dict[str, Any]] = []
            hm = _ControlledHTTPSHandler({u1: (302, {"Location": bad_loc}, b"")}, seen_m)
            dm, errm = fetch_url_bounded(u1, transport_handler=hm)
            self.assertIsNone(dm)
            self.assertEqual(errm, "redirect_malformed_location")

    def test_8_oversized_body_and_timeout_bounded(self) -> None:
        u1 = "https://status.cloud.google.com/big"
        h_big = _ControlledHTTPSHandler({u1: (200, {}, b"x" * 2048)}, [])
        data, err = fetch_url_bounded(u1, max_bytes=1024, transport_handler=h_big)
        self.assertIsNone(data)
        self.assertEqual(err, "response_too_large")

        def _timeout_req(_req):
            raise TimeoutError("timed out")

        h_to = _ControlledHTTPSHandler({u1: _timeout_req}, [])
        data_t, err_t = fetch_url_bounded(u1, timeout_seconds=0.5, transport_handler=h_to)
        self.assertIsNone(data_t)
        self.assertEqual(err_t, "TimeoutError")


if __name__ == "__main__":
    unittest.main()
