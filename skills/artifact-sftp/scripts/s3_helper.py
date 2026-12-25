#!/usr/bin/env python3
"""S3-compatible object storage transport for artifact-sftp (Cloudflare R2, AWS S3, MinIO).

Implements AWS Signature Version 4 (SigV4) using Python standard library with zero external dependencies.
Reads configuration strictly from ~/.config/artifact-sftp/config, or the bound
project's profiles/<name>/config beside it (0600), so secrets never land in argv.

Operations:
  exists RKEY
  head_etag RKEY
  upload LOCAL RPATH [VERSIONED_NAME] [VISIBILITY]
  get RKEY LOCAL
  get_bundle RKEY LOCAL
  put_bundle LOCAL RKEY [IF_MATCH_OR_STAR]
  publish_pair BUNDLE_LOCAL BUNDLE_KEY BUNDLE_COND INDEX_LOCAL INDEX_KEY INDEX_COND [VISIBILITY]
  delete RPATH
  delete_key RKEY
  list RBASE
  versions RPATH
  test_connection

Exit codes:
  0 ok | 1 the object genuinely does not exist (HTTP 404) | 2 usage error
  | 4 storage refused, errored, or unreachable | 5 conditional write conflict (HTTP 412/409)
  | 10 internal bypass attempt

Only 1 may mean "absent". Every other failure exits 4, because the publish
overwrite guard reads "1" as "the slug is not there, create it" and any other
code as "could not verify, refuse" — a transport error that exited 1 would
overwrite a foreign slug without a custody check.
"""
import datetime
import hashlib
import hmac
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

CONFIG = os.path.expanduser("~/.config/artifact-sftp/config")
MAX_BYTES = 5 * 1024 * 1024  # 5 MiB safety limit for HTML
MAX_BUNDLE_BYTES = 10 * 1024 * 1024  # 10 MiB safety limit for Git history bundles

EXIT_ABSENT = 1  # the object genuinely does not exist (HTTP 404)
EXIT_FAILED = 4  # storage refused, errored, or could not be reached at all
EXIT_CONFLICT = 5  # conditional write conflict (HTTP 412 Precondition Failed / 409 Conflict)
EXIT_USAGE = 2  # the caller invoked this helper wrongly


def _fail(message, code=EXIT_FAILED):
    """Fail with a code that can never be mistaken for "the object is absent".

    The overwrite guard reads exit 1 as "the slug is not there, create it" and
    any other code as "could not verify, refuse". A plain ``sys.exit(str)``
    would exit 1, so a transport error (DNS, refused connection, TLS, socket
    timeout) used to look like a 404 and let a publish overwrite a foreign
    slug without a custody check.
    """
    try:
        print(message, file=sys.stderr)
    except Exception:
        # A failing stderr write must not change the exit code: the caller
        # still needs to see 4 ("could not verify"), not an uncaught
        # exception's status 1 ("absent").
        pass
    raise SystemExit(code)


if "ARTIFACT_SFTP_PROFILE" in os.environ:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", os.environ["ARTIFACT_SFTP_PROFILE"]):
        _fail("invalid ARTIFACT_SFTP_PROFILE name")
    CONFIG = os.path.expanduser(
        f"~/.config/artifact-sftp/profiles/{os.environ['ARTIFACT_SFTP_PROFILE']}/config"
    )


def require_mcp_call():
    """Keep this transport internal to the Artifact SFTP MCP adapter."""
    if os.environ.get("ARTIFACT_SFTP_MCP_CALL") != "1":
        print(
            "s3_helper.py is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_* tools.",
            file=sys.stderr,
        )
        raise SystemExit(10)


