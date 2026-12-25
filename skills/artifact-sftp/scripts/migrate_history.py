#!/usr/bin/env python3
"""Migrate legacy duplicate HTML snapshots (<slug>--<v>--<ts>.html) into Git bundles.

Strictly internal to the Artifact SFTP MCP adapter (ARTIFACT_SFTP_MCP_CALL=1).
Outputs a single structured JSON summary on stdout.

Ordering guarantees (zero data loss):
  1. Download remote history bundle (if any) and remote-only legacy snapshots.
  2. Build & SHA-256 round-trip verify the merged bundle in a staging dir.
  3. Upload remote bundle FIRST (conditional ETag on S3/R2; conflict aborts cleanly).
  4. Atomically install local history.bundle.
  5. Delete remote legacy snapshots ONLY (never index.html). On any failure, keep local files.
  6. Delete local legacy snapshots ONLY (never index.html or history.bundle).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
HISTORY_HELPER = SCRIPT_DIR / "history_bundle.py"
S3_HELPER = SCRIPT_DIR / "s3_helper.py"
SFTP_HELPER = SCRIPT_DIR / "sftp_helper.py"
CONFIG_PATH = Path(os.path.expanduser("~/.config/artifact-sftp/config"))

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
SNAPSHOT_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,62})--([1-9][0-9]*)--([0-9]{8}T[0-9]{6}Z)\.html$")
TOOLS = frozenset({"codex", "openclaw", "claude"})
VISIBILITIES = frozenset({"private", "public"})

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_BUNDLE_BYTES = 10 * 1024 * 1024

LOCK_STALE_SECS = 300
LOCK_RENEW_MARGIN_SECS = 30
LOCK_RENEW_INTERVAL_SECS = 60
LOCK_OWNER_RE = re.compile(r"^owner\.[A-Za-z0-9._-]{1,64}$")
CF_ACCESS_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.cloudflareaccess\.com$"
)


def _is_cf_access_redirect(headers_txt: str, target_url: str) -> bool:
    locations = re.findall(r"^location:[ \t]*([^\r\n]*)", headers_txt, flags=re.IGNORECASE | re.MULTILINE)
    if len(locations) != 1:
        return False
    loc = locations[0].strip()
    if not loc or "\\" in loc or any(ch.isspace() or ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in loc):
        return False
    if loc.startswith("/") and not loc.startswith("//"):
        return loc.startswith("/cdn-cgi/access/")
    try:
        parsed = urllib.parse.urlsplit(loc)
        target = urllib.parse.urlsplit(target_url)
        port = parsed.port or 443
        target_port = target.port or (443 if target.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    if not host or not parsed.path.startswith("/cdn-cgi/access/"):
        return False
    if port == 443 and CF_ACCESS_HOST_RE.fullmatch(host):
        return True
    target_host = (target.hostname or "").lower()
    return bool(target_host) and host == target_host and port == target_port

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_FAILED = 5
EXIT_BYPASS = 10

_ALLOWED_CONFIG_KEYS = frozenset({
    "STORAGE_DRIVER", "SFTP_HOST", "SFTP_USER", "SFTP_PORT", "REMOTE_DIR",
    "PUBLIC_BASE_URL", "DEFAULT_TOOL", "KNOWN_HOSTS", "PROFILE_VERSION",
    "SFTP_PASS", "SSH_KEY", "OP_KEY_REF",
    "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_REGION",
    "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "DEFAULT_LANG", "DEFAULT_TIMEZONE",
})


def _emit(payload: dict[str, object], exit_code: int) -> None:
    print(json.dumps(payload, ensure_ascii=False))
    raise SystemExit(exit_code)


def _fail(code_str: str, message: str, exit_code: int) -> None:
    _emit({"ok": False, "error": {"code": code_str, "message": message}}, exit_code)


if "ARTIFACT_SFTP_PROFILE" in os.environ:
    if not SLUG_RE.fullmatch(os.environ["ARTIFACT_SFTP_PROFILE"]):
        _fail("config_or_auth_failed", "invalid ARTIFACT_SFTP_PROFILE name", EXIT_CONFIG)
    CONFIG_PATH = Path(os.path.expanduser(
        f"~/.config/artifact-sftp/profiles/{os.environ['ARTIFACT_SFTP_PROFILE']}/config"
    ))


def require_mcp_call() -> None:
    if os.environ.get("ARTIFACT_SFTP_MCP_CALL") != "1":
        print(
            "migrate_history.py is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_migrate.",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_BYPASS)


def _py_exec() -> str:
    return os.environ.get("ARTIFACT_SFTP_PYTHON") or sys.executable


def _helper_env() -> dict[str, str]:
    env = {
        "HOME": os.environ.get("HOME", str(Path.home())),
        "PATH": os.environ.get("PATH", os.defpath),
        "ARTIFACT_SFTP_MCP_CALL": "1",
    }
    for k in ("ARTIFACT_SFTP_PROFILE", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "SSH_AUTH_SOCK", "SSH_AGENT_PID", "SystemRoot", "SYSTEMROOT", "WINDIR"):
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def _run(argv: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            env=_helper_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "command timed out")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def _load_config() -> dict[str, str]:
    if CONFIG_PATH.is_symlink() or not CONFIG_PATH.is_file():
        _fail("config_or_auth_failed", f"config not found or unsafe: {CONFIG_PATH}", EXIT_CONFIG)
    try:
        mode = stat.S_IMODE(CONFIG_PATH.stat().st_mode)
    except OSError as exc:
        _fail("config_or_auth_failed", f"could not stat config: {exc}", EXIT_CONFIG)
    if mode not in (0o600, 0o400):
        _fail("config_or_auth_failed", f"config must be mode 0600 (is {oct(mode)})", EXIT_CONFIG)
    cfg: dict[str, str] = {}
    try:
        text = CONFIG_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        _fail("config_or_auth_failed", f"config unreadable: {exc}", EXIT_CONFIG)
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            _fail("config_or_auth_failed", "malformed config line", EXIT_CONFIG)
        k, v = line.split("=", 1)
        if k not in _ALLOWED_CONFIG_KEYS:
            _fail("config_or_auth_failed", f"unknown config key: {k}", EXIT_CONFIG)
        cfg[k] = v
    return cfg


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--project-path", required=True)
    parser.add_argument("--slug", default=None)
    parser.add_argument("--tool", default=None)
    parser.add_argument("--project", default=None)
    parser.add_argument("--visibility", default=None)
    parser.add_argument("--local-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--confirm-public", action="store_true")
    try:
        return parser.parse_args(argv)
    except SystemExit:
        _fail("invalid_input", "invalid migration arguments", EXIT_USAGE)
        raise AssertionError("unreachable")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _utc_ts_from_mtime(path: Path) -> str:
    dt = datetime.datetime.fromtimestamp(path.stat().st_mtime, tz=datetime.timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _inspect_bundle_head(bundle_path: Path) -> tuple[int, str] | None:
    res = _run([_py_exec(), str(HISTORY_HELPER), "inspect", str(bundle_path)], timeout=60)
    if res.returncode != 0:
        return None
    ver = 0
    for line in res.stdout.splitlines():
        if line.startswith("version: "):
            raw = line[len("version: "):].strip()
            if raw.isdigit():
                ver = int(raw)
    if ver < 1:
        return None
    with tempfile.TemporaryDirectory(prefix="mig-head-") as tmp:
        out = Path(tmp) / "head.html"
        ex = _run([_py_exec(), str(HISTORY_HELPER), "extract", str(bundle_path), "latest", str(out)], timeout=60)
        if ex.returncode != 0 or not out.is_file():
            return ver, ""
        return ver, _sha256_file(out)


def _discover_targets(
    project: Path,
    *,
    namespace_filter: str | None,
    visibility_filter: str | None,
    slug_filter: str | None,
    include_remote: bool = False,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    docs = project / "docs"
    artifacts_root = docs / "artifacts"
    for p in (docs, artifacts_root):
        if p.is_symlink():
            _fail("unsafe_archive_path", f"local archive path must not be a symlink: {p}", EXIT_USAGE)
        if p.exists() and not p.is_dir():
            _fail("unsafe_archive_path", f"local archive path is not a directory: {p}", EXIT_USAGE)
    if not artifacts_root.is_dir():
        return [], []

    namespaces = [namespace_filter] if namespace_filter else sorted(
        d.name for d in artifacts_root.iterdir()
        if d.is_dir() and not d.is_symlink() and SLUG_RE.fullmatch(d.name)
    )
    visibilities = [visibility_filter] if visibility_filter else ["private", "public"]

    candidates: list[dict[str, object]] = []
    skipped: list[dict[str, object]] = []

    for ns in namespaces:
        ns_dir = artifacts_root / ns
        if ns_dir.is_symlink() or not ns_dir.is_dir():
            continue
        for vis in visibilities:
            vis_dir = ns_dir / vis
            if vis_dir.is_symlink() or not vis_dir.is_dir():
                continue
            slugs = [slug_filter] if slug_filter else sorted(
                d.name for d in vis_dir.iterdir()
                if d.is_dir() and not d.is_symlink() and SLUG_RE.fullmatch(d.name)
            )
            for slug in slugs:
                slug_dir = vis_dir / slug
                if slug_dir.is_symlink() or not slug_dir.is_dir():
                    continue
                snaps: list[tuple[int, str, Path]] = []
                for child in sorted(slug_dir.iterdir()):
                    if child.is_symlink() or not child.is_file():
                        continue
                    match = SNAPSHOT_RE.fullmatch(child.name)
                    if match and match.group(1) == slug:
                        snaps.append((int(match.group(2)), match.group(3), child))
                snaps.sort(key=lambda item: (item[0], item[1]))
                has_local_state = (
                    ((slug_dir / "history.bundle").is_file() and not (slug_dir / "history.bundle").is_symlink())
                    or ((slug_dir / "index.html").is_file() and not (slug_dir / "index.html").is_symlink())
                )
                if snaps or (include_remote and has_local_state):
                    candidates.append({
                        "namespace": ns,
                        "visibility": vis,
                        "slug": slug,
                        "slug_dir": slug_dir,
                        "local_snapshots": snaps,
                    })
                elif slug_filter:
                    skipped.append({
                        "namespace": ns,
                        "visibility": vis,
                        "slug": slug,
                        "status": "skipped",
                        "reason": "no_legacy_snapshots",
                    })
    return candidates, skipped


class _RemoteTransport:
    """Thin wrapper over s3_helper.py, sftp_helper.py, or OpenSSH sftp."""

    def __init__(self, cfg: dict[str, str], cleanup_files: list[Path]) -> None:
        self.cfg = cfg
        self.driver = cfg.get("STORAGE_DRIVER") or "sftp"
        self.profile_v2 = cfg.get("PROFILE_VERSION") == "2"
        self.public_base_url = cfg.get("PUBLIC_BASE_URL", "").rstrip("/")
        self.remote_dir = cfg.get("REMOTE_DIR", "").rstrip("/")
        self.use_py = self.driver == "sftp" and bool(cfg.get("SFTP_PASS"))
        self.cleanup_files = cleanup_files
        self.ssh_opts: list[str] = []
        self.dest = ""
        if self.driver == "sftp" and not self.use_py:
            host = cfg.get("SFTP_HOST", "")
            user = cfg.get("SFTP_USER", "")
            port = cfg.get("SFTP_PORT", "22")
            kh = os.path.expanduser(cfg.get("KNOWN_HOSTS") or "~/.config/artifact-sftp/known_hosts")
            if not host or not user or not self.remote_dir:
                _fail("config_or_auth_failed", "missing required SFTP config keys", EXIT_CONFIG)
            if not Path(kh).is_file():
                _fail("config_or_auth_failed", f"pinned known_hosts missing: {kh}", EXIT_CONFIG)
            self.ssh_opts = [
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={kh}",
                "-P", port,
            ]
            if cfg.get("SSH_KEY"):
                self.ssh_opts.extend(["-i", cfg["SSH_KEY"]])
            elif cfg.get("OP_KEY_REF"):
                op_bin = shutil.which("op") or shutil.which("op.exe")
                if not op_bin:
                    _fail("config_or_auth_failed", "no SSH_KEY and no op/op.exe found", EXIT_CONFIG)
                key_res = _run([op_bin, "read", cfg["OP_KEY_REF"]], timeout=30)
                if key_res.returncode != 0 or not key_res.stdout.strip():
                    _fail("config_or_auth_failed", "op read failed for OP_KEY_REF", EXIT_CONFIG)
                fd, key_path = tempfile.mkstemp(prefix=".mig-key-")
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(key_res.stdout.replace("\r", ""))
                os.chmod(key_path, 0o600)
                self.cleanup_files.append(Path(key_path))
                self.ssh_opts.extend(["-i", key_path])
            self.dest = f"{user}@{host}"
        elif self.driver == "s3":
            for k in ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
                if not cfg.get(k):
                    _fail("config_or_auth_failed", f"missing required S3 config key: {k}", EXIT_CONFIG)
        elif self.use_py:
            for k in ("SFTP_HOST", "SFTP_USER", "REMOTE_DIR"):
                if not cfg.get(k):
                    _fail("config_or_auth_failed", f"missing required SFTP config key: {k}", EXIT_CONFIG)

    def _sftp_batch(self, content: str, *, timeout: int = 90) -> subprocess.CompletedProcess[str]:
        fd, batch_path = tempfile.mkstemp(prefix=".mig-batch-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            return _run(["sftp", "-q", *self.ssh_opts, "-b", batch_path, self.dest], timeout=timeout)
        finally:
            Path(batch_path).unlink(missing_ok=True)

    def _sftp_root_alive(self) -> bool:
        return self._sftp_batch(f'-ls "{self.remote_dir}"\n', timeout=45).returncode == 0

    def rpath(self, ns: str, vis: str, slug: str) -> str:
        return f"{ns}/{vis}/{slug}" if self.driver == "s3" else f"{self.remote_dir}/{ns}/{vis}/{slug}"

    def history_key(self, ns: str, vis: str, slug: str) -> str:
        return f"_history/{ns}/{vis}/{slug}.bundle" if self.driver == "s3" else f"{self.remote_dir}/_history/{ns}/{vis}/{slug}.bundle"

    def get_bundle(self, ns: str, vis: str, slug: str, dest: Path) -> tuple[str, str]:
        """Return (status, etag_or_reason): status in {'present', 'absent', 'error'}."""
        hkey = self.history_key(ns, vis, slug)
        if self.driver == "s3":
            res = _run([_py_exec(), str(S3_HELPER), "get_bundle", hkey, str(dest)], timeout=90)
            if res.returncode == 0:
                etag = ""
                for line in res.stdout.splitlines():
                    if line.startswith("etag:"):
                        etag = line[len("etag:"):].strip()
                        break
                if not etag:
                    return "error", "remote history bundle returned no ETag"
                return "present", etag
            if res.returncode == 1:
                return "absent", "*"
            return "error", res.stderr.strip() or f"s3 get_bundle exit {res.returncode}"
        if self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "get", hkey, str(dest)], timeout=90)
            if res.returncode == 0:
                return "present", ""
            if res.returncode == 1:
                return "absent", ""
            return "error", res.stderr.strip() or f"sftp get exit {res.returncode}"
        res = self._sftp_batch(f'get "{hkey}" "{dest}"\n')
        if res.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
            return "present", ""
        if res.returncode in (124, 255):
            return "error", res.stderr.strip() or f"sftp exit {res.returncode}"
        if not self._sftp_root_alive():
            return "error", "remote root unreachable"
        parent = os.path.dirname(hkey)
        ls_res = self._sftp_batch(f'ls -1 "{parent}"\n')
        if ls_res.returncode == 0:
            lines = [ln.strip() for ln in ls_res.stdout.replace("\r", "").splitlines() if ln.strip()]
            if any(ln == f"{slug}.bundle" or ln.endswith(f"/{slug}.bundle") for ln in lines):
                return "error", "remote history bundle exists but could not be downloaded"
            return "absent", ""
        if ls_res.returncode in (124, 255):
            return "error", f"sftp ls exit {ls_res.returncode}"
        return "absent", ""

    def list_remote_snapshots(self, ns: str, vis: str, slug: str) -> tuple[bool, list[str], str]:
        rp = self.rpath(ns, vis, slug)
        if self.driver == "s3":
            res = _run([_py_exec(), str(S3_HELPER), "versions", rp], timeout=90)
            if res.returncode != 0:
                return False, [], res.stderr.strip() or f"s3 versions exit {res.returncode}"
            raw_names = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        elif self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "versions", rp], timeout=90)
            if res.returncode != 0:
                return False, [], res.stderr.strip() or f"sftp versions exit {res.returncode}"
            raw_names = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        else:
            res = self._sftp_batch(f'ls -1 "{rp}"\n')
            if res.returncode == 0:
                raw_names = [os.path.basename(ln.strip()) for ln in res.stdout.replace("\r", "").splitlines() if ln.strip()]
            elif res.returncode in (124, 255):
                return False, [], f"sftp versions exit {res.returncode}"
            elif self._sftp_root_alive():
                raw_names = []
            else:
                return False, [], "remote root unreachable"
        snaps: list[str] = []
        for name in raw_names:
            match = SNAPSHOT_RE.fullmatch(name)
            if match and match.group(1) == slug:
                snaps.append(name)
        return True, sorted(snaps), ""

    def download_snapshot(self, ns: str, vis: str, slug: str, filename: str, dest: Path) -> tuple[bool, str]:
        rfile = f"{self.rpath(ns, vis, slug)}/{filename}"
        if self.driver == "s3":
            res = _run([_py_exec(), str(S3_HELPER), "get", rfile, str(dest)], timeout=90)
        elif self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "get", rfile, str(dest)], timeout=90)
        else:
            res = self._sftp_batch(f'get "{rfile}" "{dest}"\n')
        if res.returncode != 0 or not dest.is_file():
            return False, res.stderr.strip() or f"download exit {res.returncode}"
        return True, ""

    def upload_bundle(
        self,
        ns: str,
        vis: str,
        slug: str,
        bundle_path: Path,
        etag_cond: str,
        *,
        remote_exists: bool = False,
    ) -> tuple[int, str]:
        hkey = self.history_key(ns, vis, slug)
        if self.driver == "s3":
            res = _run([_py_exec(), str(S3_HELPER), "put_bundle", str(bundle_path), hkey, etag_cond], timeout=120)
            if res.returncode == 5:
                return 5, f"concurrent publish conflict on {hkey}"
            if res.returncode != 0:
                return 4, res.stderr.strip() or f"s3 put_bundle exit {res.returncode}"
            return 0, ""
        if self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "upload_file", str(bundle_path), hkey], timeout=120)
            if res.returncode != 0:
                return 4, res.stderr.strip() or f"sftp upload_file exit {res.returncode}"
            return 0, ""
        parent = os.path.dirname(hkey)
        tag = f"{os.getpid()}.{secrets.token_hex(4)}"
        tmp_remote = f"{hkey}.tmp.{tag}"
        bak_remote = f"{hkey}.bak.{tag}"
        stage_batch = (
            f'-mkdir {self.remote_dir}/_history\n'
            f'-mkdir {self.remote_dir}/_history/{ns}\n'
            f'-mkdir {parent}\n'
            f'put "{bundle_path}" "{tmp_remote}"\n'
            f'-chmod 600 "{tmp_remote}"\n'
        )
        res = self._sftp_batch(stage_batch, timeout=120)
        if res.returncode != 0:
            self._sftp_batch(f'-rm "{tmp_remote}"\n', timeout=30)
            return 4, res.stderr.strip() or f"sftp bundle stage exit {res.returncode}"
        if not remote_exists:
            ren = self._sftp_batch(f'rename "{tmp_remote}" "{hkey}"\n', timeout=60)
            if ren.returncode != 0:
                self._sftp_batch(f'-rm "{tmp_remote}"\n', timeout=30)
                return 4, ren.stderr.strip() or f"sftp bundle install exit {ren.returncode}"
            return 0, ""
        # Safe backup-and-swap: never remove prior hkey before tmp is installed.
        bak_res = self._sftp_batch(f'rename "{hkey}" "{bak_remote}"\n', timeout=60)
        if bak_res.returncode != 0:
            self._sftp_batch(f'-rm "{tmp_remote}"\n', timeout=30)
            return 4, bak_res.stderr.strip() or f"sftp bundle backup failed for {hkey}"
        ren = self._sftp_batch(f'rename "{tmp_remote}" "{hkey}"\n', timeout=60)
        if ren.returncode != 0:
            self._sftp_batch(f'rename "{bak_remote}" "{hkey}"\n-rm "{tmp_remote}"\n', timeout=60)
            return 4, ren.stderr.strip() or f"sftp bundle swap failed (original restored) for {hkey}"
        chk = self._sftp_batch(f'ls -1 "{hkey}"\n', timeout=30)
        if chk.returncode != 0:
            self._sftp_batch(f'rename "{hkey}" "{tmp_remote}"\nrename "{bak_remote}" "{hkey}"\n-rm "{tmp_remote}"\n', timeout=60)
            return 4, chk.stderr.strip() or f"sftp bundle verify failed (original restored) for {hkey}"
        self._sftp_batch(f'-rm "{bak_remote}"\n', timeout=30)
        return 0, ""

    def probe_history_preflight(self, ns: str, vis: str, slug: str) -> tuple[bool, str, str]:
        """Prove /_history/ is blocked or Access-gated before uploading private bundle bytes."""
        if vis != "private":
            return True, "", ""
        if not self.public_base_url:
            return False, "history_preflight_inconclusive", "PUBLIC_BASE_URL missing for private history preflight"
        url = f"{self.public_base_url}/_history/{ns}/{vis}/{slug}.bundle?cb={os.getpid()}"
        fd, hdr_path = tempfile.mkstemp(prefix=".mig-hdr-")
        os.close(fd)
        try:
            res = _run(
                ["curl", "-q", "-sS", "-o", os.devnull, "-D", hdr_path, "-w", "%{http_code}", "--max-time", "20", url],
                timeout=25,
            )
            status = res.stdout.strip()
            headers_txt = Path(hdr_path).read_text(encoding="utf-8", errors="replace")
        finally:
            Path(hdr_path).unlink(missing_ok=True)
        if status in ("401", "403"):
            return True, "", ""
        if status in ("301", "302", "303", "307", "308"):
            if _is_cf_access_redirect(headers_txt, url):
                return True, "", ""
        if status == "200":
            return (
                False,
                "history_exposed",
                "CRITICAL_SECURITY_FAILURE: /_history/ is anonymously readable (HTTP 200) — block /_history/* before migrating",
            )
        return (
            False,
            "history_preflight_inconclusive",
            f"could not prove /_history/{ns}/{vis}/ is blocked or Access-gated (HTTP {status or 'none'}, curl exit {res.returncode})",
        )

    def _ssh_list_dir(self, remote_dir: str) -> tuple[bool, list[str], str]:
        res = self._sftp_batch(f'ls -1 "{remote_dir}"\n', timeout=30)
        if res.returncode != 0:
            return False, [], res.stderr.strip()
        entries: list[str] = []
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line or line.startswith("sftp>") or line.startswith("ls "):
                continue
            name = os.path.basename(line.rstrip("/"))
            if name and name not in (".", ".."):
                entries.append(name)
        return True, sorted(set(entries)), ""

    def acquire_lock(self, ns: str, vis: str, slug: str) -> tuple[bool, str, int, str]:
        if self.driver == "s3":
            return True, "", 0, ""
        lock_dir = f"{os.path.dirname(self.history_key(ns, vis, slug))}/{slug}.lock"
        token = f"{os.getpid()}.{secrets.token_hex(6)}"
        if self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "acquire_lock", lock_dir, token], timeout=30)
            if res.returncode == 0:
                out_epoch = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
                renewed = int(out_epoch) if out_epoch.isdigit() else int(time.time())
                return True, token, renewed, ""
            return False, "", 0, res.stderr.strip() or f"concurrent lock held on {lock_dir}"
        parent = os.path.dirname(lock_dir)
        stage_dir = f"{lock_dir}.stage.{token}"
        owner_name = f"owner.{token}"
        stage_owner = f"{stage_dir}/{owner_name}"
        now = int(time.time())

        def _cleanup_stage() -> None:
            self._sftp_batch(f'-rm "{stage_owner}"\n-rmdir "{stage_dir}"\n', timeout=30)

        fd, owner_file = tempfile.mkstemp(prefix=".mig-owner-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(f"{now:010d}:{token}\n")
            stage_batch = (
                f'-mkdir {self.remote_dir}/_history\n'
                f'-mkdir {self.remote_dir}/_history/{ns}\n'
                f'-mkdir {parent}\n'
                f'mkdir "{stage_dir}"\n'
                f'put "{owner_file}" "{stage_owner}"\n'
                f'-chmod 600 "{stage_owner}"\n'
            )
            st_res = self._sftp_batch(stage_batch, timeout=30)
            if st_res.returncode != 0:
                _cleanup_stage()
                return False, "", 0, st_res.stderr.strip() or f"could not stage lock for {lock_dir}"
        finally:
            Path(owner_file).unlink(missing_ok=True)

        ren = self._sftp_batch(f'rename "{stage_dir}" "{lock_dir}"\n', timeout=30)
        if ren.returncode == 0:
            return True, token, now, ""

        # Check whether lock_dir exists and all entries are stale (> LOCK_STALE_SECS) or empty.
        ok_ls, entries, ls_err = self._ssh_list_dir(lock_dir)
        if not ok_ls:
            # Lock may have just disappeared; retry atomic rename once.
            ren2 = self._sftp_batch(f'rename "{stage_dir}" "{lock_dir}"\n', timeout=30)
            if ren2.returncode == 0:
                return True, token, now, ""
            _cleanup_stage()
            return False, "", 0, ls_err or ren.stderr.strip() or f"concurrent lock held on {lock_dir}"

        now_check = int(time.time())
        if entries:
            stale_entries: list[str] = []
            with tempfile.TemporaryDirectory(prefix=".mig-stale-") as td:
                for entry in entries:
                    if not (LOCK_OWNER_RE.fullmatch(entry) or entry == "nonce"):
                        _cleanup_stage()
                        return False, "", 0, f"concurrent lock held (unknown entry) on {lock_dir}"
                    lf = Path(td) / entry
                    if self._sftp_batch(f'get "{lock_dir}/{entry}" "{lf}"\n', timeout=30).returncode != 0 or not lf.is_file():
                        continue
                    raw = lf.read_text(encoding="utf-8", errors="replace").strip()
                    head = raw.split(":", 1)[0]
                    if not head.isdigit() or (now_check - int(head)) <= LOCK_STALE_SECS:
                        _cleanup_stage()
                        return False, "", 0, f"concurrent lock held on {lock_dir}"
                    stale_entries.append(entry)
            removed_any = False
            for entry in stale_entries:
                if self._sftp_batch(f'rm "{lock_dir}/{entry}"\n', timeout=30).returncode == 0:
                    removed_any = True
            if not removed_any:
                _cleanup_stage()
                return False, "", 0, f"concurrent lock held on {lock_dir}"

        if self._sftp_batch(f'rmdir "{lock_dir}"\n', timeout=30).returncode != 0:
            _cleanup_stage()
            return False, "", 0, f"concurrent lock held on {lock_dir}"
        ren3 = self._sftp_batch(f'rename "{stage_dir}" "{lock_dir}"\n', timeout=30)
        if ren3.returncode == 0:
            return True, token, now, ""
        _cleanup_stage()
        return False, "", 0, ren3.stderr.strip() or f"concurrent lock held on {lock_dir}"

    def renew_lock(self, ns: str, vis: str, slug: str, token: str, last_renew: int) -> tuple[bool, int, str]:
        if self.driver == "s3" or not token:
            return True, last_renew, ""
        lock_dir = f"{os.path.dirname(self.history_key(ns, vis, slug))}/{slug}.lock"
        if self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "renew_lock", lock_dir, token, str(last_renew)], timeout=30)
            if res.returncode == 0:
                out_epoch = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
                renewed = int(out_epoch) if out_epoch.isdigit() else int(time.time())
                return True, renewed, ""
            return False, last_renew, res.stderr.strip() or f"lock lost on {lock_dir}"
        now = int(time.time())
        max_age = LOCK_STALE_SECS - LOCK_RENEW_MARGIN_SECS
        if last_renew and (now - last_renew) >= max_age:
            return False, last_renew, f"lock lease expired locally before renewal on {lock_dir}"
        owner_name = f"owner.{token}"
        owner_path = f"{lock_dir}/{owner_name}"
        ok_ls, entries, _ = self._ssh_list_dir(lock_dir)
        if not ok_ls or entries != [owner_name]:
            return False, last_renew, f"lock lost on {lock_dir}"
        with tempfile.TemporaryDirectory(prefix=".mig-ren-") as td:
            nf = Path(td) / owner_name
            if self._sftp_batch(f'get "{owner_path}" "{nf}"\n', timeout=30).returncode != 0 or not nf.is_file():
                return False, last_renew, f"lock lost on {lock_dir}"
            head = nf.read_text(encoding="utf-8", errors="replace").strip().split(":", 1)[0]
            if not head.isdigit() or (now - int(head)) >= max_age:
                return False, last_renew, f"lock lease expired before renewal on {lock_dir}"
            upd = Path(td) / "update"
            upd.write_text(f"{now:010d}:{token}\n", encoding="utf-8")
            # ls -1 aborts batch before put if owner file was removed just before execution.
            put_res = self._sftp_batch(f'ls -1 "{owner_path}"\nput "{upd}" "{owner_path}"\n', timeout=30)
            if put_res.returncode != 0:
                return False, last_renew, f"lock lost during renewal on {lock_dir}"
        ok_post, post_entries, _ = self._ssh_list_dir(lock_dir)
        if not ok_post or post_entries != [owner_name]:
            self._sftp_batch(f'-rm "{owner_path}"\n', timeout=30)
            return False, last_renew, f"lock lost (replaced during renewal) on {lock_dir}"
        return True, now, ""

    def release_lock(self, ns: str, vis: str, slug: str, token: str) -> None:
        if self.driver == "s3" or not token:
            return
        lock_dir = f"{os.path.dirname(self.history_key(ns, vis, slug))}/{slug}.lock"
        if self.use_py:
            _run([_py_exec(), str(SFTP_HELPER), "release_lock", lock_dir, token], timeout=30)
            return
        self._sftp_batch(f'-rm "{lock_dir}/owner.{token}"\n-rmdir "{lock_dir}"\n', timeout=30)

    def delete_snapshot(self, ns: str, vis: str, slug: str, filename: str) -> tuple[bool, str]:
        match = SNAPSHOT_RE.fullmatch(filename)
        if not match or match.group(1) != slug:
            return False, f"refusing to delete non-snapshot filename: {filename}"
        rfile = f"{self.rpath(ns, vis, slug)}/{filename}"
        if self.driver == "s3":
            res = _run([_py_exec(), str(S3_HELPER), "delete_key", rfile], timeout=90)
        elif self.use_py:
            res = _run([_py_exec(), str(SFTP_HELPER), "delete_file", rfile], timeout=90)
        else:
            res = self._sftp_batch(f'rm "{rfile}"\n', timeout=90)
        if res.returncode != 0:
            return False, res.stderr.strip() or f"delete exit {res.returncode}"
        return True, ""


def _migrate_one(
    target: dict[str, object],
    *,
    transport: _RemoteTransport | None,
    dry_run: bool,
) -> dict[str, object]:
    ns = str(target["namespace"])
    vis = str(target["visibility"])
    slug = str(target["slug"])
    slug_dir: Path = target["slug_dir"]  # type: ignore[assignment]
    local_snaps: list[tuple[int, str, Path]] = target["local_snapshots"]  # type: ignore[assignment]

    local_bundle = slug_dir / "history.bundle"
    index_file = slug_dir / "index.html"
    local_bundle_exists = local_bundle.is_file() and not local_bundle.is_symlink()
    if local_bundle.is_symlink():
        return {"namespace": ns, "visibility": vis, "slug": slug, "status": "failed", "error": "symlinked history.bundle"}

    bytes_before_local = sum(p.stat().st_size for _, _, p in local_snaps) + (
        local_bundle.stat().st_size if local_bundle_exists else 0
    )

    if dry_run:
        seen_dry: dict[int, str] = {}
        for ver, _ts, path in local_snaps:
            digest = _sha256_file(path)
            if ver in seen_dry and seen_dry[ver] != digest:
                return {
                    "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                    "error_code": "version_conflict",
                    "error": f"conflicting local snapshots for v{ver}: {path.name}",
                }
            seen_dry[ver] = digest
        remote_count: int | None = None
        if transport is not None:
            ok_ls, rem_snaps, _ = transport.list_remote_snapshots(ns, vis, slug)
            if ok_ls:
                remote_count = len(rem_snaps)
        if not local_snaps and (remote_count in (None, 0)) and not local_bundle_exists:
            return {
                "namespace": ns, "visibility": vis, "slug": slug,
                "status": "skipped", "reason": "no_legacy_snapshots",
            }
        versions = sorted(seen_dry.keys())
        return {
            "namespace": ns,
            "visibility": vis,
            "slug": slug,
            "status": "would_migrate",
            "versions_imported": versions,
            "legacy_local_count": len(local_snaps),
            "legacy_remote_count": remote_count,
            "bytes_before_local": bytes_before_local,
            "bytes_after_local": None,
            "bytes_saved_local": None,
            "note": "dry-run checks local snapshot conflicts only; remote snapshot/bundle conflicts are verified on apply",
        }

    lock_token = ""
    last_renew = 0
    if transport is not None:
        if vis == "private":
            ok_pre, pre_code, pre_err = transport.probe_history_preflight(ns, vis, slug)
            if not ok_pre:
                return {
                    "namespace": ns, "visibility": vis, "slug": slug,
                    "status": "failed", "error_code": pre_code, "error": pre_err,
                }
        ok_lk, lock_token, last_renew, lk_err = transport.acquire_lock(ns, vis, slug)
        if not ok_lk:
            return {
                "namespace": ns, "visibility": vis, "slug": slug,
                "status": "failed", "error_code": "bundle_conflict", "error": lk_err,
            }

    try:
      with tempfile.TemporaryDirectory(prefix="mig-work-") as work_str:
        work = Path(work_str)
        etag_cond = "*"
        remote_bundle_present = False
        seed_bundles: list[Path] = []
        remote_snaps: list[str] = []

        if transport is not None:
            rem_bundle_tmp = work / "remote.bundle"
            b_status, b_info = transport.get_bundle(ns, vis, slug, rem_bundle_tmp)
            if b_status == "error":
                return {"namespace": ns, "visibility": vis, "slug": slug, "status": "failed", "error_code": "remote_operation_failed", "error": b_info}
            if b_status == "present":
                remote_bundle_present = True
                seed_bundles.append(rem_bundle_tmp)
                etag_cond = b_info or "*"

            ok_ls, remote_snaps, ls_err = transport.list_remote_snapshots(ns, vis, slug)
            if not ok_ls:
                return {"namespace": ns, "visibility": vis, "slug": slug, "status": "failed", "error_code": "remote_operation_failed", "error": ls_err}
        if local_bundle_exists:
            seed_bundles.append(local_bundle)

        if not local_snaps and not remote_snaps and not (local_bundle_exists and transport is not None and not remote_bundle_present):
            return {
                "namespace": ns, "visibility": vis, "slug": slug,
                "status": "skipped", "reason": "no_legacy_snapshots",
            }

        # Map version -> (ts, Path, sha256) starting from local snapshots; fail closed on divergent duplicates.
        entries_by_ver: dict[int, tuple[str, Path, str]] = {}
        for ver, ts, path in local_snaps:
            digest = _sha256_file(path)
            existing = entries_by_ver.get(ver)
            if existing is not None:
                if existing[2] != digest:
                    return {
                        "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                        "error_code": "version_conflict",
                        "error": f"conflicting local snapshots for v{ver}: {existing[1].name} vs {path.name}",
                    }
                if ts < existing[0]:
                    entries_by_ver[ver] = (ts, path, digest)
            else:
                entries_by_ver[ver] = (ts, path, digest)

        # Always fetch every remote snapshot so same-version conflicts cannot be silently dropped before deletion.
        if transport is not None:
            for rname in remote_snaps:
                if time.time() - last_renew >= LOCK_RENEW_INTERVAL_SECS:
                    ok_rn, last_renew, rn_err = transport.renew_lock(ns, vis, slug, lock_token, last_renew)
                    if not ok_rn:
                        return {
                            "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                            "error_code": "lock_lost", "error": rn_err,
                        }
                match = SNAPSHOT_RE.fullmatch(rname)
                if not match:
                    continue
                rver = int(match.group(2))
                rts = match.group(3)
                dl_path = work / rname
                ok_dl, dl_err = transport.download_snapshot(ns, vis, slug, rname, dl_path)
                if not ok_dl:
                    return {"namespace": ns, "visibility": vis, "slug": slug, "status": "failed", "error_code": "remote_operation_failed", "error": f"could not download remote snapshot {rname}: {dl_err}"}
                rdigest = _sha256_file(dl_path)
                existing = entries_by_ver.get(rver)
                if existing is not None:
                    if existing[2] != rdigest:
                        return {
                            "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                            "error_code": "version_conflict",
                            "error": f"conflicting snapshot bytes for v{rver}: {existing[1].name} vs remote {rname}",
                        }
                    if rts < existing[0]:
                        entries_by_ver[rver] = (rts, dl_path, rdigest)
                else:
                    entries_by_ver[rver] = (rts, dl_path, rdigest)

        # Check local index.html: if bytes differ from highest snapshot and all existing bundle HEADs, append as v(max+1).
        if index_file.is_file() and not index_file.is_symlink():
            idx_hash = _sha256_file(index_file)
            max_ver = max(entries_by_ver.keys(), default=0)
            snap_top_hash = entries_by_ver[max_ver][2] if max_ver in entries_by_ver else ""
            head_hashes: set[str] = set()
            for sb in seed_bundles:
                info = _inspect_bundle_head(sb)
                if info is not None:
                    max_ver = max(max_ver, info[0])
                    if info[1]:
                        head_hashes.add(info[1])
            if (entries_by_ver or seed_bundles) and idx_hash != snap_top_hash and idx_hash not in head_hashes:
                entries_by_ver[max_ver + 1] = (_utc_ts_from_mtime(index_file), index_file, idx_hash)

        manifest = [
            {"version": ver, "timestamp": ts, "path": str(path)}
            for ver, (ts, path, _digest) in sorted(entries_by_ver.items())
        ]
        manifest_path = work / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        stage_dir = Path(tempfile.mkdtemp(prefix=".migrate-stage.", dir=str(slug_dir)))
        try:
            staged_bundle = stage_dir / "history.bundle"
            cmd = [_py_exec(), str(HISTORY_HELPER), "import-series", str(manifest_path), str(staged_bundle)]
            cmd.extend(str(sb) for sb in seed_bundles)
            imp = _run(cmd, timeout=120)
            if imp.returncode != 0:
                err_txt = imp.stderr.strip() or f"import-series exit {imp.returncode}"
                err_code = "version_conflict" if "conflicting " in err_txt.lower() else "bundle_build_failed"
                return {
                    "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                    "error_code": err_code,
                    "error": err_txt,
                }
            summary = json.loads(imp.stdout)
            bundle_size = int(summary["size"])
            if bundle_size > MAX_BUNDLE_BYTES:
                return {
                    "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                    "error_code": "oversized_bundle",
                    "error": f"bundle exceeds {MAX_BUNDLE_BYTES} byte limit",
                }

            # Step 1: Upload remote bundle FIRST (conflict aborts before touching local or remote snapshots).
            if transport is not None:
                ok_rn, last_renew, rn_err = transport.renew_lock(ns, vis, slug, lock_token, last_renew)
                if not ok_rn:
                    return {
                        "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                        "error_code": "lock_lost", "error": rn_err,
                    }
                up_rc, up_err = transport.upload_bundle(
                    ns, vis, slug, staged_bundle, etag_cond, remote_exists=remote_bundle_present
                )
                if up_rc != 0:
                    return {
                        "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                        "error_code": "bundle_conflict" if up_rc == 5 else "remote_operation_failed",
                        "error": up_err,
                    }

            # Step 2: Atomically install local history.bundle.
            os.replace(staged_bundle, local_bundle)
            os.chmod(local_bundle, 0o600)
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

        # Step 3: Delete remote legacy snapshots ONLY (never index.html).
        remote_removed = 0
        if transport is not None:
            ok_rn, last_renew, rn_err = transport.renew_lock(ns, vis, slug, lock_token, last_renew)
            if not ok_rn:
                return {
                    "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                    "error_code": "lock_lost", "error": rn_err,
                    "legacy_remote_removed": 0, "legacy_local_removed": 0,
                }
            for rname in remote_snaps:
                if time.time() - last_renew >= LOCK_RENEW_INTERVAL_SECS:
                    ok_rn, last_renew, rn_err = transport.renew_lock(ns, vis, slug, lock_token, last_renew)
                    if not ok_rn:
                        return {
                            "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                            "error_code": "lock_lost", "error": rn_err,
                            "legacy_remote_removed": remote_removed, "legacy_local_removed": 0,
                        }
                ok_del, del_err = transport.delete_snapshot(ns, vis, slug, rname)
                if not ok_del:
                    return {
                        "namespace": ns, "visibility": vis, "slug": slug, "status": "failed",
                        "error_code": "remote_operation_failed",
                        "error": f"remote bundle installed, but failed deleting legacy snapshot {rname}: {del_err}",
                        "legacy_remote_removed": remote_removed,
                        "legacy_local_removed": 0,
                    }
                remote_removed += 1

        # Step 4: Delete local legacy snapshots ONLY (never index.html or history.bundle).
        local_removed = 0
        for _, _, snap_path in local_snaps:
            if snap_path.is_file() and not snap_path.is_symlink() and SNAPSHOT_RE.fullmatch(snap_path.name):
                snap_path.unlink()
                local_removed += 1

        return {
            "namespace": ns,
            "visibility": vis,
            "slug": slug,
            "status": "migrated",
            "versions_imported": summary["versions"],
            "latest_version": summary["latest_version"],
            "bundle_size": bundle_size,
            "legacy_local_removed": local_removed,
            "legacy_remote_removed": remote_removed,
            "bytes_before_local": bytes_before_local,
            "bytes_after_local": bundle_size,
            "bytes_saved_local": bytes_before_local - bundle_size,
        }
    finally:
        if transport is not None and lock_token:
            transport.release_lock(ns, vis, slug, lock_token)


def main() -> None:
    require_mcp_call()
    args = _parse_args(sys.argv[1:])

    if not shutil.which("git"):
        _fail("git_missing", "git CLI is required for artifact history bundles — install git and retry", EXIT_CONFIG)

    project = Path(args.project_path)
    if not project.is_absolute() or project.is_symlink() or not project.is_dir():
        _fail("invalid_project_path", "project_path must be an existing non-symlink absolute directory", EXIT_USAGE)
    project = project.resolve()

    if args.slug is not None and not SLUG_RE.fullmatch(args.slug):
        _fail("invalid_slug", f"invalid slug: {args.slug}", EXIT_USAGE)
    if args.tool is not None and args.tool not in TOOLS:
        _fail("invalid_tool", f"invalid tool: {args.tool}", EXIT_USAGE)
    if args.project is not None and not SLUG_RE.fullmatch(args.project):
        _fail("invalid_project", f"invalid project: {args.project}", EXIT_USAGE)
    if args.visibility is not None and args.visibility not in VISIBILITIES:
        _fail("invalid_visibility", f"invalid visibility: {args.visibility}", EXIT_USAGE)

    ns_filter: str | None = args.project or args.tool
    candidates, skipped = _discover_targets(
        project,
        namespace_filter=ns_filter,
        visibility_filter=args.visibility,
        slug_filter=args.slug,
        include_remote=not bool(args.local_only),
    )

    if not candidates:
        _emit({
            "ok": True,
            "status": "nothing_to_migrate",
            "dry_run": bool(args.dry_run),
            "include_remote": not bool(args.local_only),
            "migrated_count": 0,
            "failed_count": 0,
            "skipped_count": len(skipped),
            "items": skipped,
        }, EXIT_OK)

    if not args.local_only and not args.dry_run and not args.confirm_public:
        public_hits = [f"{c['namespace']}/public/{c['slug']}" for c in candidates if c["visibility"] == "public"]
        if public_hits:
            _fail(
                "public_confirmation_required",
                f"public artifact(s) matched ({', '.join(public_hits)}); pass confirm_public=true to migrate remotely",
                EXIT_USAGE,
            )

    cleanup_files: list[Path] = []
    transport: _RemoteTransport | None = None
    try:
        if not args.local_only:
            cfg = _load_config()
            profile_v2 = cfg.get("PROFILE_VERSION") == "2"
            if cfg.get("PROFILE_VERSION") not in (None, "", "2"):
                _fail("config_or_auth_failed", "unsupported PROFILE_VERSION", EXIT_CONFIG)
            for c in candidates:
                ns = str(c["namespace"])
                if profile_v2 and ns in TOOLS:
                    _fail("invalid_project", f"legacy tool root '{ns}' cannot be migrated under PROFILE_VERSION=2", EXIT_USAGE)
                if not profile_v2 and ns not in TOOLS:
                    _fail("config_or_auth_failed", f"project namespace '{ns}' requires PROFILE_VERSION=2", EXIT_USAGE)
            transport = _RemoteTransport(cfg, cleanup_files)

        results: list[dict[str, object]] = list(skipped)
        migrated_count = 0
        failed_count = 0
        skipped_count = len(skipped)
        for target in candidates:
            item = _migrate_one(target, transport=transport, dry_run=bool(args.dry_run))
            results.append(item)
            if item["status"] in ("migrated", "would_migrate"):
                migrated_count += 1
            elif item["status"] == "failed":
                failed_count += 1
            elif item["status"] == "skipped":
                skipped_count += 1

        overall_status = (
            "dry_run" if args.dry_run and failed_count == 0
            else (
                "partial_failure" if failed_count and migrated_count
                else ("failed" if failed_count else ("nothing_to_migrate" if migrated_count == 0 else "migrated"))
            )
        )
        exit_code = EXIT_OK if failed_count == 0 else EXIT_FAILED
        _emit({
            "ok": failed_count == 0,
            "status": overall_status,
            "dry_run": bool(args.dry_run),
            "include_remote": not bool(args.local_only),
            "migrated_count": migrated_count,
            "failed_count": failed_count,
            "skipped_count": skipped_count,
            "items": results,
        }, exit_code)
    finally:
        for f in cleanup_files:
            f.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        _fail("migrate_failed", str(exc), EXIT_FAILED)
