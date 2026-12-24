"""Offline SigV4 and S3 driver tests for the artifact-sftp publisher helper."""

import contextlib
import hashlib
import hmac
import importlib.util
import io
import os
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import urllib.parse
from pathlib import Path

# Load s3_helper module dynamically
HELPER_PATH = Path(__file__).resolve().parent.parent / "skills" / "artifact-sftp" / "scripts" / "s3_helper.py"
spec = importlib.util.spec_from_file_location("s3_helper", str(HELPER_PATH))
s3_helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s3_helper)

CONFIG = {
    "S3_ENDPOINT": "https://account123.r2.cloudflarestorage.com",
    "S3_BUCKET": "my-artifacts",
    "S3_ACCESS_KEY_ID": "TEST-ACCESS-KEY-ID-EXAMPLE",
    "S3_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # pragma: allowlist secret
    "S3_REGION": "auto",
}


def fake_response(payload: bytes = b"") -> io.BytesIO:
    resp = io.BytesIO(payload)
    resp.status = 200
    resp.headers = {}
    return resp


class S3HelperTests(unittest.TestCase):
    def test_mcp_environment_gate(self) -> None:
        """s3_helper refuses direct CLI invocation without ARTIFACT_SFTP_MCP_CALL=1."""
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as ctx:
                s3_helper.require_mcp_call()
            self.assertEqual(ctx.exception.code, 10)
        with unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}):
            s3_helper.require_mcp_call()  # Should not raise

    def test_sigv4_aws_get_vanilla_official_vector(self) -> None:
        """s3_helper's key derivation and signature reproduce the official AWS get-vanilla test vector."""
        # Official AWS SigV4 get-vanilla test vector (published example values, not credentials):
        secret_key = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"  # pragma: allowlist secret
        date_stamp = "20150830"
        region = "us-east-1"
        service = "service"

        signing_key = s3_helper._get_signature_key(secret_key, date_stamp, region, service)
        expected_k_signing_hex = "938127b5336810ddb6a5d6af445fcac9e371f9ed418ed386b022aed82901be75"  # pragma: allowlist secret
        self.assertEqual(signing_key.hex(), expected_k_signing_hex)

        # Official Canonical Request string to sign for get-vanilla
        string_to_sign = (
            "AWS4-HMAC-SHA256\n"
            "20150830T123600Z\n"
            "20150830/us-east-1/service/aws4_request\n"
            "bb579772317eb040ac9ed261061d46c1f17a8133879d6129b6e1c25292927e63"  # pragma: allowlist secret
        )
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        expected_sig = "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"  # pragma: allowlist secret
        self.assertEqual(signature, expected_sig)

    def test_sigv4_aws_iam_documentation_vector(self) -> None:
        """s3_helper's key derivation matches the AWS documentation example (IAM)."""
        secret_key = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # pragma: allowlist secret
        date_stamp = "20150830"
        region = "us-east-1"
        service = "iam"

        signing_key = s3_helper._get_signature_key(secret_key, date_stamp, region, service)
        expected_k_signing_hex = "2c94c0cf5378ada6887f09bb697df8fc0affdb34ba1cdd5bda32b664bd55b73c"  # pragma: allowlist secret
        self.assertEqual(signing_key.hex(), expected_k_signing_hex)

    def test_s3_client_put_and_cache_control(self) -> None:
        """S3 PUT request headers and cache-control semantics for public vs private artifacts."""
        client = s3_helper.S3Client(CONFIG)
        captured_requests = []

        def mock_urlopen(req, timeout=30):
            captured_requests.append(req)
            return fake_response()

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_urlopen):
            # 1. Test Put Private Object
            client.put_object("codex/private/test-slug/index.html", b"<h1>Private</h1>", cache_control="private, no-cache")
            # 2. Test Put Public Object
            client.put_object("codex/public/test-slug/index.html", b"<h1>Public</h1>", cache_control="public, max-age=300")

        self.assertEqual(len(captured_requests), 2)
        req1, req2 = captured_requests
        self.assertEqual(req1.get_method(), "PUT")
        self.assertEqual(req1.get_header("Cache-control"), "private, no-cache")
        self.assertEqual(req1.get_header("Content-type"), "text/html; charset=utf-8")
        self.assertIn("AWS4-HMAC-SHA256", req1.headers["Authorization"])
        self.assertEqual(req2.get_header("Cache-control"), "public, max-age=300")

    def test_s3_client_list_pagination(self) -> None:
        """list_objects_v2_paged correctly iterates over multiple continuation tokens."""
        client = s3_helper.S3Client(CONFIG)

        page1_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
            <IsTruncated>true</IsTruncated>
            <NextContinuationToken>token-page-2</NextContinuationToken>
            <Contents><Key>codex/public/doc1/index.html</Key></Contents>
            <Contents><Key>codex/public/doc2/index.html</Key></Contents>
        </ListBucketResult>"""

        page2_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
            <IsTruncated>false</IsTruncated>
            <Contents><Key>codex/public/doc3/index.html</Key></Contents>
        </ListBucketResult>"""

        calls = []

        def mock_urlopen(req, timeout=30):
            calls.append(req.full_url)
            return fake_response(page2_xml if "continuation-token=token-page-2" in req.full_url else page1_xml)

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_urlopen):
            keys, _ = client.list_objects_v2_paged(prefix="codex/public/")

        self.assertEqual(len(calls), 2)
        self.assertEqual(keys, [
            "codex/public/doc1/index.html",
            "codex/public/doc2/index.html",
            "codex/public/doc3/index.html",
        ])

    def test_s3_client_head_status(self) -> None:
        """HEAD distinguishes 200 (exists) from 404 (absent) and raises on 403."""
        client = s3_helper.S3Client(CONFIG)

        # 200 OK
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=fake_response()):
            self.assertIs(client.head_object("key.html"), True)

        # 404 Not Found
        def mock_404(req, timeout=30):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"Not Found"))

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_404):
            self.assertIs(client.head_object("key.html"), False)

        # 403 Forbidden -> SystemExit
        def mock_403(req, timeout=30):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"Access Denied"))

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_403):
            with self.assertRaises(SystemExit) as ctx:
                client.head_object("key.html")
            self.assertEqual(ctx.exception.code, 4)

    def test_transport_failure_is_never_reported_as_absent(self) -> None:
        """A transport error must not exit 1: the overwrite guard reads 1 as
        "the slug is not there, create it" and would overwrite a foreign slug
        without a custody check."""
        client = s3_helper.S3Client(CONFIG)

        def mock_transport_error(req, timeout=30):
            raise urllib.error.URLError("connection refused")

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_transport_error):
            with self.assertRaises(SystemExit) as ctx:
                client.head_object("key.html")
        self.assertNotEqual(ctx.exception.code, 1)
        self.assertEqual(ctx.exception.code, 4)

    def test_exists_op_exits_one_only_for_a_genuine_404(self) -> None:
        """The `exists` op reserves exit 1 for "the object is really not there"."""
        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", ["s3_helper.py", "exists", "codex/private/slug/index.html"]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}):

                def mock_404(req, timeout=30):
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b"Not Found"))

                with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_404):
                    with self.assertRaises(SystemExit) as ctx:
                        s3_helper.main()
                self.assertEqual(ctx.exception.code, 1)

                def mock_transport_error(req, timeout=30):
                    raise urllib.error.URLError("connection refused")

                with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_transport_error):
                    with self.assertRaises(SystemExit) as ctx:
                        s3_helper.main()
                self.assertEqual(ctx.exception.code, 4)

    def test_missing_config_is_a_failure_not_an_absence(self) -> None:
        """A missing config file means "cannot verify", never "not there"."""
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "no-such-config"
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(missing)), \
                 unittest.mock.patch.object(sys, "argv", ["s3_helper.py", "exists", "codex/private/slug/index.html"]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.main()
            self.assertEqual(ctx.exception.code, 4)

    def test_unexpected_exceptions_never_exit_one(self) -> None:
        """Any exception that is not a deliberate exit must become exit 4.

        A malformed endpoint makes urlparse raise before the request is even
        built, and a body read can die mid-stream inside the HTTPError
        handler. Both used to escape as an uncaught exception, and an
        uncaught exception exits 1 — the code the overwrite guard reads as
        "the slug is not there, create it".
        """
        broken = dict(CONFIG, S3_ENDPOINT="https://[::1")
        client = s3_helper.S3Client(broken)
        with self.assertRaises(SystemExit) as ctx:
            client.head_object("key.html")
        self.assertEqual(ctx.exception.code, 4)

        # A body read that raises inside the HTTPError handler.
        ok_client = s3_helper.S3Client(CONFIG)

        class ExplodingBody:
            """An error response whose body dies mid-read."""

            def fileno(self):
                return 0

            def read(self, *args, **kwargs):
                raise OSError("connection reset mid-body")

            def close(self):
                return None

        def mock_404(req, timeout=30):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, ExplodingBody())

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_404):
            with self.assertRaises(SystemExit) as ctx:
                ok_client.get_object("key.html")
        self.assertEqual(ctx.exception.code, 4)

    def test_bounded_read_catches_a_body_that_dies_mid_read(self) -> None:
        """The read guard inside _bounded_read must fail with exit 4.

        The handler is called directly on purpose: going through head_object()
        would pass even without this guard, because the request wrapper already
        converts the exception — and the test would then protect nothing.
        """

        class ExplodingResponse:
            headers = {}

            def read(self, *args, **kwargs):
                raise OSError("connection reset mid-body")

        with self.assertRaises(SystemExit) as ctx:
            s3_helper._bounded_read(ExplodingResponse())
        self.assertEqual(ctx.exception.code, 4)

    def test_a_body_cut_short_by_the_connection_is_a_failure(self) -> None:
        """A real socket that promises 100 bytes and closes after 10 must not
        yield 10 bytes as the whole object: sized reads return short silently."""
        import http.server
        import threading

        class CutShort(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"0123456789")
                self.wfile.flush()
                self.close_connection = True

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CutShort)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = s3_helper.S3Client({**CONFIG, "S3_ENDPOINT": f"http://127.0.0.1:{server.server_port}"})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            client.get_object("key.html")
        self.assertEqual(ctx.exception.code, 4)
        self.assertIn("ended early", stderr.getvalue())

    def test_unreadable_config_is_a_failure_not_an_absence(self) -> None:
        """A config file that cannot be read means "cannot verify".

        The path is a directory, so open() raises OSError for every user —
        including root, where a mode-000 file would still be readable and the
        check would silently stop testing anything.
        """
        with tempfile.TemporaryDirectory() as temp:
            unreadable = Path(temp) / "config-dir"
            unreadable.mkdir()
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(unreadable)):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.read_cfg()
            self.assertEqual(ctx.exception.code, 4)

    def test_upload_orders_snapshot_before_live_index(self) -> None:
        """The immutable snapshot uploads first: a failed snapshot PUT must
        never leave the live index serving content without its snapshot."""
        client = s3_helper.S3Client(CONFIG)
        uploaded_keys = []

        def mock_urlopen(req, timeout=30):
            uploaded_keys.append(urllib.parse.unquote(req.full_url))
            return fake_response()

        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "artifact.html"
            local.write_bytes(b"<html></html>")
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "upload", str(local), "codex/private/slug",
                     "slug--1--20260101T000000Z.html", "private",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_urlopen):
                s3_helper.main()

        self.assertEqual(len(uploaded_keys), 2)
        self.assertIn("slug--1--20260101T000000Z.html", uploaded_keys[0])
        self.assertIn("index.html", uploaded_keys[1])

    def test_get_rejects_oversized_content_length_before_reading(self) -> None:
        """A Content-Length above the 5 MiB ceiling is rejected before buffering the body."""
        client = s3_helper.S3Client(CONFIG)
        oversized = fake_response()
        oversized.headers = {"Content-Length": str(6 * 1024 * 1024)}
        stderr = io.StringIO()
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=oversized), \
             contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                client.get_object("key.html")
        self.assertEqual(ctx.exception.code, 4)
        self.assertIn("safety ceiling", stderr.getvalue())

    def test_get_rejects_bodies_streaming_past_the_ceiling(self) -> None:
        """Without Content-Length, reading stops just past the ceiling instead of buffering the object."""
        client = s3_helper.S3Client(CONFIG)
        streaming = fake_response(b"A" * (5 * 1024 * 1024 + 1))
        streaming.headers = {}
        stderr = io.StringIO()
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=streaming), \
             contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                client.get_object("key.html")
        self.assertEqual(ctx.exception.code, 4)
        self.assertIn("safety ceiling", stderr.getvalue())

    def test_upload_with_dash_skips_snapshot_object(self) -> None:
        """Passing '-' as versioned_name uploads index.html only."""
        uploaded_keys = []

        def mock_urlopen(req, timeout=30):
            uploaded_keys.append(urllib.parse.unquote(req.full_url))
            return fake_response()

        with tempfile.TemporaryDirectory() as temp:
            local = Path(temp) / "artifact.html"
            local.write_bytes(b"<html></html>")
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "upload", str(local), "codex/private/slug", "-", "private",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_urlopen):
                s3_helper.main()

        self.assertEqual(len(uploaded_keys), 1)
        self.assertTrue(uploaded_keys[0].endswith("/codex/private/slug/index.html"))

    def test_get_bundle_returns_etag_and_distinguishes_404_from_error(self) -> None:
        """get_bundle prints etag:<val> on 200, exits 1 on 404, and exits 4 on 500."""
        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            out_file = Path(temp) / "history.bundle"
            resp = fake_response(b"bundle-bytes")
            resp.headers = {"ETag": '"abc123"'}
            stdout = io.StringIO()
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "get_bundle", "_history/codex/private/slug.bundle", str(out_file),
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", return_value=resp), \
                 contextlib.redirect_stdout(stdout):
                s3_helper.main()
            self.assertEqual(out_file.read_bytes(), b"bundle-bytes")
            self.assertEqual(stdout.getvalue().strip(), 'etag:"abc123"')

            def mock_404(req, timeout=30):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "get_bundle", "_history/codex/private/slug.bundle", str(out_file),
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_404):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.main()
            self.assertEqual(ctx.exception.code, 1)

            def mock_500(req, timeout=30):
                raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b"boom"))

            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "get_bundle", "_history/codex/private/slug.bundle", str(out_file),
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_500):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.main()
            self.assertEqual(ctx.exception.code, 4)

    def test_get_bundle_rejects_oversized_body(self) -> None:
        client = s3_helper.S3Client(CONFIG)
        oversized = fake_response()
        oversized.headers = {"Content-Length": str(s3_helper.MAX_BUNDLE_BYTES + 1)}
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=oversized), \
             contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                client.get_object_with_etag("_history/a/b/c.bundle", max_bytes=s3_helper.MAX_BUNDLE_BYTES)
        self.assertEqual(ctx.exception.code, 4)

    def test_put_bundle_signs_conditional_headers_and_maps_conflicts_to_exit_5(self) -> None:
        """If-None-Match / If-Match are covered by SigV4 SignedHeaders; 412/409 exit 5."""
        captured = []

        def mock_ok(req, timeout=30):
            captured.append(req)
            return fake_response()

        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            bundle = Path(temp) / "history.bundle"
            bundle.write_bytes(b"bundle-data")

            # First publish: If-None-Match: *
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "put_bundle", str(bundle), "_history/codex/private/slug.bundle", "*",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_ok):
                s3_helper.main()

            # Subsequent publish: If-Match: "etag-v1"
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "put_bundle", str(bundle), "_history/codex/private/slug.bundle", '"etag-v1"',
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_ok):
                s3_helper.main()

            self.assertEqual(len(captured), 2)
            req1, req2 = captured
            self.assertEqual(req1.get_header("If-none-match"), "*")
            self.assertIn("SignedHeaders=", req1.headers["Authorization"])
            signed1 = req1.headers["Authorization"].split("SignedHeaders=")[1].split(",")[0]
            self.assertIn("if-none-match", signed1.split(";"))

            self.assertEqual(req2.get_header("If-match"), '"etag-v1"')
            signed2 = req2.headers["Authorization"].split("SignedHeaders=")[1].split(",")[0]
            self.assertIn("if-match", signed2.split(";"))

            # HTTP 412 and 409 -> exit 5 (EXIT_CONFLICT)
            for status in (412, 409):
                def mock_conflict(req, timeout=30, code=status):
                    raise urllib.error.HTTPError(req.full_url, code, "Conflict", {}, io.BytesIO(b"etag mismatch"))

                with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                     unittest.mock.patch.object(sys, "argv", [
                         "s3_helper.py", "put_bundle", str(bundle), "_history/codex/private/slug.bundle", '"stale"',
                     ]), \
                     unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                     unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_conflict):
                    with self.assertRaises(SystemExit) as ctx:
                        s3_helper.main()
                self.assertEqual(ctx.exception.code, 5)

            # Oversized bundle -> exit 4
            big_bundle = Path(temp) / "big.bundle"
            with open(big_bundle, "wb") as handle:
                handle.seek(s3_helper.MAX_BUNDLE_BYTES)
                handle.write(b"\x00")
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "put_bundle", str(big_bundle), "_history/codex/private/slug.bundle", "*",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.main()
            self.assertEqual(ctx.exception.code, 4)

    def test_delete_key_is_idempotent_on_404_and_fails_4_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            deleted = []

            def mock_404(req, timeout=30):
                deleted.append((req.get_method(), req.full_url))
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "delete_key", "_history/codex/private/slug.bundle",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_404):
                s3_helper.main()
            self.assertEqual(len(deleted), 1)
            self.assertEqual(deleted[0][0], "DELETE")
            self.assertIn("_history/codex/private/slug.bundle", deleted[0][1])

            def mock_403(req, timeout=30):
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"denied"))

            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", [
                     "s3_helper.py", "delete_key", "_history/codex/private/slug.bundle",
                 ]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", side_effect=mock_403):
                with self.assertRaises(SystemExit) as ctx:
                    s3_helper.main()
            self.assertEqual(ctx.exception.code, 4)

    def test_bundle_guards_symlink_cond_and_rkey(self) -> None:
        client = s3_helper.S3Client(CONFIG)
        with self.assertRaises(SystemExit) as ctx:
            client.put_object_conditional(
                "_history/a/b/c.bundle", b"x", if_match='"e"', if_none_match="*"
            )
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            client.put_object_conditional("_history/a/b/c.bundle", b"x")
        self.assertEqual(ctx.exception.code, 2)

        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text(
                "\n".join(f"{key}={value}" for key, value in CONFIG.items()) + "\n",
                encoding="utf-8",
            )
            real = Path(temp) / "real.bundle"
            real.write_bytes(b"ok")
            sym = Path(temp) / "sym.bundle"
            sym.symlink_to(real)

            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}):
                for argv in (
                    ["s3_helper.py", "get_bundle", "_history/a/b/c.bundle", str(sym)],
                    ["s3_helper.py", "put_bundle", str(sym), "_history/a/b/c.bundle", "*"],
                ):
                    with unittest.mock.patch.object(sys, "argv", argv):
                        with self.assertRaises(SystemExit) as ctx:
                            s3_helper.main()
                    self.assertEqual(ctx.exception.code, 4)
                for argv in (
                    ["s3_helper.py", "put_bundle", str(real), "_history/a/b/c.bundle", "-"],
                    ["s3_helper.py", "put_bundle", str(real), "_history/a/b/c.bundle"],
                    ["s3_helper.py", "get_bundle", "_history/../secret", str(real)],
                    ["s3_helper.py", "delete_key", "_history/a/b/"],
                ):
                    with unittest.mock.patch.object(sys, "argv", argv):
                        with self.assertRaises(SystemExit) as ctx:
                            s3_helper.main()
                    self.assertEqual(ctx.exception.code, 2)

    def test_publish_bundle_and_index_prevents_stale_index_regression(self) -> None:
        class Store:
            def __init__(self):
                self.objs: dict[str, tuple[bytes, str]] = {
                    "_history/c/private/s.bundle": (b"bundle-v1", '"b1"'),
                    "c/private/s/index.html": (b"idx-v1", '"i1"'),
                }
                self.seq = 1

            def next_etag(self, prefix: str) -> str:
                self.seq += 1
                return f'"{prefix}{self.seq}"'

        def make_client(store: Store) -> s3_helper.S3Client:
            client = s3_helper.S3Client(CONFIG)

            def _req(method, path, query_params=None, headers=None, body=b"", max_bytes=None, timeout=30):
                headers = headers or {}
                if method == "HEAD":
                    if path not in store.objs:
                        return 404, b"", {}
                    return 200, b"", {"ETag": store.objs[path][1]}
                if method == "PUT":
                    if_none = headers.get("If-None-Match")
                    if_match = headers.get("If-Match")
                    if if_none == "*" and path in store.objs:
                        return 412, b"exists", {}
                    if if_match and (path not in store.objs or store.objs[path][1] != if_match):
                        return 412, b"etag mismatch", {}
                    et = store.next_etag("e")
                    store.objs[path] = (body, et)
                    return 200, b"", {"ETag": et}
                raise AssertionError(f"unexpected {method} {path}")

            client._request = _req  # type: ignore[method-assign]
            return client

        # Case 1: A writes bundle-v2 and pauses before index; B writes bundle-v3 + idx-v3;
        # A resumes and MUST abort (exit 5) without overwriting idx-v3 with idx-v2.
        st1 = Store()
        c_a = make_client(st1)
        c_b = make_client(st1)

        def hook_interleave_b(stage: str) -> None:
            if stage == "after_bundle_put":
                b_et = st1.objs["_history/c/private/s.bundle"][1]
                i_et = st1.objs["c/private/s/index.html"][1]
                c_b.publish_bundle_and_index(
                    "_history/c/private/s.bundle", b"bundle-v3", b_et,
                    "c/private/s/index.html", b"idx-v3", i_et,
                )

        with self.assertRaises(SystemExit) as ctx:
            c_a.publish_bundle_and_index(
                "_history/c/private/s.bundle", b"bundle-v2", '"b1"',
                "c/private/s/index.html", b"idx-v2", '"i1"',
                _hook=hook_interleave_b,
            )
        self.assertEqual(ctx.exception.code, 5)
        self.assertEqual(st1.objs["_history/c/private/s.bundle"][0], b"bundle-v3")
        self.assertEqual(st1.objs["c/private/s/index.html"][0], b"idx-v3")

        # Case 2: B writes bundle-v3; stale A lands idx-v2 right before B's index PUT;
        # B detects 412 with its bundle still current, refreshes index ETag, and wins idx-v3.
        st2 = Store()
        st2.objs["_history/c/private/s.bundle"] = (b"bundle-v3", '"b3"')
        c_b2 = make_client(st2)
        injected = {"done": False}

        def hook_stale_index(stage: str) -> None:
            if stage == "before_index_put" and not injected["done"]:
                injected["done"] = True
                st2.objs["c/private/s/index.html"] = (b"idx-v2-stale", '"i2-stale"')

        c_b2.publish_bundle_and_index(
            "_history/c/private/s.bundle", b"bundle-v3-next", '"b3"',
            "c/private/s/index.html", b"idx-v3-next", '"i1"',
            _hook=hook_stale_index,
        )
        self.assertEqual(st2.objs["_history/c/private/s.bundle"][0], b"bundle-v3-next")
        self.assertEqual(st2.objs["c/private/s/index.html"][0], b"idx-v3-next")

        # head_etag CLI returns 0 with etag:, 1 on 404, 4 when 200 omits ETag.
        with tempfile.TemporaryDirectory() as temp:
            config_file = Path(temp) / "config"
            config_file.write_text("\n".join(f"{k}={v}" for k, v in CONFIG.items()) + "\n", encoding="utf-8")

            class _Resp:
                status = 200
                headers = {"ETag": '"abc"'}
                def read(self, *a): return b""
                def __enter__(self): return self
                def __exit__(self, *a): return False

            out = io.StringIO()
            with unittest.mock.patch.object(s3_helper, "CONFIG", str(config_file)), \
                 unittest.mock.patch.object(sys, "argv", ["s3_helper.py", "head_etag", "c/private/s/index.html"]), \
                 unittest.mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 unittest.mock.patch.object(urllib.request, "urlopen", return_value=_Resp()), \
                 contextlib.redirect_stdout(out):
                s3_helper.main()
            self.assertEqual(out.getvalue().strip(), 'etag:"abc"')

    def test_head_object_etag_allows_bundle_over_5mib(self) -> None:
        class _BigHeadResp:
            status = 200
            headers = {"ETag": '"big-7mb"', "Content-Length": str(7 * 1024 * 1024)}
            def read(self, *a): raise AssertionError("HEAD must not read body")
            def __enter__(self): return self
            def __exit__(self, *a): return False

        client = s3_helper.S3Client(CONFIG)
        with unittest.mock.patch.object(urllib.request, "urlopen", return_value=_BigHeadResp()):
            self.assertEqual(client.head_object_etag("_history/c/private/big.bundle"), '"big-7mb"')


if __name__ == "__main__":
    unittest.main()