def read_cfg():
    cfg = {}
    if not os.path.isfile(CONFIG):
        _fail(f"config not found: {CONFIG}")
    try:
        handle = open(CONFIG, "r", encoding="utf-8")
    except OSError as e:
        _fail(f"config could not be read ({CONFIG}): {e}")
    with handle as f:
        for raw in f:
            line = raw.rstrip("\n").rstrip("\r")
            if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def _sign(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _get_signature_key(key, date_stamp, region_name, service_name):
    k_date = _sign(("AWS4" + key).encode("utf-8"), date_stamp)
    k_region = hmac.new(k_date, region_name.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service_name.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def _bounded_read(resp, max_bytes=MAX_BYTES):
    """Read a response body without ever buffering more than max_bytes."""
    length = resp.headers.get("Content-Length") if resp.headers is not None else None
    if length is not None and length.strip().isdigit() and int(length) > max_bytes:
        _fail(f"response exceeds {max_bytes} byte safety ceiling (Content-Length: {length})")
    try:
        data = resp.read(max_bytes + 1)
    except Exception as e:
        # The body died mid-read (reset, timeout, proxy error). It must not
        # escape as an uncaught exception: that exits 1, and 1 is the code
        # that means "the object is absent".
        _fail(f"S3 response body could not be read: {e}")
    if len(data) > max_bytes:
        _fail(f"response exceeds {max_bytes} byte safety ceiling (streamed past the limit)")
    # A sized read returns short data, without raising, when the connection
    # closes early. A cut body must never pass as the whole object.
    if length is not None and length.strip().isdigit() and len(data) != int(length):
        _fail(f"S3 response body ended early ({len(data)} of {int(length)} bytes)")
    return data


def _header_value(headers, name):
    """Case-insensitive header lookup across HTTPMessage and plain dicts."""
    if headers is None:
        return None
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v).strip()
    return None


class S3Client:
    def __init__(self, cfg):
        self.endpoint = cfg.get("S3_ENDPOINT", "").rstrip("/")
        self.bucket = cfg.get("S3_BUCKET", "")
        self.access_key = cfg.get("S3_ACCESS_KEY_ID", "")
        self.secret_key = cfg.get("S3_SECRET_ACCESS_KEY", "")
        self.region = cfg.get("S3_REGION", "auto")
        if not self.endpoint or not self.bucket or not self.access_key or not self.secret_key:
            _fail("missing required S3 config: S3_ENDPOINT, S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY")

    def _request(self, method, path, query_params=None, headers=None, body=b"", timeout=30, max_bytes=MAX_BYTES):
        # Every step of a request can raise for reasons that have nothing to do
        # with whether the object exists: a malformed endpoint (urlparse), an
        # unknown URL scheme (Request), a body read that dies mid-stream. An
        # uncaught exception exits 1, and 1 is the code that means "absent" —
        # so the whole request is wrapped and every failure becomes exit 4.
        try:
            return self._request_inner(method, path, query_params, headers, body, timeout, max_bytes=max_bytes)
        except SystemExit:
            raise
        except Exception as e:
            _fail(f"S3 request failed ({method} {path}): {e}")

    def _request_inner(self, method, path, query_params=None, headers=None, body=b"", timeout=30, max_bytes=MAX_BYTES):
        if headers is None:
            headers = {}
        if query_params is None:
            query_params = {}

        # Normalize URL path
        norm_path = "/" + self.bucket + ("/" + path.lstrip("/") if path.lstrip("/") else "")
        parsed_endpoint = urllib.parse.urlparse(self.endpoint)
        host = parsed_endpoint.netloc
        scheme = parsed_endpoint.scheme or "https"

        # Canonical URI encoding (RFC 3986)
        canonical_uri = urllib.parse.quote(norm_path, safe="/~")

        # Query string with RFC 3986 encoding (%20 instead of +)
        sorted_params = sorted(query_params.items())
        query_parts = []
        for k, v in sorted_params:
            k_enc = urllib.parse.quote(str(k), safe="~")
            v_enc = urllib.parse.quote(str(v), safe="~")
            query_parts.append(f"{k_enc}={v_enc}")
        query_string = "&".join(query_parts)

        # Wire URL using exact canonical URI path
        url = f"{scheme}://{host}{canonical_uri}" + (f"?{query_string}" if query_string else "")

        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")

        payload_hash = hashlib.sha256(body).hexdigest()

        # Prepare headers for SigV4
        canonical_headers_dict = {
            "host": host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
        }
        for k, v in headers.items():
            canonical_headers_dict[k.lower().strip()] = str(v).strip()

        sorted_header_keys = sorted(canonical_headers_dict.keys())
        canonical_headers = "".join(f"{k}:{canonical_headers_dict[k]}\n" for k in sorted_header_keys)
        signed_headers = ";".join(sorted_header_keys)

        canonical_request = (
            f"{method}\n"
            f"{canonical_uri}\n"
            f"{query_string}\n"
            f"{canonical_headers}\n"
            f"{signed_headers}\n"
            f"{payload_hash}"
        )

        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = (
            f"{algorithm}\n"
            f"{amz_date}\n"
            f"{credential_scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        signing_key = _get_signature_key(self.secret_key, date_stamp, self.region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        auth_header = (
            f"{algorithm} "
            f"Credential={self.access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        )

        req_headers = {
            "Host": host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": auth_header,
        }
        for k, v in headers.items():
            req_headers[k] = v

        req = urllib.request.Request(
            url,
            data=body if method in ("PUT", "POST") else None,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                # HEAD has no response body; its Content-Length advertises the object size
                # (up to 10 MiB for bundles), so applying the 5 MiB HTML body limit would reject it.
                body_bytes = b"" if method == "HEAD" else _bounded_read(resp, max_bytes=max_bytes)
                return resp.status, body_bytes, resp.headers
        except urllib.error.HTTPError as e:
            body_bytes = b"" if method == "HEAD" else _bounded_read(e, max_bytes=max_bytes)
            return e.code, body_bytes, e.headers
        except Exception as e:
            _fail(f"S3 request failed ({method} {path}): {e}")

    def head_object(self, key):
        status, resp_body, _ = self._request("HEAD", key)
        if status == 200:
            return True
        if status == 404:
            return False
        # Storage refused or errored: exit 4 so callers never confuse "probe
        # failed" with "probe answered 404" — the overwrite guard depends on
        # that distinction before it may treat a slug as absent.
        _fail(f"S3 HEAD failed ({status}): {resp_body.decode('utf-8', errors='replace')}", EXIT_FAILED)

    def head_object_etag(self, key):
        status, resp_body, resp_headers = self._request("HEAD", key)
        if status == 200:
            etag = _header_value(resp_headers, "ETag")
            if not etag:
                _fail(f"S3 HEAD returned 200 without ETag for {key}", EXIT_FAILED)
            return etag
        if status == 404:
            return None
        _fail(f"S3 HEAD failed ({status}): {resp_body.decode('utf-8', errors='replace')}", EXIT_FAILED)

    def put_object(self, key, data, content_type="text/html; charset=utf-8", cache_control="private, no-cache"):
        headers = {
            "Content-Type": content_type,
            "Cache-Control": cache_control,
        }
        status, resp_body, _ = self._request("PUT", key, headers=headers, body=data)
        if status not in (200, 204):
            _fail(f"S3 PUT failed ({status}): {resp_body.decode('utf-8', errors='replace')}")

    def get_object(self, key, max_bytes=MAX_BYTES):
        status, resp_body, _ = self._request("GET", key, max_bytes=max_bytes)
        if status == 404:
            return None
        if status != 200:
            _fail(f"S3 GET failed ({status}): {resp_body.decode('utf-8', errors='replace')}")
        return resp_body

    def get_object_with_etag(self, key, max_bytes=MAX_BUNDLE_BYTES, timeout=120):
        status, resp_body, resp_headers = self._request("GET", key, max_bytes=max_bytes, timeout=timeout)
        if status == 404:
            return None, None
        if status != 200:
            _fail(f"S3 GET failed ({status}): {resp_body.decode('utf-8', errors='replace')}")
        return resp_body, _header_value(resp_headers, "ETag")

    def put_object_conditional(
        self,
        key,
        data,
        content_type="application/octet-stream",
        cache_control="private, no-store",
        if_match=None,
        if_none_match=None,
        timeout=120,
    ):
        if if_match and if_none_match:
            _fail("cannot specify both If-Match and If-None-Match", EXIT_USAGE)
        if not if_match and not if_none_match:
            _fail("conditional PUT requires If-Match or If-None-Match", EXIT_USAGE)
        headers = {
            "Content-Type": content_type,
            "Cache-Control": cache_control,
        }
        if if_match:
            headers["If-Match"] = if_match
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        status, resp_body, resp_headers = self._request("PUT", key, headers=headers, body=data, timeout=timeout)
        if status in (409, 412):
            _fail(
                f"S3 conditional PUT conflict ({status}): {resp_body.decode('utf-8', errors='replace')}",
                EXIT_CONFLICT,
            )
        if status not in (200, 204):
            _fail(f"S3 PUT failed ({status}): {resp_body.decode('utf-8', errors='replace')}")
        return _header_value(resp_headers, "ETag")

    def publish_bundle_and_index(
        self,
        bundle_key,
        bundle_bytes,
        bundle_cond,
        index_key,
        index_bytes,
        index_cond,
        visibility="private",
        max_index_retries=3,
        _hook=None,
    ):
        """Conditionally commit bundle and index.html so a stale index cannot win."""
        bundle_if_none = "*" if bundle_cond == "*" else None
        bundle_if_match = None if bundle_cond == "*" else bundle_cond
        new_bundle_etag = self.put_object_conditional(
            bundle_key,
            bundle_bytes,
            content_type="application/octet-stream",
            cache_control="private, no-store",
            if_match=bundle_if_match,
            if_none_match=bundle_if_none,
        )
        if not new_bundle_etag:
            new_bundle_etag = self.head_object_etag(bundle_key)
        if not new_bundle_etag:
            _fail(f"S3 bundle PUT returned no ETag for {bundle_key}", EXIT_FAILED)

        if _hook is not None:
            _hook("after_bundle_put")

        index_cache = "public, max-age=300" if visibility == "public" else "private, no-cache"
        cur_index_cond = index_cond or "*"
        for _attempt in range(max_index_retries):
            if self.head_object_etag(bundle_key) != new_bundle_etag:
                _fail("concurrent publish superseded bundle before index write", EXIT_CONFLICT)
            if _hook is not None:
                _hook("before_index_put")
            idx_if_none = "*" if cur_index_cond == "*" else None
            idx_if_match = None if cur_index_cond == "*" else cur_index_cond
            try:
                self.put_object_conditional(
                    index_key,
                    index_bytes,
                    content_type="text/html; charset=utf-8",
                    cache_control=index_cache,
                    if_match=idx_if_match,
                    if_none_match=idx_if_none,
                )
            except SystemExit as exc:
                if exc.code != EXIT_CONFLICT:
                    raise
                if self.head_object_etag(bundle_key) != new_bundle_etag:
                    _fail("concurrent publish superseded bundle during index conflict", EXIT_CONFLICT)
                cur_index_cond = self.head_object_etag(index_key) or "*"
                continue
            if self.head_object_etag(bundle_key) != new_bundle_etag:
                _fail("concurrent publish superseded bundle during index write", EXIT_CONFLICT)
            return new_bundle_etag

        _fail("concurrent index update conflict exhausted retries", EXIT_CONFLICT)

    def delete_object(self, key):
        status, resp_body, _ = self._request("DELETE", key)
        if status not in (200, 204, 404):
            _fail(f"S3 DELETE failed ({status}): {resp_body.decode('utf-8', errors='replace')}")

    def list_objects_v2_paged(self, prefix="", delimiter=""):
        """Lists all objects handling pagination tokens (IsTruncated / NextContinuationToken)."""
        all_keys = []
        all_common_prefixes = []
        continuation_token = None

        while True:
            params = {"list-type": "2"}
            if prefix:
                params["prefix"] = prefix
            if delimiter:
                params["delimiter"] = delimiter
            if continuation_token:
                params["continuation-token"] = continuation_token

            status, resp_body, _ = self._request("GET", "", query_params=params)
            if status != 200:
                _fail(f"S3 list objects failed ({status}): {resp_body.decode('utf-8', errors='replace')}")

            root = ET.fromstring(resp_body)
            ns = ""
            if root.tag.startswith("{"):
                ns = root.tag.split("}")[0] + "}"

            for elem in root.findall(f"{ns}Contents"):
                key_elem = elem.find(f"{ns}Key")
                if key_elem is not None and key_elem.text:
                    all_keys.append(key_elem.text)

            for elem in root.findall(f"{ns}CommonPrefixes"):
                prefix_elem = elem.find(f"{ns}Prefix")
                if prefix_elem is not None and prefix_elem.text:
                    all_common_prefixes.append(prefix_elem.text)

            is_truncated_elem = root.find(f"{ns}IsTruncated")
            is_truncated = is_truncated_elem is not None and is_truncated_elem.text == "true"

            if not is_truncated:
                break

            next_token_elem = root.find(f"{ns}NextContinuationToken")
            if next_token_elem is not None and next_token_elem.text:
                continuation_token = next_token_elem.text
            else:
                break

        return all_keys, all_common_prefixes

    def test_connection(self):
        status, _, _ = self._request("GET", "", query_params={"list-type": "2", "max-keys": "1"})
        return status == 200


def main():
    """Entry point: no unexpected exception may leave this process exiting 1."""
    require_mcp_call()
    try:
        _dispatch()
    except SystemExit:
        raise
    except Exception as e:
        _fail(f"S3 helper failed: {e}")


def _dispatch():
    if len(sys.argv) < 2:
        _fail("usage: s3_helper.py exists|head_etag|upload|get|get_bundle|put_bundle|publish_pair|delete|delete_key|list|versions|test_connection [ARGS...]", EXIT_USAGE)

    op = sys.argv[1]
    cfg = read_cfg()
    client = S3Client(cfg)

    if op == "test_connection":
        if client.test_connection():
            print("OK")
            sys.exit(0)
        else:
            _fail("S3 connection preflight failed", EXIT_FAILED)

    elif op == "exists":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py exists <key>", EXIT_USAGE)
        key = sys.argv[2].lstrip("/")
        if not key.endswith("index.html"):
            key = key.rstrip("/") + "/index.html"
        if client.head_object(key):
            sys.exit(0)
        else:
            sys.exit(1)

    elif op == "head_etag":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py head_etag <remote_key>", EXIT_USAGE)
        rkey = sys.argv[2].lstrip("/")
        if not rkey or rkey.endswith("/") or ".." in rkey.split("/"):
            _fail(f"invalid remote key: {rkey!r}", EXIT_USAGE)
        etag = client.head_object_etag(rkey)
        if etag is None:
            sys.exit(EXIT_ABSENT)
        print(f"etag:{etag}")

    elif op == "upload":
        if len(sys.argv) < 4:
            _fail("usage: s3_helper.py upload <local_file> <prefix> [versioned_name] [visibility]", EXIT_USAGE)
        local_file = sys.argv[2]
        prefix = sys.argv[3].strip("/")
        vname = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else None
        visibility = sys.argv[5] if len(sys.argv) > 5 else "private"

        with open(local_file, "rb") as f:
            data = f.read()

        if len(data) > MAX_BYTES:
            _fail(f"artifact size exceeds 5 MiB limit ({len(data)} bytes)")

        # Determine cache control based on visibility
        if visibility == "public":
            index_cache = "public, max-age=300"
            vname_cache = "public, max-age=31536000, immutable"
        else:
            index_cache = "private, no-cache"
            vname_cache = "private, no-cache"

        # Upload the immutable snapshot FIRST: if it fails, the live index is
        # left untouched, so the served artifact never loses its promised
        # snapshot while the manifest still points at the previous version.
        if vname:
            client.put_object(
                f"{prefix}/{vname}",
                data,
                content_type="text/html; charset=utf-8",
                cache_control=vname_cache,
            )

        client.put_object(
            f"{prefix}/index.html",
            data,
            content_type="text/html; charset=utf-8",
            cache_control=index_cache,
        )

    elif op == "get":
        if len(sys.argv) < 4:
            _fail("usage: s3_helper.py get <remote_key> <local_file>", EXIT_USAGE)
        rkey = sys.argv[2].lstrip("/")
        lfile = sys.argv[3]
        data = client.get_object(rkey)
        if data is None:
            sys.exit(1)
        if len(data) > MAX_BYTES:
            _fail(f"downloaded object exceeds 5 MiB safety ceiling ({len(data)} bytes)")
        with open(lfile, "wb") as f:
            f.write(data)

    elif op == "get_bundle":
        if len(sys.argv) < 4:
            _fail("usage: s3_helper.py get_bundle <remote_key> <local_file>", EXIT_USAGE)
        rkey = sys.argv[2].lstrip("/")
        if not rkey or rkey.endswith("/") or ".." in rkey.split("/"):
            _fail(f"invalid remote key: {rkey!r}", EXIT_USAGE)
        lfile = sys.argv[3]
        if os.path.islink(lfile) or os.path.isdir(lfile):
            _fail(f"refusing symlinked or directory bundle destination: {lfile}")
        data, etag = client.get_object_with_etag(rkey, max_bytes=MAX_BUNDLE_BYTES)
        if data is None:
            sys.exit(EXIT_ABSENT)
        if len(data) > MAX_BUNDLE_BYTES:
            _fail(f"downloaded bundle exceeds 10 MiB safety ceiling ({len(data)} bytes)")
        import tempfile
        parent = os.path.dirname(os.path.abspath(lfile)) or "."
        fd, tmp_path = tempfile.mkstemp(prefix=".bundle.", dir=parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, lfile)
        except Exception as exc:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            _fail(f"failed to write bundle destination {lfile}: {exc}")
        if etag:
            print(f"etag:{etag}")

    elif op == "put_bundle":
        if len(sys.argv) < 5:
            _fail("usage: s3_helper.py put_bundle <local_file> <remote_key> <if_match_or_star>", EXIT_USAGE)
        local_file = sys.argv[2]
        rkey = sys.argv[3].lstrip("/")
        if not rkey or rkey.endswith("/") or ".." in rkey.split("/"):
            _fail(f"invalid remote key: {rkey!r}", EXIT_USAGE)
        cond = sys.argv[4].strip()
        if not cond or cond == "-":
            _fail("put_bundle requires '*' or a non-empty ETag condition", EXIT_USAGE)
        if os.path.islink(local_file) or not os.path.isfile(local_file):
            _fail(f"bundle must be a regular non-symlink file: {local_file}")
        with open(local_file, "rb") as f:
            data = f.read(MAX_BUNDLE_BYTES + 1)
        if len(data) > MAX_BUNDLE_BYTES:
            _fail(f"bundle size exceeds 10 MiB limit ({len(data)} bytes)")
        if_none_match = "*" if cond == "*" else None
        if_match = None if cond == "*" else cond
        client.put_object_conditional(
            rkey,
            data,
            content_type="application/octet-stream",
            cache_control="private, no-store",
            if_match=if_match,
            if_none_match=if_none_match,
        )

    elif op == "publish_pair":
        if len(sys.argv) < 8:
            _fail(
                "usage: s3_helper.py publish_pair <bundle_file> <bundle_key> <bundle_cond> <index_file> <index_key> <index_cond> [visibility]",
                EXIT_USAGE,
            )
        bundle_file, bkey, bcond = sys.argv[2], sys.argv[3].lstrip("/"), sys.argv[4].strip()
        index_file, ikey, icond = sys.argv[5], sys.argv[6].lstrip("/"), sys.argv[7].strip()
        visibility = sys.argv[8] if len(sys.argv) > 8 else "private"
        for label, key in (("bundle", bkey), ("index", ikey)):
            if not key or key.endswith("/") or ".." in key.split("/"):
                _fail(f"invalid {label} remote key: {key!r}", EXIT_USAGE)
        for label, cond in (("bundle", bcond), ("index", icond)):
            if not cond or cond == "-":
                _fail(f"publish_pair requires '*' or a non-empty ETag condition for {label}", EXIT_USAGE)
        if os.path.islink(bundle_file) or not os.path.isfile(bundle_file):
            _fail(f"bundle must be a regular non-symlink file: {bundle_file}")
        if os.path.islink(index_file) or not os.path.isfile(index_file):
            _fail(f"index must be a regular non-symlink file: {index_file}")
        with open(bundle_file, "rb") as f:
            bundle_data = f.read(MAX_BUNDLE_BYTES + 1)
        if len(bundle_data) > MAX_BUNDLE_BYTES:
            _fail(f"bundle size exceeds 10 MiB limit ({len(bundle_data)} bytes)")
        with open(index_file, "rb") as f:
            index_data = f.read(MAX_BYTES + 1)
        if len(index_data) > MAX_BYTES:
            _fail(f"artifact size exceeds 5 MiB limit ({len(index_data)} bytes)")
        client.publish_bundle_and_index(
            bkey,
            bundle_data,
            bcond,
            ikey,
            index_data,
            icond,
            visibility=visibility,
        )

    elif op == "delete_key":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py delete_key <remote_key>", EXIT_USAGE)
        rkey = sys.argv[2].lstrip("/")
        if not rkey or rkey.endswith("/") or ".." in rkey.split("/"):
            _fail(f"invalid remote key: {rkey!r}", EXIT_USAGE)
        client.delete_object(rkey)

    elif op == "delete":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py delete <prefix>", EXIT_USAGE)
        prefix = sys.argv[2].strip("/") + "/"
        keys, _ = client.list_objects_v2_paged(prefix=prefix)
        for key in keys:
            client.delete_object(key)

    elif op == "versions":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py versions <prefix>", EXIT_USAGE)
        prefix = sys.argv[2].strip("/") + "/"
        keys, _ = client.list_objects_v2_paged(prefix=prefix)
        for key in sorted(keys):
            filename = key[len(prefix):]
            if filename:
                print(filename)

    elif op == "list":
        if len(sys.argv) < 3:
            _fail("usage: s3_helper.py list <base_prefix>", EXIT_USAGE)
        base = sys.argv[2].strip("/")
        for vis in ("private", "public"):
            prefix = f"{base}/{vis}/"
            _, common_prefixes = client.list_objects_v2_paged(prefix=prefix, delimiter="/")
            for cp in sorted(common_prefixes):
                sub = cp[len(prefix):].rstrip("/")
                if sub:
                    print(f"{vis}/{sub}")

    else:
        _fail(f"unknown op: {op}", EXIT_USAGE)


if __name__ == "__main__":
    main()
