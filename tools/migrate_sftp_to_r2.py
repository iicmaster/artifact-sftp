#!/usr/bin/env python3
"""Owner-side CLI to migrate artifacts from SFTP to Cloudflare R2 (S3-compatible).

Zero extra dependencies (uses Python stdlib + existing paramiko==5.0.0).
Reuses s3_helper.S3Client, sftp_helper.connect, and history_bundle.op_import_series
directly via importlib — never spoofs ARTIFACT_SFTP_MCP_CALL and never puts secrets in argv.

Safety & zero-data-loss ordering per slug:
  1. Check target R2 existence (skip by default unless --overwrite).
  2. Download live index.html, existing SFTP history bundle (if any), and legacy snapshots.
  3. Compact & SHA-256 round-trip verify one history.bundle (<= 10 MiB).
  4. Upload _history/<dst>/<vis>/<slug>.bundle FIRST with conditional ETag (412/409 aborts).
  5. Upload <dst>/<vis>/<slug>/index.html ONLY (never legacy --<v>--<ts>.html files).
  6. Re-download both R2 objects and verify exact SHA-256 match (unless --no-verify).
  7. Mirror index.html + history.bundle locally if --project-path is provided.
  8. Delete SFTP source ONLY if --delete-source is set AND steps 4–6 all succeeded.

Exit codes:
  0 ok / nothing to migrate | 2 usage/validation error | 3 config/git/auth error | 5 failed
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "artifact-sftp" / "scripts"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
SNAPSHOT_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,62})--([1-9][0-9]*)--([0-9]{8}T[0-9]{6}Z)\.html$")
DEFAULT_NAMESPACES = ("codex", "openclaw", "claude")
RESERVED_V1_PROJECTS = frozenset(DEFAULT_NAMESPACES)
VISIBILITIES = ("private", "public")

MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_BUNDLE_BYTES = 10 * 1024 * 1024

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_FAILED = 5

_ALLOWED_CONFIG_KEYS = frozenset({
    "STORAGE_DRIVER", "SFTP_HOST", "SFTP_USER", "SFTP_PORT", "REMOTE_DIR",
    "PUBLIC_BASE_URL", "DEFAULT_TOOL", "KNOWN_HOSTS", "PROFILE_VERSION",
    "SFTP_PASS", "SSH_KEY", "OP_KEY_REF",
    "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_REGION",
    "CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "DEFAULT_LANG", "DEFAULT_TIMEZONE",
})


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load helper module: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _utc_ts_from_epoch(epoch: float | None) -> str:
    ts = epoch if isinstance(epoch, (int, float)) and epoch > 0 else datetime.datetime.now(datetime.timezone.utc).timestamp()
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    out = text
    for sec in secrets:
        if sec:
            out = out.replace(sec, "<redacted>")
    return out


def _read_config_strict(path_str: str, label: str) -> tuple[Path, dict[str, str]]:
    path = Path(os.path.expanduser(path_str))
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} config not found or is a symlink: {path}")
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as exc:
        raise ValueError(f"could not stat {label} config: {exc}") from exc
    if mode not in (0o600, 0o400):
        raise ValueError(f"{label} config {path} must be mode 0600 (is {oct(mode)})")
    cfg: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"could not read {label} config: {exc}") from exc
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"malformed line in {label} config (expected KEY=value)")
        k, v = line.split("=", 1)
        if k not in _ALLOWED_CONFIG_KEYS:
            raise ValueError(f"unknown key in {label} config: {k}")
        cfg[k] = v
    return path.resolve(), cfg


def _parse_namespace_map(spec: str | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if not spec:
        return mapping
    for part in spec.split(","):
        item = part.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"invalid --namespace-map entry (expected src=dst): {item!r}")
        src, dst = (s.strip() for s in item.split("=", 1))
        if not SLUG_RE.fullmatch(src) or not SLUG_RE.fullmatch(dst):
            raise ValueError(f"invalid namespace slug in --namespace-map: {item!r}")
        mapping[src] = dst
    return mapping


def _resolve_target_ns(
    src_ns: str,
    *,
    target_profile_v2: bool,
    target_project: str | None,
    ns_map: dict[str, str],
) -> str:
    dst = ns_map.get(src_ns) or target_project or src_ns
    if not SLUG_RE.fullmatch(dst):
        raise ValueError(f"invalid target namespace slug: {dst!r}")
    if target_profile_v2 and dst in RESERVED_V1_PROJECTS:
        raise ValueError(
            f"target config has PROFILE_VERSION=2: reserved namespace '{dst}' is forbidden; "
            f"pass --target-project or --namespace-map {src_ns}=<project-id>"
        )
    return dst


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="migrate_sftp_to_r2.py",
        description="Owner-side CLI to migrate artifacts from SFTP to Cloudflare R2 (with Git bundle compaction).",
    )
    parser.add_argument("--source-config", required=True, help="Path to SFTP config file (mode 0600)")
    parser.add_argument("--target-config", required=True, help="Path to S3/R2 config file (mode 0600)")
    parser.add_argument("--target-project", default=None, help="Target project id (required for PROFILE_VERSION=2 unless --namespace-map covers all)")
    parser.add_argument("--namespace-map", default=None, help="Comma-separated src=dst namespace overrides")
    parser.add_argument("--source-namespace", "--tool", dest="source_namespace", default=None, help="Filter to one source namespace")
    parser.add_argument("--visibility", choices=VISIBILITIES, default=None, help="Filter to private or public")
    parser.add_argument("--slug", default=None, help="Migrate only one slug")
    parser.add_argument("--project-path", default=None, help="Optional local project directory to mirror index.html + history.bundle")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing R2 artifacts (uses If-Match when target bundle exists)")
    parser.add_argument("--no-verify", action="store_true", help="Skip post-upload SHA-256 read-back verification from R2")
    parser.add_argument("--delete-source", action="store_true", help="Delete SFTP slug + history bundle after verified R2 upload")
    parser.add_argument("--dry-run", action="store_true", help="Preview migration plan without mutating R2, local files, or SFTP")
    parser.add_argument("--json", action="store_true", help="Emit JSON output instead of table summary")
    return parser.parse_args(argv)


class _SftpSource:
    """Read/delete wrapper for SFTP (Paramiko password auth OR OpenSSH key/1Password)."""

    def __init__(self, cfg: dict[str, str], sftp_mod: Any, cleanup_files: list[Path]) -> None:
        self.cfg = cfg
        self.sftp_mod = sftp_mod
        self.remote_dir = cfg.get("REMOTE_DIR", "").rstrip("/")
        self.base_url = cfg.get("PUBLIC_BASE_URL", "").rstrip("/")
        self.use_py = bool(cfg.get("SFTP_PASS"))
        self.transport = None
        self.sftp = None
        self.ssh_opts: list[str] = []
        self.dest = ""

        for k in ("SFTP_HOST", "SFTP_USER", "REMOTE_DIR"):
            if not cfg.get(k):
                raise RuntimeError(f"missing required source SFTP config key: {k}")

        if self.use_py:
            self.transport, self.sftp = sftp_mod.connect(cfg)
        else:
            host = cfg["SFTP_HOST"]
            user = cfg["SFTP_USER"]
            port = cfg.get("SFTP_PORT", "22")
            kh = os.path.expanduser(cfg.get("KNOWN_HOSTS") or "~/.config/artifact-sftp/known_hosts")
            if not Path(kh).is_file():
                raise RuntimeError(f"pinned known_hosts missing: {kh}")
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
                    raise RuntimeError("no SSH_KEY and no op/op.exe found for source SFTP")
                res = subprocess.run([op_bin, "read", cfg["OP_KEY_REF"]], capture_output=True, text=True, timeout=30, check=False)
                if res.returncode != 0 or not res.stdout.strip():
                    raise RuntimeError("op read failed for source OP_KEY_REF")
                fd, kp = tempfile.mkstemp(prefix=".sftp2r2-key-")
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(res.stdout.replace("\r", ""))
                os.chmod(kp, 0o600)
                cleanup_files.append(Path(kp))
                self.ssh_opts.extend(["-i", kp])
            self.dest = f"{user}@{host}"

    def close(self) -> None:
        if self.transport is not None:
            with contextlib.suppress(Exception):
                self.transport.close()
            self.transport = None
            self.sftp = None

    def _ssh_batch(self, content: str, timeout: int = 90) -> subprocess.CompletedProcess[str]:
        fd, bp = tempfile.mkstemp(prefix=".sftp2r2-batch-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
            return subprocess.run(
                ["sftp", "-q", *self.ssh_opts, "-b", bp, self.dest],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        finally:
            Path(bp).unlink(missing_ok=True)

    def _root_alive(self) -> bool:
        return self._ssh_batch(f'-ls "{self.remote_dir}"\n', timeout=45).returncode == 0

    def list_slugs(self, ns: str, vis: str) -> list[str]:
        rdir = f"{self.remote_dir}/{ns}/{vis}"
        if self.use_py:
            try:
                names = self.sftp.listdir(rdir)
            except Exception as exc:
                if self.sftp_mod._remote_enoent(exc):
                    return []
                raise RuntimeError(f"SFTP listdir failed for {rdir}: {exc}") from exc
            return sorted(n for n in names if SLUG_RE.fullmatch(n))
        res = self._ssh_batch(f'ls -1 "{rdir}"\n')
        if res.returncode == 0:
            raw = [os.path.basename(ln.strip()) for ln in res.stdout.replace("\r", "").splitlines() if ln.strip()]
            return sorted(n for n in raw if SLUG_RE.fullmatch(n))
        if res.returncode in (124, 255):
            raise RuntimeError(f"SFTP connection failed listing {rdir} (exit {res.returncode})")
        if self._root_alive():
            return []
        raise RuntimeError(f"SFTP remote root unreachable listing {rdir}")

    def list_slug_files(self, ns: str, vis: str, slug: str) -> list[str]:
        rdir = f"{self.remote_dir}/{ns}/{vis}/{slug}"
        if self.use_py:
            try:
                return sorted(self.sftp.listdir(rdir))
            except Exception as exc:
                if self.sftp_mod._remote_enoent(exc):
                    return []
                raise RuntimeError(f"SFTP listdir failed for {rdir}: {exc}") from exc
        res = self._ssh_batch(f'ls -1 "{rdir}"\n')
        if res.returncode == 0:
            return sorted(os.path.basename(ln.strip()) for ln in res.stdout.replace("\r", "").splitlines() if ln.strip())
        if res.returncode in (124, 255):
            raise RuntimeError(f"SFTP connection failed listing {rdir} (exit {res.returncode})")
        if self._root_alive():
            return []
        raise RuntimeError(f"SFTP remote root unreachable listing {rdir}")

    def get_file(self, rpath: str, local_dest: Path, *, max_bytes: int) -> tuple[str, float | None, str]:
        """Return (status, mtime, error): status in {'present', 'absent', 'error'}."""
        if self.use_py:
            try:
                st = self.sftp.stat(rpath)
            except Exception as exc:
                if self.sftp_mod._remote_enoent(exc):
                    return "absent", None, ""
                return "error", None, f"SFTP stat failed for {rpath}: {exc}"
            size = getattr(st, "st_size", None)
            if isinstance(size, int) and size > max_bytes:
                return "error", None, f"remote file {rpath} exceeds {max_bytes} byte limit ({size} bytes)"
            self.sftp.get(rpath, str(local_dest))
            if local_dest.stat().st_size > max_bytes:
                local_dest.unlink(missing_ok=True)
                return "error", None, f"downloaded file {rpath} exceeds {max_bytes} byte limit"
            return "present", getattr(st, "st_mtime", None), ""

        res = self._ssh_batch(f'get "{rpath}" "{local_dest}"\n')
        if res.returncode == 0 and local_dest.is_file():
            size = local_dest.stat().st_size
            if size > max_bytes:
                local_dest.unlink(missing_ok=True)
                return "error", None, f"downloaded file {rpath} exceeds {max_bytes} byte limit ({size} bytes)"
            return "present", local_dest.stat().st_mtime, ""
        if res.returncode in (124, 255):
            return "error", None, f"SFTP exit {res.returncode} fetching {rpath}"
        if not self._root_alive():
            return "error", None, f"SFTP remote root unreachable fetching {rpath}"
        parent = os.path.dirname(rpath)
        name = os.path.basename(rpath)
        ls_res = self._ssh_batch(f'ls -1 "{parent}"\n')
        if ls_res.returncode == 0:
            lines = [os.path.basename(ln.strip()) for ln in ls_res.stdout.replace("\r", "").splitlines() if ln.strip()]
            if name in lines:
                return "error", None, f"remote file {rpath} exists but could not be downloaded"
            return "absent", None, ""
        if ls_res.returncode in (124, 255):
            return "error", None, f"SFTP ls exit {ls_res.returncode} checking {parent}"
        return "absent", None, ""

    def acquire_lock(self, ns: str, vis: str, slug: str) -> tuple[bool, str, str]:
        import secrets
        import time as _time
        lock_dir = f"{self.remote_dir}/_history/{ns}/{vis}/{slug}.lock"
        now = int(_time.time())
        nonce = f"{now}:{os.getpid()}.{secrets.token_hex(6)}"
        stale_secs = 300
        if self.use_py:
            parent = os.path.dirname(lock_dir)
            # Ensure parent dirs exist cleanly
            cur = ""
            for seg in parent.strip("/").split("/"):
                cur = f"{cur}/{seg}" if parent.startswith("/") else (f"{cur}/{seg}" if cur else seg)
                try:
                    self.sftp.stat(cur)
                except Exception:
                    with contextlib.suppress(Exception):
                        self.sftp.mkdir(cur)
            try:
                self.sftp.mkdir(lock_dir)
            except Exception as exc:
                try:
                    st_lock = self.sftp.stat(lock_dir)
                except Exception:
                    return False, "", f"SFTP lock mkdir failed for {lock_dir}: {exc}"
                held_nonce = None
                try:
                    buf = io.BytesIO()
                    self.sftp.getfo(f"{lock_dir}/nonce", buf)
                    held_nonce = buf.getvalue().decode("utf-8", errors="replace").strip()
                except Exception:
                    held_nonce = None
                head = held_nonce.split(":", 1)[0] if held_nonce else ""
                mtime = getattr(st_lock, "st_mtime", None)
                age = (now - int(head)) if head.isdigit() else ((now - float(mtime)) if isinstance(mtime, (int, float)) and mtime > 0 else None)
                if age is None or age <= stale_secs:
                    return False, "", f"concurrent SFTP lock held on {lock_dir}"
                reclaim_dir = f"{lock_dir}.reclaim"
                try:
                    self.sftp.mkdir(reclaim_dir)
                except Exception:
                    return False, "", f"concurrent SFTP lock reclaim in progress on {lock_dir}"
                try:
                    recheck_nonce = None
                    try:
                        rbuf = io.BytesIO()
                        self.sftp.getfo(f"{lock_dir}/nonce", rbuf)
                        recheck_nonce = rbuf.getvalue().decode("utf-8", errors="replace").strip()
                    except Exception:
                        recheck_nonce = None
                    if recheck_nonce != held_nonce:
                        return False, "", f"concurrent SFTP lock refreshed on {lock_dir}"
                    with contextlib.suppress(Exception):
                        self.sftp.remove(f"{lock_dir}/nonce")
                    with contextlib.suppress(Exception):
                        self.sftp.rmdir(lock_dir)
                    try:
                        self.sftp.mkdir(lock_dir)
                    except Exception:
                        return False, "", f"concurrent SFTP lock held on {lock_dir}"
                finally:
                    with contextlib.suppress(Exception):
                        self.sftp.rmdir(reclaim_dir)
            try:
                self.sftp.putfo(io.BytesIO((nonce + "\n").encode("utf-8")), f"{lock_dir}/nonce")
            except Exception as exc:
                with contextlib.suppress(Exception):
                    self.sftp.remove(f"{lock_dir}/nonce")
                with contextlib.suppress(Exception):
                    self.sftp.rmdir(lock_dir)
                return False, "", f"could not write SFTP lock nonce for {lock_dir}: {exc}"
            return True, nonce, ""

        parent = os.path.dirname(lock_dir)
        batch = (
            f'-mkdir {self.remote_dir}/_history\n'
            f'-mkdir {self.remote_dir}/_history/{ns}\n'
            f'-mkdir {parent}\n'
            f'mkdir "{lock_dir}"\n'
        )
        res = self._ssh_batch(batch, timeout=30)
        if res.returncode != 0:
            return False, "", res.stderr.strip() or f"concurrent SFTP lock held on {lock_dir}"
        fd, nonce_file = tempfile.mkstemp(prefix=".s2r-nonce-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(nonce + "\n")
            if self._ssh_batch(f'put "{nonce_file}" "{lock_dir}/nonce"\n', timeout=30).returncode != 0:
                self._ssh_batch(f'-rmdir "{lock_dir}"\n', timeout=30)
                return False, "", f"could not write SFTP lock nonce for {lock_dir}"
        finally:
            Path(nonce_file).unlink(missing_ok=True)
        return True, nonce, ""

    def release_lock(self, ns: str, vis: str, slug: str, nonce: str) -> None:
        if not nonce:
            return
        lock_dir = f"{self.remote_dir}/_history/{ns}/{vis}/{slug}.lock"
        if self.use_py:
            try:
                self.sftp.stat(lock_dir)
            except Exception:
                return
            try:
                buf = io.BytesIO()
                self.sftp.getfo(f"{lock_dir}/nonce", buf)
                held = buf.getvalue().decode("utf-8", errors="replace").strip()
            except Exception:
                return
            if held != nonce:
                return
            with contextlib.suppress(Exception):
                self.sftp.remove(f"{lock_dir}/nonce")
            with contextlib.suppress(Exception):
                self.sftp.rmdir(lock_dir)
            return
        with tempfile.TemporaryDirectory(prefix=".s2r-rel-") as td:
            nf = Path(td) / "nonce"
            if self._ssh_batch(f'get "{lock_dir}/nonce" "{nf}"\n', timeout=30).returncode != 0 or not nf.is_file():
                return
            if nf.read_text(encoding="utf-8", errors="replace").strip() != nonce:
                return
            self._ssh_batch(f'-rm "{lock_dir}/nonce"\n-rmdir "{lock_dir}"\n', timeout=30)

    def delete_artifact_and_history(self, ns: str, vis: str, slug: str) -> None:
        rdir = f"{self.remote_dir}/{ns}/{vis}/{slug}"
        hkey = f"{self.remote_dir}/_history/{ns}/{vis}/{slug}.bundle"
        if self.use_py:
            try:
                names = self.sftp.listdir(rdir)
            except Exception as exc:
                if not self.sftp_mod._remote_enoent(exc):
                    raise RuntimeError(f"SFTP listdir failed during delete for {rdir}: {exc}") from exc
            else:
                for name in names:
                    try:
                        self.sftp.remove(f"{rdir}/{name}")
                    except Exception as exc:
                        if not self.sftp_mod._remote_enoent(exc):
                            raise RuntimeError(f"SFTP remove failed for {rdir}/{name}: {exc}") from exc
                try:
                    self.sftp.rmdir(rdir)
                except Exception as exc:
                    if not self.sftp_mod._remote_enoent(exc):
                        raise RuntimeError(f"SFTP rmdir failed for {rdir}: {exc}") from exc
            try:
                self.sftp.remove(hkey)
            except Exception as exc:
                if not self.sftp_mod._remote_enoent(exc):
                    raise RuntimeError(f"SFTP remove failed for {hkey}: {exc}") from exc
            return

        # OpenSSH SFTP path
        chk = self._ssh_batch(f'ls "{rdir}"\n')
        if chk.returncode == 0:
            rm_res = self._ssh_batch(f'-rm {rdir}/*\nrmdir "{rdir}"\n')
            if rm_res.returncode != 0:
                raise RuntimeError(f"OpenSSH SFTP delete failed for {rdir}")
        elif chk.returncode in (124, 255):
            raise RuntimeError(f"OpenSSH SFTP unreachable deleting {rdir}")
        hchk = self._ssh_batch(f'ls -1 "{hkey}"\n')
        if hchk.returncode == 0:
            hrm = self._ssh_batch(f'rm "{hkey}"\n')
            if hrm.returncode != 0:
                raise RuntimeError(f"OpenSSH SFTP delete failed for {hkey}")
        elif hchk.returncode in (124, 255):
            raise RuntimeError(f"OpenSSH SFTP unreachable deleting {hkey}")


def _atomic_mirror(
    project_path: Path,
    dst_ns: str,
    vis: str,
    slug: str,
    index_bytes: bytes,
    bundle_bytes: bytes,
) -> Path:
    # Reject symlinked or non-directory path components from docs onward before mkdir.
    docs_dir = project_path / "docs"
    components = [
        docs_dir,
        docs_dir / "artifacts",
        docs_dir / "artifacts" / dst_ns,
        docs_dir / "artifacts" / dst_ns / vis,
        docs_dir / "artifacts" / dst_ns / vis / slug,
    ]
    for cur in components:
        if cur.is_symlink():
            raise RuntimeError(f"refusing symlinked local mirror path: {cur}")
        if cur.exists() and not cur.is_dir():
            raise RuntimeError(f"local mirror path is not a directory: {cur}")
    local_dir = components[-1]
    local_dir.mkdir(parents=True, exist_ok=True)
    proj_resolved = project_path.resolve(strict=True)
    for cur in components:
        if cur.is_symlink():
            raise RuntimeError(f"refusing symlinked local mirror path: {cur}")
    if not local_dir.resolve(strict=True).is_relative_to(proj_resolved):
        raise RuntimeError(f"refusing local mirror path outside project: {local_dir}")
    for target, data in ((local_dir / "index.html", index_bytes), (local_dir / "history.bundle", bundle_bytes)):
        if target.is_symlink():
            raise RuntimeError(f"refusing symlinked local mirror file: {target}")
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(local_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
        except Exception:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    return local_dir


def _probe_private_url(url: str) -> tuple[bool, str, str]:
    import re
    fd, hdr_path = tempfile.mkstemp(prefix=".s2r-hdr-")
    os.close(fd)
    try:
        res = subprocess.run(
            ["curl", "-q", "-sS", "-o", os.devnull, "-D", hdr_path, "-w", "%{http_code}", "--max-time", "20", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=25,
            check=False,
        )
        status = res.stdout.strip()
        headers_txt = Path(hdr_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "target_preflight_inconclusive", f"curl probe failed for {url}: {exc}"
    finally:
        Path(hdr_path).unlink(missing_ok=True)
    if status in ("401", "403"):
        return True, "", ""
    if status in ("301", "302", "303", "307", "308"):
        if re.search(r"^location:.*(cloudflareaccess\.com|/cdn-cgi/access/)", headers_txt, flags=re.IGNORECASE | re.MULTILINE):
            return True, "", ""
    if status == "200":
        return False, "target_exposed", f"CRITICAL_SECURITY_FAILURE: target private URL returned HTTP 200 anonymously: {url}"
    return False, "target_preflight_inconclusive", f"could not prove target private URL is protected (HTTP {status or 'none'}, curl exit {res.returncode}): {url}"


def _probe_private_target_preflight(target_base_url: str, dst_ns: str, vis: str, slug: str) -> tuple[bool, str, str]:
    if vis != "private":
        return True, "", ""
    if not target_base_url:
        return False, "target_preflight_inconclusive", "target PUBLIC_BASE_URL missing for private R2 preflight"
    cb = os.getpid()
    for url in (
        f"{target_base_url.rstrip('/')}/{dst_ns}/{vis}/{slug}/?cb={cb}",
        f"{target_base_url.rstrip('/')}/_history/{dst_ns}/{vis}/{slug}.bundle?cb={cb}",
    ):
        ok, code, err = _probe_private_url(url)
        if not ok:
            return False, code, err
    return True, "", ""


def _build_bundle_with_helper(
    hb_mod: Any,
    manifest_path: Path,
    out_bundle: Path,
    seed_bundles: list[Path],
) -> dict[str, Any]:
    buf = io.StringIO()
    err_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err_buf):
            hb_mod.op_import_series(
                str(manifest_path),
                str(out_bundle),
                [str(p) for p in seed_bundles] if seed_bundles else None,
            )
    except SystemExit as exc:
        raise RuntimeError(err_buf.getvalue().strip() or f"history_bundle exited {exc.code}") from exc
    return json.loads(buf.getvalue())


def _inspect_bundle_head(hb_mod: Any, bundle_path: Path) -> tuple[int, str] | None:
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            hb_mod.op_inspect(str(bundle_path))
    except SystemExit:
        return None
    ver = 0
    for line in buf.getvalue().splitlines():
        if line.startswith("version: "):
            raw = line[len("version: "):].strip()
            if raw.isdigit():
                ver = int(raw)
    if ver < 1:
        return None
    with tempfile.TemporaryDirectory(prefix="sftp2r2-head-") as tmp:
        out = Path(tmp) / "head.html"
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                hb_mod.op_extract(str(bundle_path), "latest", str(out))
        except SystemExit:
            return ver, ""
        return ver, _sha256_file(out)


def _migrate_slug(
    *,
    src_ns: str,
    dst_ns: str,
    vis: str,
    slug: str,
    source: _SftpSource,
    target_s3: Any,
    target_base_url: str,
    hb_mod: Any,
    project_path: Path | None,
    overwrite: bool,
    verify: bool,
    delete_source: bool,
    dry_run: bool,
) -> dict[str, Any]:
    source_url = f"{source.base_url}/{src_ns}/{vis}/{slug}/" if source.base_url else f"{src_ns}/{vis}/{slug}/"
    target_url = f"{target_base_url}/{dst_ns}/{vis}/{slug}/" if target_base_url else f"{dst_ns}/{vis}/{slug}/"
    target_index_key = f"{dst_ns}/{vis}/{slug}/index.html"
    target_bundle_key = f"_history/{dst_ns}/{vis}/{slug}.bundle"

    # Check target R2 existence and capture ETags for CAS (read-only).
    target_index_etag = target_s3.head_object_etag(target_index_key)
    target_index_exists = target_index_etag is not None
    target_bundle_bytes, target_bundle_etag = target_s3.get_object_with_etag(
        target_bundle_key, max_bytes=MAX_BUNDLE_BYTES
    )
    target_exists = target_index_exists or (target_bundle_bytes is not None)

    src_files = source.list_slug_files(src_ns, vis, slug)
    src_snaps = sorted(
        f for f in src_files
        if (m := SNAPSHOT_RE.fullmatch(f)) and m.group(1) == slug
    )
    src_has_index = "index.html" in src_files

    if target_exists and not overwrite:
        return {
            "source": f"{src_ns}/{vis}/{slug}",
            "target": f"{dst_ns}/{vis}/{slug}",
            "source_url": source_url,
            "target_url": target_url,
            "status": "skipped",
            "reason": "target_exists",
            "legacy_snapshots_found": len(src_snaps),
        }

    if dry_run:
        return {
            "source": f"{src_ns}/{vis}/{slug}",
            "target": f"{dst_ns}/{vis}/{slug}",
            "source_url": source_url,
            "target_url": target_url,
            "status": "would_migrate",
            "target_exists": target_exists,
            "source_has_index": src_has_index,
            "legacy_snapshots_found": len(src_snaps),
            "target_index_key": target_index_key,
            "target_bundle_key": target_bundle_key,
            "delete_source": delete_source,
        }

    if not src_has_index:
        return {
            "source": f"{src_ns}/{vis}/{slug}",
            "target": f"{dst_ns}/{vis}/{slug}",
            "status": "failed",
            "error_code": "missing_source_index",
            "error": "source SFTP slug has no index.html",
        }

    if vis == "private":
        ok_pre, pre_code, pre_err = _probe_private_target_preflight(target_base_url, dst_ns, vis, slug)
        if not ok_pre:
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": pre_code,
                "error": pre_err,
            }

    ok_lk, lock_nonce, lk_err = source.acquire_lock(src_ns, vis, slug)
    if not ok_lk:
        return {
            "source": f"{src_ns}/{vis}/{slug}",
            "target": f"{dst_ns}/{vis}/{slug}",
            "status": "failed",
            "error_code": "source_locked",
            "error": lk_err,
        }

    try:
      with tempfile.TemporaryDirectory(prefix="sftp2r2-slug-") as tmp_str:
        work = Path(tmp_str)
        # 1. Download live index.html (while holding the per-slug SFTP lock).
        index_local = work / "index.html"
        idx_st, idx_mtime, idx_err = source.get_file(
            f"{source.remote_dir}/{src_ns}/{vis}/{slug}/index.html",
            index_local,
            max_bytes=MAX_HTML_BYTES,
        )
        if idx_st != "present":
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": "source_download_failed",
                "error": idx_err or "could not download source index.html",
            }
        index_bytes = index_local.read_bytes()

        # 2. Download existing SFTP history bundle if present
        src_bundle_local = work / "source.bundle"
        src_hkey = f"{source.remote_dir}/_history/{src_ns}/{vis}/{slug}.bundle"
        b_st, _, b_err = source.get_file(src_hkey, src_bundle_local, max_bytes=MAX_BUNDLE_BYTES)
        if b_st == "error":
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": "source_bundle_failed",
                "error": b_err,
            }
        seed_bundle: Path | None = src_bundle_local if b_st == "present" else None

        # 3. Download all legacy snapshots from SFTP and fail closed on same-version conflicts.
        entries_by_ver: dict[int, tuple[str, Path, str]] = {}
        for sname in src_snaps:
            m = SNAPSHOT_RE.fullmatch(sname)
            assert m is not None
            ver = int(m.group(2))
            ts = m.group(3)
            snap_local = work / sname
            s_st, _, s_err = source.get_file(
                f"{source.remote_dir}/{src_ns}/{vis}/{slug}/{sname}",
                snap_local,
                max_bytes=MAX_HTML_BYTES,
            )
            if s_st != "present":
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "source_snapshot_failed",
                    "error": s_err or f"could not download snapshot {sname}",
                }
            s_digest = _sha256_file(snap_local)
            existing = entries_by_ver.get(ver)
            if existing is not None:
                if existing[2] != s_digest:
                    return {
                        "source": f"{src_ns}/{vis}/{slug}",
                        "target": f"{dst_ns}/{vis}/{slug}",
                        "status": "failed",
                        "error_code": "version_conflict",
                        "error": f"conflicting source snapshots for v{ver}: {existing[1].name} vs {sname}",
                    }
                if ts < existing[0]:
                    entries_by_ver[ver] = (ts, snap_local, s_digest)
            else:
                entries_by_ver[ver] = (ts, snap_local, s_digest)

        # Merge existing R2 target bundle on --overwrite so target-only history is never dropped.
        seed_bundles: list[Path] = []
        if seed_bundle is not None:
            seed_bundles.append(seed_bundle)
        if target_bundle_bytes is not None:
            target_bundle_local = work / "target.bundle"
            target_bundle_local.write_bytes(target_bundle_bytes)
            seed_bundles.append(target_bundle_local)

        # Ensure live index.html is represented in the bundle history.
        idx_hash = _sha256_bytes(index_bytes)
        max_ver = max(entries_by_ver.keys(), default=0)
        snap_top_hash = entries_by_ver[max_ver][2] if max_ver in entries_by_ver else ""
        head_hashes: set[str] = set()
        for sb in seed_bundles:
            head_info = _inspect_bundle_head(hb_mod, sb)
            if head_info is not None:
                max_ver = max(max_ver, head_info[0])
                if head_info[1]:
                    head_hashes.add(head_info[1])
        if max_ver == 0 or (idx_hash != snap_top_hash and idx_hash not in head_hashes):
            entries_by_ver[max_ver + 1] = (_utc_ts_from_epoch(idx_mtime), index_local, idx_hash)

        manifest = [
            {"version": ver, "timestamp": ts, "path": str(path)}
            for ver, (ts, path, _digest) in sorted(entries_by_ver.items())
        ]
        manifest_path = work / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        out_bundle = work / "history.bundle"
        try:
            summary = _build_bundle_with_helper(hb_mod, manifest_path, out_bundle, seed_bundles)
        except RuntimeError as exc:
            err_msg = str(exc)
            err_code = "version_conflict" if "conflicting " in err_msg.lower() else "bundle_build_failed"
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": err_code,
                "error": err_msg,
            }
        bundle_bytes = out_bundle.read_bytes()
        if len(bundle_bytes) > MAX_BUNDLE_BYTES:
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": "oversized_bundle",
                "error": f"bundle exceeds {MAX_BUNDLE_BYTES} byte limit",
            }

        # 4–5. Atomically commit bundle FIRST, then index.html ONLY with CAS guard against stale overwrites.
        if target_bundle_bytes is not None:
            if not target_bundle_etag:
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "missing_target_etag",
                    "error": "existing target R2 bundle returned no ETag",
                }
            bundle_cond = target_bundle_etag
        else:
            bundle_cond = "*"
        index_cond = target_index_etag if target_index_etag else "*"

        try:
            target_s3.publish_bundle_and_index(
                target_bundle_key,
                bundle_bytes,
                bundle_cond,
                target_index_key,
                index_bytes,
                index_cond,
                visibility=vis,
            )
        except SystemExit as exc:
            err_code = "bundle_conflict" if exc.code == 5 else "r2_upload_failed"
            return {
                "source": f"{src_ns}/{vis}/{slug}",
                "target": f"{dst_ns}/{vis}/{slug}",
                "status": "failed",
                "error_code": err_code,
                "error": f"R2 CAS bundle+index publish failed (exit {exc.code})",
            }

        # 6. Post-upload SHA-256 read-back verification (blocks --delete-source on mismatch)
        verified = False
        if verify:
            try:
                rb_idx = target_s3.get_object(target_index_key, max_bytes=MAX_HTML_BYTES)
                rb_bundle = target_s3.get_object(target_bundle_key, max_bytes=MAX_BUNDLE_BYTES)
            except SystemExit as exc:
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "r2_verify_failed",
                    "error": f"R2 verification read-back failed (exit {exc.code})",
                }
            if rb_idx is None or _sha256_bytes(rb_idx) != _sha256_bytes(index_bytes):
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "verify_mismatch",
                    "error": "R2 index.html SHA-256 mismatch after upload; source preserved",
                }
            if rb_bundle is None or _sha256_bytes(rb_bundle) != _sha256_bytes(bundle_bytes):
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "verify_mismatch",
                    "error": "R2 history.bundle SHA-256 mismatch after upload; source preserved",
                }
            verified = True

        # 7. Optional local mirror
        mirrored_to = None
        if project_path is not None:
            mirror_dir = _atomic_mirror(project_path, dst_ns, vis, slug, index_bytes, bundle_bytes)
            mirrored_to = str(mirror_dir)

        # 8. Optional SFTP cleanup (ONLY after verified R2 upload, still holding source lock)
        source_deleted = False
        if delete_source:
            if not verify:
                return {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "unsafe_delete_without_verify",
                    "error": "refusing --delete-source when --no-verify is set",
                }
            source.delete_artifact_and_history(src_ns, vis, slug)
            source_deleted = True

        return {
            "source": f"{src_ns}/{vis}/{slug}",
            "target": f"{dst_ns}/{vis}/{slug}",
            "source_url": source_url,
            "target_url": target_url,
            "status": "migrated",
            "versions_imported": summary["versions"],
            "latest_version": summary["latest_version"],
            "legacy_snapshots_compacted": len(src_snaps),
            "index_size": len(index_bytes),
            "bundle_size": len(bundle_bytes),
            "verified": verified,
            "mirrored_to": mirrored_to,
            "source_deleted": source_deleted,
        }
    finally:
        source.release_lock(src_ns, vis, slug, lock_nonce)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)

    if args.delete_source and args.no_verify:
        print("ERROR: --delete-source cannot be combined with --no-verify", file=sys.stderr)
        return EXIT_USAGE
    if args.slug is not None and not SLUG_RE.fullmatch(args.slug):
        print(f"ERROR: invalid --slug: {args.slug}", file=sys.stderr)
        return EXIT_USAGE
    if args.source_namespace is not None and not SLUG_RE.fullmatch(args.source_namespace):
        print(f"ERROR: invalid --source-namespace: {args.source_namespace}", file=sys.stderr)
        return EXIT_USAGE
    if args.target_project is not None and not SLUG_RE.fullmatch(args.target_project):
        print(f"ERROR: invalid --target-project: {args.target_project}", file=sys.stderr)
        return EXIT_USAGE

    project_path: Path | None = None
    if args.project_path is not None:
        pp = Path(args.project_path)
        if not pp.is_absolute() or pp.is_symlink() or not pp.is_dir():
            print("ERROR: --project-path must be an existing non-symlink absolute directory", file=sys.stderr)
            return EXIT_USAGE
        project_path = pp.resolve()

    if not shutil.which("git"):
        print("ERROR: git CLI is required for Git bundle compaction", file=sys.stderr)
        return EXIT_CONFIG

    try:
        ns_map = _parse_namespace_map(args.namespace_map)
        src_path, src_cfg = _read_config_strict(args.source_config, "source")
        dst_path, dst_cfg = _read_config_strict(args.target_config, "target")
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if src_path == dst_path:
        print("ERROR: --source-config and --target-config must be distinct files", file=sys.stderr)
        return EXIT_USAGE

    src_driver = src_cfg.get("STORAGE_DRIVER") or "sftp"
    dst_driver = dst_cfg.get("STORAGE_DRIVER") or "sftp"
    if src_driver != "sftp":
        print(f"ERROR: source config must be SFTP (got STORAGE_DRIVER={src_driver})", file=sys.stderr)
        return EXIT_CONFIG
    if dst_driver != "s3":
        print(f"ERROR: target config must be S3/R2 (got STORAGE_DRIVER={dst_driver})", file=sys.stderr)
        return EXIT_CONFIG

    target_profile_v2 = dst_cfg.get("PROFILE_VERSION") == "2"
    if args.target_project and target_profile_v2 and args.target_project in RESERVED_V1_PROJECTS:
        print(
            f"ERROR: reserved project id '{args.target_project}' is forbidden under PROFILE_VERSION=2",
            file=sys.stderr,
        )
        return EXIT_USAGE

    secrets = (
        src_cfg.get("SFTP_PASS", ""),
        dst_cfg.get("S3_SECRET_ACCESS_KEY", ""),
        dst_cfg.get("CF_ACCESS_CLIENT_SECRET", ""),
        src_cfg.get("CF_ACCESS_CLIENT_SECRET", ""),
    )

    s3_mod = _load_module("s3_helper_mig", SCRIPTS_DIR / "s3_helper.py")
    sftp_mod = _load_module("sftp_helper_mig", SCRIPTS_DIR / "sftp_helper.py")
    hb_mod = _load_module("history_bundle_mig", SCRIPTS_DIR / "history_bundle.py")

    cleanup_files: list[Path] = []
    source: _SftpSource | None = None
    try:
        try:
            target_s3 = s3_mod.S3Client(dst_cfg)
        except SystemExit as exc:
            print(f"ERROR: invalid target S3/R2 config (exit {exc.code})", file=sys.stderr)
            return EXIT_CONFIG

        try:
            source = _SftpSource(src_cfg, sftp_mod, cleanup_files)
        except (RuntimeError, SystemExit) as exc:
            print(f"ERROR: {_redact(str(exc), secrets)}", file=sys.stderr)
            return EXIT_CONFIG

        namespaces = (args.source_namespace,) if args.source_namespace else DEFAULT_NAMESPACES
        visibilities = (args.visibility,) if args.visibility else VISIBILITIES
        target_base_url = dst_cfg.get("PUBLIC_BASE_URL", "").rstrip("/")

        # Validate namespace mappings up front before any writes.
        planned: list[tuple[str, str, str, str]] = []
        for src_ns in namespaces:
            for vis in visibilities:
                slugs = [args.slug] if args.slug else source.list_slugs(src_ns, vis)
                for slug in slugs:
                    if args.slug:
                        # Confirm existence if explicitly targeted
                        files = source.list_slug_files(src_ns, vis, slug)
                        if not files:
                            continue
                    try:
                        dst_ns = _resolve_target_ns(
                            src_ns,
                            target_profile_v2=target_profile_v2,
                            target_project=args.target_project,
                            ns_map=ns_map,
                        )
                    except ValueError as exc:
                        print(f"ERROR: {exc}", file=sys.stderr)
                        return EXIT_USAGE
                    planned.append((src_ns, dst_ns, vis, slug))

        items: list[dict[str, Any]] = []
        migrated_count = 0
        skipped_count = 0
        failed_count = 0
        for src_ns, dst_ns, vis, slug in planned:
            try:
                item = _migrate_slug(
                    src_ns=src_ns,
                    dst_ns=dst_ns,
                    vis=vis,
                    slug=slug,
                    source=source,
                    target_s3=target_s3,
                    target_base_url=target_base_url,
                    hb_mod=hb_mod,
                    project_path=project_path,
                    overwrite=bool(args.overwrite),
                    verify=not bool(args.no_verify),
                    delete_source=bool(args.delete_source),
                    dry_run=bool(args.dry_run),
                )
            except Exception as exc:
                item = {
                    "source": f"{src_ns}/{vis}/{slug}",
                    "target": f"{dst_ns}/{vis}/{slug}",
                    "status": "failed",
                    "error_code": "migrate_exception",
                    "error": _redact(str(exc), secrets),
                }
            if "error" in item and isinstance(item["error"], str):
                item["error"] = _redact(item["error"], secrets)
            items.append(item)
            if item["status"] in ("migrated", "would_migrate"):
                migrated_count += 1
            elif item["status"] == "skipped":
                skipped_count += 1
            else:
                failed_count += 1

        report = {
            "ok": failed_count == 0,
            "dry_run": bool(args.dry_run),
            "migrated_count": migrated_count,
            "skipped_count": skipped_count,
            "failed_count": failed_count,
            "items": items,
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False))
        else:
            for item in items:
                print(
                    f"[{item['status']}] {item.get('source')} -> {item.get('target')}"
                    + (f" ({item.get('error') or item.get('reason')})" if item.get("error") or item.get("reason") else "")
                )
            print(
                f"summary: migrated={migrated_count} skipped={skipped_count} failed={failed_count}"
                + (" (dry-run)" if args.dry_run else "")
            )
        return EXIT_OK if failed_count == 0 else EXIT_FAILED
    finally:
        if source is not None:
            source.close()
        for f in cleanup_files:
            f.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
