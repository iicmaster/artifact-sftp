#!/usr/bin/env python3
"""Offline tests for the remote read-only MCP server.

Storage is a throwaway local HTTP server speaking just enough S3, sign-in keys are
generated here, and no real artifact, key, or Cloudflare endpoint is involved.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from artifact_sftp_mcp import remote  # noqa: E402

TEAM = "example-team.cloudflareaccess.com"
AUD = "a" * 64
HOST = "artifacts-mcp.example.com"
BASE = "https://artifacts.example.com"
THAI = "รายงานความคืบหน้า"
PAGE = (
    "<!doctype html><html><head><title>Status</title><style>p{color:red}</style></head><body>"
    f"<h1>{THAI}</h1><script>secretScript()</script><table><tr><td>A</td><td>B &amp; C</td></tr></table>"
    "<pre>line 1\n  line 2</pre></body></html>"
)
OBJECTS = {
    "proj/private/status/index.html": (PAGE, "2026-12-23T01:00:00.000Z"),
    "proj/private/status/status--1--20261201T000000Z.html": ("old", "2026-12-01T00:00:00.000Z"),
    "proj/public/news/index.html": ("<p>news</p>", "2026-12-24T01:00:00.000Z"),
    "claude/private/older/index.html": ("<p>older</p>", "2026-11-01T00:00:00.000Z"),
    "_history/proj/private/status.bundle": ("bundle", "2026-12-23T01:00:00.000Z"),
    "backups/db.sql": ("unrelated", "2026-12-23T01:00:00.000Z"),
}


class FakeS3(BaseHTTPRequestHandler):
    page_size = 1000
    failing = False
    requests: list[tuple[str, str]] = []

    def log_message(self, *args: object) -> None:
        pass

    def _answer(self, status: int, body: bytes = b"") -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        key = unquote(url.path).removeprefix("/bucket").lstrip("/")
        self.requests.append(("GET", key))
        if self.failing:
            return self._answer(403, b"<Error>AccessDenied</Error>")
        if key:
            found = OBJECTS.get(key)
            return self._answer(200, found[0].encode()) if found else self._answer(404)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
        keys = sorted(name for name in OBJECTS if name.startswith(prefix))
        body = ""
        if delimiter:
            groups = sorted({prefix + name[len(prefix):].split(delimiter)[0] + delimiter for name in keys})
            body = "".join(f"<CommonPrefixes><Prefix>{escape(g)}</Prefix></CommonPrefixes>" for g in groups)
        else:
            start = int(query.get("continuation-token", 0))
            for name in keys[start:start + self.page_size]:
                content, modified = OBJECTS[name]
                body += (
                    f"<Contents><Key>{escape(name)}</Key><LastModified>{modified}</LastModified>"
                    f"<Size>{len(content.encode())}</Size></Contents>"
                )
            if start + self.page_size < len(keys):
                body += (
                    "<IsTruncated>true</IsTruncated>"
                    f"<NextContinuationToken>{start + self.page_size}</NextContinuationToken>"
                )
        ns = "http://s3.amazonaws.com/doc/2006-03-01/"
        self._answer(200, f'<ListBucketResult xmlns="{ns}">{body}</ListBucketResult>'.encode())


@contextlib.contextmanager
def fake_s3():
    FakeS3.requests, FakeS3.page_size, FakeS3.failing = [], 1000, False
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield remote.R2Reader(
            {
                "S3_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                "S3_BUCKET": "bucket",
                "S3_ACCESS_KEY_ID": "TEST-ACCESS-KEY-ID-EXAMPLE",
                "S3_SECRET_ACCESS_KEY": "example",  # pragma: allowlist secret
            }
        )
    finally:
        server.shutdown()
        server.server_close()


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        reader = self.enterContext(fake_s3())
        self.artifacts = remote.RemoteArtifacts(reader, BASE)

    def test_list_is_newest_first_and_hides_everything_but_current_pages(self) -> None:
        result = self.artifacts.list_artifacts().output.result
        self.assertEqual([item["slug"] for item in result["artifacts"]], ["news", "status", "older"])
        self.assertEqual(result["artifacts"][1]["url"], f"{BASE}/proj/private/status/")
        self.assertTrue(result["listing_complete"])
        self.assertNotIn("_history", json.dumps(result))
        self.assertNotIn("backups", json.dumps(result))

    def test_list_filters_and_limits(self) -> None:
        result = self.artifacts.list_artifacts("proj", "private").output.result
        self.assertEqual([item["slug"] for item in result["artifacts"]], ["status"])
        result = self.artifacts.list_artifacts(limit=1).output.result
        self.assertEqual((len(result["artifacts"]), result["total"], result["truncated"]), (1, 3, True))

    def test_list_follows_pages_and_reports_a_capped_listing(self) -> None:
        FakeS3.page_size = 1
        result = self.artifacts.list_artifacts("proj", "private").output.result
        self.assertEqual((result["total"], result["listing_complete"]), (1, True))

    def test_one_list_call_never_exceeds_its_storage_budget(self) -> None:
        FakeS3.page_size = 1
        self.artifacts.list_artifacts()
        full = len(FakeS3.requests)
        for budget in range(1, full + 1):
            FakeS3.requests.clear()
            with unittest.mock.patch.object(remote, "MAX_LIST_PAGES", budget):
                result = self.artifacts.list_artifacts().output.result
            self.assertEqual(len(FakeS3.requests), budget)
            self.assertEqual(result["listing_complete"], budget == full)

    def test_keys_outside_the_requested_prefix_are_ignored(self) -> None:
        stray = remote.StoredObject("other/private/leak/index.html", 1, "2026-12-24T00:00:00.000Z")
        with unittest.mock.patch.object(
            self.artifacts._reader, "list", return_value=remote.Listing([stray], [], True, 1)
        ):
            self.assertEqual(self.artifacts.list_artifacts("proj", "private").output.result["artifacts"], [])

    def test_only_a_few_calls_hold_pages_in_memory_at_once(self) -> None:
        lock, state = threading.Lock(), {"now": 0, "peak": 0}

        def slow_read(key: str) -> bytes:
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return b"<p>x</p>"

        with unittest.mock.patch.object(self.artifacts._reader, "read", slow_read):
            threads = [
                threading.Thread(target=self.artifacts.read_artifact, args=("proj/private/status",))
                for _ in range(3 * remote.MAX_CONCURRENT_CALLS)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(state, {"now": 0, "peak": remote.MAX_CONCURRENT_CALLS})

    def test_read_returns_text_without_markup_or_scripts(self) -> None:
        result = self.artifacts.read_artifact(f"{BASE}/proj/private/status/").output.result
        self.assertIn(THAI, result["content"])
        self.assertIn("| A | B & C", result["content"])
        self.assertIn("line 1\n", result["content"])
        self.assertNotIn("secretScript", result["content"])
        self.assertNotIn("color:red", result["content"])
        self.assertTrue(result["content_is_untrusted"])

    def test_read_html_returns_the_exact_source(self) -> None:
        result = self.artifacts.read_artifact("proj/private/status/index.html", "html").output.result
        self.assertEqual(result["content"], PAGE)

    def test_chunks_never_split_a_thai_character(self) -> None:
        for size in (4, 5, 7):
            cursor, chunks = 0, []
            while cursor is not None:
                result = self.artifacts.read_artifact("proj/private/status", "html", size, cursor).output.result
                chunks.append(result["content"])
                cursor = result["next_cursor"]
            self.assertEqual("".join(chunks), PAGE)

    def test_cursor_past_the_end_stops(self) -> None:
        result = self.artifacts.read_artifact("proj/private/status", cursor=10**6).output.result
        self.assertEqual((result["content"], result["next_cursor"]), ("", None))

    def test_references_outside_current_pages_never_reach_storage(self) -> None:
        for reference in (
            "", "/", "proj/private", "_history/proj/private/status.bundle", "_history/private/status",
            "backups/db.sql", "proj/private/../../backups/db.sql", "proj/private/%2e%2e", "proj/secret/status",
            "proj/private/status/status--1--20261201T000000Z.html", "https://evil.example/proj/private/status/",
            "http://artifacts.example.com/proj/private/status/", "https://artifacts.example.com@evil.example/a/private/b",
            "file:///etc/passwd", "https://[bad/proj/private/status",
        ):
            with self.subTest(reference=reference):
                response = self.artifacts.read_artifact(reference)
                self.assertEqual(response.output.error.code, "invalid_reference")
        self.assertEqual(FakeS3.requests, [])

    def test_bad_arguments_are_refused(self) -> None:
        read, listing = self.artifacts.read_artifact, self.artifacts.list_artifacts
        ref = "proj/private/status"
        for response, code in (
            (read(ref, "pdf"), "invalid_format"),
            (read(ref, max_bytes=3), "invalid_max_bytes"),
            (read(ref, max_bytes=10**9), "invalid_max_bytes"),
            (read(ref, cursor=-1), "invalid_cursor"),
            (listing("_history"), "invalid_namespace"),
            (listing(visibility="secret"), "invalid_visibility"),
            (listing(limit=0), "invalid_limit"),
        ):
            self.assertEqual(response.output.error.code, code)

    def test_missing_and_failing_storage_are_told_apart(self) -> None:
        self.assertEqual(
            self.artifacts.read_artifact("proj/private/nope").output.error.code, "artifact_not_found"
        )
        FakeS3.failing = True
        for response in (self.artifacts.read_artifact("proj/private/status"), self.artifacts.list_artifacts()):
            self.assertEqual(response.output.error.code, "storage_unavailable")
            self.assertNotIn("AccessDenied", response.output.model_dump_json())

    def test_unreachable_storage_is_an_error_not_an_exit(self) -> None:
        reader = remote.R2Reader(
            {"S3_ENDPOINT": "http://127.0.0.1:9", "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "k",
             "S3_SECRET_ACCESS_KEY": "example"}  # pragma: allowlist secret
        )
        with contextlib.redirect_stderr(io.StringIO()):
            response = remote.RemoteArtifacts(reader, BASE).list_artifacts()
        self.assertEqual(response.output.error.code, "storage_unavailable")


class ConfigTests(unittest.TestCase):
    ENV = {
        "S3_ENDPOINT": "https://account.r2.cloudflarestorage.com",
        "S3_BUCKET": "bucket",
        "S3_ACCESS_KEY_ID": "key-id",
        "S3_SECRET_ACCESS_KEY": "do-not-print",  # pragma: allowlist secret
        "PUBLIC_BASE_URL": BASE,
        "ARTIFACT_REMOTE_PUBLIC_HOST": HOST,
        "ARTIFACT_REMOTE_ACCESS_TEAM_DOMAIN": TEAM,
        "ARTIFACT_REMOTE_ACCESS_AUD": AUD,
    }

    def test_complete_environment_binds_to_loopback_and_hides_the_key(self) -> None:
        config = remote.RemoteConfig.from_env(self.ENV)
        self.assertEqual((config.bind_host, config.bind_port), ("127.0.0.1", 8787))
        self.assertNotIn("do-not-print", repr(config))

    def test_every_setting_is_required(self) -> None:
        for name in self.ENV:
            with self.subTest(name=name), self.assertRaisesRegex(remote.ConfigError, name):
                remote.RemoteConfig.from_env({**self.ENV, name: " "})

    def test_malformed_settings_are_refused_without_echoing_them(self) -> None:
        for name, value in (
            ("S3_ENDPOINT", "http://plain.example"),
            ("S3_ENDPOINT", "https://[bad"),
            ("PUBLIC_BASE_URL", f"{BASE}/path"),
            ("ARTIFACT_REMOTE_PUBLIC_HOST", f"https://{HOST}"),
            ("ARTIFACT_REMOTE_ACCESS_TEAM_DOMAIN", f"{TEAM}/evil"),
            ("ARTIFACT_REMOTE_BIND_PORT", "0"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(remote.ConfigError, name) as caught:
                remote.RemoteConfig.from_env({**self.ENV, name: value})
            self.assertNotIn(value, str(caught.exception).replace(name, ""))

    def test_entry_point_refuses_to_start_unconfigured(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("S3_", "ARTIFACT_", "PUBLIC_BASE_URL"))}
        env["PYTHONPATH"] = str(ROOT / "src")
        done = subprocess.run(
            [sys.executable, "-m", "artifact_sftp_mcp.remote"], env=env, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(done.returncode, 78)
        self.assertIn("ARTIFACT_REMOTE_ACCESS_AUD", done.stderr)


def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class SignInKeyTests(unittest.TestCase):
    """An unusable reply from the key endpoint is an outage (503), not a bad token (401)."""

    class Broken(io.BytesIO):
        def __init__(self, error: Exception) -> None:
            super().__init__()
            self.error = error

        def read(self, *args: object) -> bytes:
            raise self.error

    def test_unusable_key_sets_are_reported_as_an_outage_and_not_remembered(self) -> None:
        key = rsa_key()
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        good = json.dumps({"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}).encode()
        now = int(time.time())
        token = jwt.encode(
            {"iss": f"https://{TEAM}", "aud": [AUD], "iat": now, "exp": now + 300}, key, "RS256", {"kid": "k1"}
        )
        for name, reply in {
            "html": io.BytesIO(b"<html>blocked</html>"),
            "not an object": io.BytesIO(b"[]"),
            "no keys": io.BytesIO(b'{"keys": []}'),
            "binary": io.BytesIO(b"\xff\xfe\x00"),
            "cut short": self.Broken(http.client.IncompleteRead(b"")),
            "reset": self.Broken(ConnectionResetError()),
        }.items():
            with self.subTest(name):
                verifier = remote.AccessVerifier(TEAM, AUD)
                with unittest.mock.patch("urllib.request.urlopen", return_value=reply):
                    with self.assertRaises(jwt.PyJWKClientConnectionError):
                        verifier.verify(token)
                with unittest.mock.patch("urllib.request.urlopen", return_value=io.BytesIO(good)):
                    self.assertEqual(verifier.verify(token)["aud"], [AUD])


class HttpTests(unittest.TestCase):
    """The real app, verifier, and SDK transport over a real socket."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.key, cls.other_key = rsa_key(), rsa_key()
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()))
        cls.jwks = {"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}
        verifier = remote.AccessVerifier(TEAM, AUD)
        assert verifier._keys.uri == f"https://{TEAM}/cdn-cgi/access/certs"
        verifier._keys.fetch_data = lambda: cls.fetch_keys()
        reader = cls.enterClassContext(fake_s3())
        config = remote.RemoteConfig.from_env(ConfigTests.ENV)
        app = remote.build_app(config, reader=reader, verifier=verifier)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)

        def stop() -> None:
            server.should_exit = True
            thread.join(10)

        cls.addClassCleanup(stop)

    @classmethod
    def fetch_keys(cls) -> dict:
        return cls.jwks

    def token(self, *, key: rsa.RSAPrivateKey | None = None, kid: str = "k1", **claims: object) -> str:
        now = int(time.time())
        payload = {"iss": f"https://{TEAM}", "aud": [AUD], "iat": now, "exp": now + 300, "email": "a@example.com"}
        payload = {name: value for name, value in {**payload, **claims}.items() if value is not None}
        return jwt.encode(payload, key or self.key, algorithm="RS256", headers={"kid": kid})

    def post(self, method: str, params: dict | None = None, *, token: str | None, **headers: str) -> tuple[int, dict]:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        all_headers = {
            "Host": HOST, "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25", **headers,
        }
        if token is not None:
            all_headers["Cf-Access-Jwt-Assertion"] = token
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp", json.dumps(body).encode(), all_headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as error:
            with error:
                raw = error.read()
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, {}

    def test_a_signed_in_client_can_list_and_read(self) -> None:
        status, answer = self.post(
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
            token=self.token(),
        )
        self.assertEqual((status, answer["result"]["serverInfo"]["name"]), (200, "artifact-sftp-remote"))
        _, answer = self.post("tools/list", token=self.token())
        tools = answer["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"artifact_remote_list", "artifact_remote_read"})
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools))
        _, answer = self.post("tools/call", {"name": "artifact_remote_list", "arguments": {}}, token=self.token())
        url = answer["result"]["structuredContent"]["result"]["artifacts"][1]["url"]
        call = {"name": "artifact_remote_read", "arguments": {"reference": url}}
        _, answer = self.post("tools/call", call, token=self.token())
        self.assertIn(THAI, answer["result"]["structuredContent"]["result"]["content"])
        self.assertEqual({method for method, _ in FakeS3.requests}, {"GET"})

    def test_tool_errors_are_marked(self) -> None:
        call = {"name": "artifact_remote_read", "arguments": {"reference": "_history/x"}}
        _, answer = self.post("tools/call", call, token=self.token())
        self.assertTrue(answer["result"]["isError"])

    def test_unverified_requests_are_refused(self) -> None:
        now = int(time.time())
        unsigned = jwt.encode({"iss": f"https://{TEAM}", "aud": [AUD], "iat": now, "exp": now + 300}, None, "none")
        for name, token in {
            "missing": None,
            "garbage": "not-a-token",
            "unsigned": unsigned,
            "wrong key": self.token(key=self.other_key),
            "unknown kid": self.token(kid="k2"),
            "other application": self.token(aud=["b" * 64]),
            "other team": self.token(iss="https://other.cloudflareaccess.com"),
            "issued in the future": self.token(iat=now + 900, exp=now + 1200),
            "expired": self.token(iat=now - 900, exp=now - 300),
            "no expiry": self.token(exp=None),
            "no audience": self.token(aud=None),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.post("tools/list", token=token), (401, {"error": "unauthorized"}))

    def test_a_bearer_token_alone_is_not_enough(self) -> None:
        status, _ = self.post("tools/list", token=None, Authorization=f"Bearer {self.token()}")
        self.assertEqual(status, 401)

    def test_two_assertions_are_refused(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/mcp", skip_host=True)
        for name, value in (("Host", HOST), ("Content-Length", "0")):
            connection.putheader(name, value)
        for _ in range(2):
            connection.putheader("Cf-Access-Jwt-Assertion", self.token())
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 401)

    def test_a_foreign_browser_origin_is_refused(self) -> None:
        status, _ = self.post("tools/list", token=self.token(), Origin="https://evil.example")
        self.assertEqual(status, 403)

    def test_every_path_is_gated(self) -> None:
        for path in ("/", "/healthz", "/.well-known/oauth-protected-resource"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=20)
            self.assertEqual(caught.exception.code, 401)
            caught.exception.close()

    def test_another_host_header_is_refused(self) -> None:
        status, _ = self.post("tools/list", token=self.token(), Host="evil.example")
        self.assertEqual(status, 421)

    def test_unreachable_sign_in_keys_fail_closed(self) -> None:
        def down() -> dict:
            raise jwt.PyJWKClientConnectionError("down")

        with unittest.mock.patch.object(type(self), "fetch_keys", down):
            status, _ = self.post("tools/list", token=self.token(kid="rotated"))
        self.assertEqual(status, 503)


if __name__ == "__main__":
    unittest.main()
