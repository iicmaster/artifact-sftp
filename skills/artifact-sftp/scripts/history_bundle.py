#!/usr/bin/env python3
"""Isolated Git bundle history helper for artifact-sftp.

Stores an artifact's version history in a single delta-compressed Git bundle
(built with `git bundle create`, never zipping a `.git` directory). Every Git
operation runs inside a disposable temp directory and never touches the
caller's project `.git`.

Operations:
  inspect       BUNDLE
  commit        HTML OUT_BUNDLE VERSION TIMESTAMP [EXISTING_BUNDLE]
  extract       BUNDLE VERSION_OR_LATEST OUT_HTML
  import-series MANIFEST_JSON OUT_BUNDLE [EXISTING_BUNDLE ...]

Exit codes:
  0 ok | 2 usage error | 4 failed/rejected | 10 outside the MCP adapter
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_HTML_BYTES = 5 * 1024 * 1024  # 5 MiB HTML safety ceiling
MAX_BUNDLE_BYTES = 10 * 1024 * 1024  # 10 MiB bundle safety ceiling
MAX_VERSION = 1_000_000
BRANCH_REF = "refs/heads/main"
DEFAULT_AUTHOR = "artifact-sftp"
DEFAULT_EMAIL = "artifact-sftp@local"

EXIT_USAGE = 2
EXIT_FAILED = 4
EXIT_BYPASS = 10

_VERSION_SUBJECT_RE = re.compile(r"^v([1-9][0-9]*)(?:\s|$)")
_ASCII_POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_COMPACT_TS_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$")
GIT_TIMEOUT_SECONDS = 30


def _fail(message: str, code: int = EXIT_FAILED) -> None:
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass
    raise SystemExit(code)


def require_mcp_call() -> None:
    """Keep this helper internal to the Artifact SFTP MCP adapter."""
    if os.environ.get("ARTIFACT_SFTP_MCP_CALL") != "1":
        print(
            "history_bundle.py is internal to Artifact SFTP MCP; AI agents must use artifact_sftp_* tools.",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_BYPASS)


def _require_git() -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        _fail("git CLI is required but not found in PATH")
    return git_bin


def _validate_regular_input(path_str: str, label: str, max_bytes: int) -> Path:
    path = Path(path_str)
    if path.is_symlink():
        _fail(f"refusing symlinked {label}: {path}")
    if not path.is_file():
        _fail(f"{label} is not a regular file: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        _fail(f"could not stat {label}: {exc}")
    if size > max_bytes:
        _fail(f"{label} exceeds {max_bytes} byte safety ceiling ({size} bytes)")
    return path


def _validate_output_target(path_str: str, label: str) -> Path:
    if not path_str or path_str.endswith(("/", "\\")):
        _fail(f"invalid output target for {label}: {path_str!r}", EXIT_USAGE)
    path = Path(path_str)
    if path.is_symlink():
        _fail(f"refusing symlinked {label}: {path}")
    if path.is_dir():
        _fail(f"output target is a directory for {label}: {path}", EXIT_USAGE)
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        _fail(f"output parent directory is invalid or symlinked for {label}: {parent}")
    return path


def _iso_git_date(timestamp: str) -> str:
    cleaned = timestamp.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        _fail("invalid timestamp for git commit")
    match = _COMPACT_TS_RE.fullmatch(cleaned)
    if match:
        y, m, d, hh, mm, ss = match.groups()
        return f"{y}-{m}-{d}T{hh}:{mm}:{ss}Z"
    return cleaned


def _git_env(temp_home: Path, commit_date: str | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(temp_home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": DEFAULT_AUTHOR,
        "GIT_AUTHOR_EMAIL": DEFAULT_EMAIL,
        "GIT_COMMITTER_NAME": DEFAULT_AUTHOR,
        "GIT_COMMITTER_EMAIL": DEFAULT_EMAIL,
        "LC_ALL": "C",
    }
    if commit_date:
        env["GIT_AUTHOR_DATE"] = commit_date
        env["GIT_COMMITTER_DATE"] = commit_date
    return env


def _run_git(
    git_bin: str,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[bytes]:
    cmd = [
        git_bin,
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false",
        "-c", "core.symlinks=false",
        "-c", "gc.auto=0",
        *args,
    ]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _fail(f"git command timed out after {GIT_TIMEOUT_SECONDS}s")
        raise AssertionError("unreachable")
    except OSError as exc:
        _fail(f"failed to execute git: {exc}")
        raise AssertionError("unreachable")


def _init_repo(git_bin: str, repo_dir: Path, env: dict[str, str]) -> None:
    res = _run_git(git_bin, ["init", "-q"], cwd=repo_dir, env=env)
    if res.returncode != 0:
        _fail(f"git init failed: {res.stderr.decode('utf-8', errors='replace').strip()}")
    res = _run_git(git_bin, ["symbolic-ref", "HEAD", BRANCH_REF], cwd=repo_dir, env=env)
    if res.returncode != 0:
        _fail(f"git symbolic-ref failed: {res.stderr.decode('utf-8', errors='replace').strip()}")


def _verify_and_fetch_bundle(
    git_bin: str,
    repo_dir: Path,
    bundle_path: Path,
    env: dict[str, str],
) -> None:
    bundle_abs = str(bundle_path.resolve())
    verify = _run_git(git_bin, ["bundle", "verify", bundle_abs], cwd=repo_dir, env=env)
    if verify.returncode != 0:
        _fail(f"invalid or corrupt bundle: {verify.stderr.decode('utf-8', errors='replace').strip()}")

    heads = _run_git(git_bin, ["bundle", "list-heads", bundle_abs], cwd=repo_dir, env=env)
    if heads.returncode != 0:
        _fail(f"could not list bundle heads: {heads.stderr.decode('utf-8', errors='replace').strip()}")

    has_main = False
    for line in heads.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == BRANCH_REF:
            has_main = True
            break
    if not has_main:
        _fail(f"bundle missing required ref {BRANCH_REF}")

    fetch = _run_git(
        git_bin,
        ["fetch", "-q", "--no-tags", "--update-head-ok", bundle_abs, f"{BRANCH_REF}:{BRANCH_REF}"],
        cwd=repo_dir,
        env=env,
    )
    if fetch.returncode != 0:
        _fail(f"could not fetch bundle history: {fetch.stderr.decode('utf-8', errors='replace').strip()}")


def _atomic_write_bytes(dest: Path, data: bytes, mode: int = 0o600) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except Exception as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        _fail(f"failed to write {dest}: {exc}")


def _parse_version_from_subject(subject: str) -> int:
    match = _VERSION_SUBJECT_RE.match(subject.strip())
    return int(match.group(1)) if match else 0


def op_inspect(bundle_arg: str) -> None:
    git_bin = _require_git()
    bundle_path = _validate_regular_input(bundle_arg, "bundle", MAX_BUNDLE_BYTES)

    with tempfile.TemporaryDirectory(prefix="artifact-bundle-inspect-") as tmp:
        tmp_root = Path(tmp)
        repo_dir = tmp_root / "repo"
        home_dir = tmp_root / "home"
        repo_dir.mkdir()
        home_dir.mkdir()
        env = _git_env(home_dir)

        _init_repo(git_bin, repo_dir, env)
        _verify_and_fetch_bundle(git_bin, repo_dir, bundle_path, env)

        log_res = _run_git(git_bin, ["log", "--format=%H\t%s", BRANCH_REF], cwd=repo_dir, env=env)
        if log_res.returncode != 0:
            _fail(f"git log failed: {log_res.stderr.decode('utf-8', errors='replace').strip()}")

        lines = [line for line in log_res.stdout.decode("utf-8", errors="replace").splitlines() if line]
        if not lines:
            _fail("bundle contains no commits")

        head_sha = lines[0].split("\t", 1)[0]
        max_ver = 0
        for line in lines:
            parts = line.split("\t", 1)
            subject = parts[1] if len(parts) > 1 else ""
            ver = _parse_version_from_subject(subject)
            if ver > max_ver:
                max_ver = ver
        if max_ver < 1:
            _fail("bundle contains commits without a valid vN version prefix")

        print(f"version: {max_ver}")
        print(f"commits: {len(lines)}")
        print(f"head: {head_sha}")


def op_commit(
    html_arg: str,
    out_bundle_arg: str,
    version_arg: str,
    timestamp_arg: str,
    existing_bundle_arg: str | None = None,
) -> None:
    git_bin = _require_git()
    html_path = _validate_regular_input(html_arg, "html input", MAX_HTML_BYTES)
    out_bundle = _validate_output_target(out_bundle_arg, "output bundle")

    if not _ASCII_POS_INT_RE.fullmatch(version_arg):
        _fail(f"invalid version '{version_arg}' (expected positive integer)", EXIT_USAGE)
    version = int(version_arg)
    if version < 1 or version > MAX_VERSION:
        _fail(f"version {version} out of allowed range (1..{MAX_VERSION})", EXIT_USAGE)

    commit_ts = timestamp_arg.strip()
    commit_date = _iso_git_date(commit_ts)

    existing_bundle: Path | None = None
    if existing_bundle_arg and existing_bundle_arg != "-":
        existing_bundle = _validate_regular_input(existing_bundle_arg, "existing bundle", MAX_BUNDLE_BYTES)

    with tempfile.TemporaryDirectory(prefix="artifact-bundle-commit-") as tmp:
        tmp_root = Path(tmp)
        repo_dir = tmp_root / "repo"
        home_dir = tmp_root / "home"
        repo_dir.mkdir()
        home_dir.mkdir()
        env = _git_env(home_dir, commit_date=commit_date)

        _init_repo(git_bin, repo_dir, env)
        if existing_bundle is not None:
            _verify_and_fetch_bundle(git_bin, repo_dir, existing_bundle, env)
            checkout = _run_git(git_bin, ["checkout", "-q", "-f", "main"], cwd=repo_dir, env=env)
            if checkout.returncode != 0:
                _fail(f"git checkout failed: {checkout.stderr.decode('utf-8', errors='replace').strip()}")

        with open(html_path, "rb") as handle:
            html_bytes = handle.read(MAX_HTML_BYTES + 1)
        if len(html_bytes) > MAX_HTML_BYTES:
            _fail(f"html input exceeds {MAX_HTML_BYTES} byte safety ceiling ({len(html_bytes)} bytes)")
        target = repo_dir / "index.html"
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            _fail("existing bundle tracks index.html as a directory")
        target.write_bytes(html_bytes)

        add_res = _run_git(git_bin, ["add", "--", "index.html"], cwd=repo_dir, env=env)
        if add_res.returncode != 0:
            _fail(f"git add failed: {add_res.stderr.decode('utf-8', errors='replace').strip()}")

        message = f"v{version} {commit_ts}"
        commit_res = _run_git(git_bin, ["commit", "-q", "--allow-empty", "-m", message], cwd=repo_dir, env=env)
        if commit_res.returncode != 0:
            _fail(f"git commit failed: {commit_res.stderr.decode('utf-8', errors='replace').strip()}")

        rev_res = _run_git(git_bin, ["rev-parse", "HEAD"], cwd=repo_dir, env=env)
        if rev_res.returncode != 0:
            _fail(f"git rev-parse failed: {rev_res.stderr.decode('utf-8', errors='replace').strip()}")
        head_sha = rev_res.stdout.decode("utf-8", errors="replace").strip()

        tmp_bundle = tmp_root / "out.bundle"
        bundle_res = _run_git(git_bin, ["bundle", "create", str(tmp_bundle), "HEAD", BRANCH_REF], cwd=repo_dir, env=env)
        if bundle_res.returncode != 0:
            _fail(f"git bundle create failed: {bundle_res.stderr.decode('utf-8', errors='replace').strip()}")

        bundle_size = tmp_bundle.stat().st_size
        if bundle_size > MAX_BUNDLE_BYTES:
            _fail(f"bundle exceeds {MAX_BUNDLE_BYTES} byte safety ceiling ({bundle_size} bytes)")

        verify_res = _run_git(git_bin, ["bundle", "verify", str(tmp_bundle)], cwd=repo_dir, env=env)
        if verify_res.returncode != 0:
            _fail(f"created bundle failed verification: {verify_res.stderr.decode('utf-8', errors='replace').strip()}")

        bundle_bytes = tmp_bundle.read_bytes()
        _atomic_write_bytes(out_bundle, bundle_bytes, mode=0o600)

        print(f"version: {version}")
        print(f"head: {head_sha}")
        print(f"size: {len(bundle_bytes)}")


def op_extract(bundle_arg: str, target_arg: str, out_html_arg: str) -> None:
    git_bin = _require_git()
    bundle_path = _validate_regular_input(bundle_arg, "bundle", MAX_BUNDLE_BYTES)
    out_html = _validate_output_target(out_html_arg, "output html")

    with tempfile.TemporaryDirectory(prefix="artifact-bundle-extract-") as tmp:
        tmp_root = Path(tmp)
        repo_dir = tmp_root / "repo"
        home_dir = tmp_root / "home"
        repo_dir.mkdir()
        home_dir.mkdir()
        env = _git_env(home_dir)

        _init_repo(git_bin, repo_dir, env)
        _verify_and_fetch_bundle(git_bin, repo_dir, bundle_path, env)

        if target_arg == "latest":
            rev_res = _run_git(git_bin, ["rev-parse", BRANCH_REF], cwd=repo_dir, env=env)
            if rev_res.returncode != 0:
                _fail("could not resolve latest commit in bundle")
            commit_sha = rev_res.stdout.decode("utf-8", errors="replace").strip()
        else:
            if not _ASCII_POS_INT_RE.fullmatch(target_arg):
                _fail(f"invalid version '{target_arg}' (expected positive integer or 'latest')", EXIT_USAGE)
            want_ver = int(target_arg)
            log_res = _run_git(git_bin, ["log", "--format=%H\t%s", BRANCH_REF], cwd=repo_dir, env=env)
            if log_res.returncode != 0:
                _fail(f"git log failed: {log_res.stderr.decode('utf-8', errors='replace').strip()}")
            commit_sha = ""
            for line in log_res.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split("\t", 1)
                if len(parts) < 2:
                    continue
                sha, subject = parts[0], parts[1]
                if _parse_version_from_subject(subject) == want_ver:
                    commit_sha = sha
                    break
            if not commit_sha:
                _fail(f"version v{want_ver} not found in bundle")

        tree_res = _run_git(git_bin, ["ls-tree", commit_sha, "--", "index.html"], cwd=repo_dir, env=env)
        if tree_res.returncode != 0:
            _fail(f"could not inspect index.html in {commit_sha}")
        tree_line = tree_res.stdout.decode("utf-8", errors="replace").strip()
        if not tree_line:
            _fail(f"index.html not found in {commit_sha}")
        tree_parts = tree_line.split(None, 3)
        if len(tree_parts) < 3 or tree_parts[0] != "100644" or tree_parts[1] != "blob":
            _fail(f"refusing non-regular index.html entry in {commit_sha} (mode {tree_parts[0] if tree_parts else 'unknown'})")

        size_res = _run_git(git_bin, ["cat-file", "-s", f"{commit_sha}:index.html"], cwd=repo_dir, env=env)
        if size_res.returncode != 0:
            _fail(f"could not check index.html size in {commit_sha}")
        raw_size = size_res.stdout.decode("utf-8", errors="replace").strip()
        if not raw_size.isdigit():
            _fail(f"invalid index.html size reported for {commit_sha}")
        if int(raw_size) > MAX_HTML_BYTES:
            _fail(f"extracted index.html exceeds {MAX_HTML_BYTES} byte safety ceiling ({raw_size} bytes)")

        show_res = _run_git(git_bin, ["show", f"{commit_sha}:index.html"], cwd=repo_dir, env=env)
        if show_res.returncode != 0:
            _fail(f"could not extract index.html from {commit_sha}: {show_res.stderr.decode('utf-8', errors='replace').strip()}")

        data = show_res.stdout
        if len(data) > MAX_HTML_BYTES:
            _fail(f"extracted index.html exceeds {MAX_HTML_BYTES} byte safety ceiling ({len(data)} bytes)")

        _atomic_write_bytes(out_html, data, mode=0o600)
        print(f"commit: {commit_sha}")
        print(f"size: {len(data)}")


def _hash_and_check_file(path: Path, max_bytes: int, label: str) -> str:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        while chunk := handle.read(65536):
            total += len(chunk)
            if total > max_bytes:
                _fail(f"{label} exceeds {max_bytes} byte safety ceiling")
            h.update(chunk)
    return h.hexdigest()


def _extract_version_entries(
    git_bin: str,
    repo_dir: Path,
    env: dict[str, str],
    out_dir: Path,
    prefix: str,
) -> list[tuple[int, str, Path, str]]:
    """Stream each commit's index.html to disk under out_dir so large histories stay bounded in RAM."""
    log_res = _run_git(git_bin, ["log", "--reverse", "--format=%H\t%aI\t%s", BRANCH_REF], cwd=repo_dir, env=env)
    if log_res.returncode != 0:
        _fail(f"git log failed: {log_res.stderr.decode('utf-8', errors='replace').strip()}")
    entries: list[tuple[int, str, Path, str]] = []
    for idx, line in enumerate(log_res.stdout.decode("utf-8", errors="replace").splitlines()):
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        commit_sha, author_iso, subject = parts
        ver = _parse_version_from_subject(subject)
        if ver < 1:
            _fail(f"bundle contains commit without valid vN version prefix: {subject!r}")
        subject_parts = subject.strip().split(None, 1)
        ts = subject_parts[1] if len(subject_parts) > 1 else author_iso.strip()
        blob_path = out_dir / f"{prefix}-{idx}-v{ver}.html"
        digest = _stream_blob_from_commit(git_bin, repo_dir, commit_sha, env, blob_path)
        entries.append((ver, ts, blob_path, digest))
    if not entries:
        _fail("bundle contains no commits")
    return entries


def _stream_blob_from_commit(
    git_bin: str,
    repo_dir: Path,
    commit_sha: str,
    env: dict[str, str],
    dest_path: Path,
) -> str:
    tree_res = _run_git(git_bin, ["ls-tree", commit_sha, "--", "index.html"], cwd=repo_dir, env=env)
    if tree_res.returncode != 0:
        _fail(f"could not inspect index.html in {commit_sha}")
    tree_line = tree_res.stdout.decode("utf-8", errors="replace").strip()
    if not tree_line:
        _fail(f"index.html not found in {commit_sha}")
    tree_parts = tree_line.split(None, 3)
    if len(tree_parts) < 3 or tree_parts[0] != "100644" or tree_parts[1] != "blob":
        _fail(f"refusing non-regular index.html entry in {commit_sha} (mode {tree_parts[0] if tree_parts else 'unknown'})")

    size_res = _run_git(git_bin, ["cat-file", "-s", f"{commit_sha}:index.html"], cwd=repo_dir, env=env)
    if size_res.returncode != 0:
        _fail(f"could not check index.html size in {commit_sha}")
    raw_size = size_res.stdout.decode("utf-8", errors="replace").strip()
    if not raw_size.isdigit():
        _fail(f"invalid index.html size reported for {commit_sha}")
    if int(raw_size) > MAX_HTML_BYTES:
        _fail(f"extracted index.html exceeds {MAX_HTML_BYTES} byte safety ceiling ({raw_size} bytes)")

    cmd = [
        git_bin,
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false",
        "-c", "core.symlinks=false",
        "-c", "gc.auto=0",
        "show", f"{commit_sha}:index.html",
    ]
    h = hashlib.sha256()
    total = 0
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        _fail(f"failed to execute git: {exc}")
        raise AssertionError("unreachable")
    try:
        assert proc.stdout is not None
        with open(dest_path, "wb") as out_handle:
            while chunk := proc.stdout.read(65536):
                total += len(chunk)
                if total > MAX_HTML_BYTES:
                    proc.kill()
                    _fail(f"extracted index.html exceeds {MAX_HTML_BYTES} byte safety ceiling ({total} bytes)")
                h.update(chunk)
                out_handle.write(chunk)
        os.chmod(dest_path, 0o600)
        stderr_data = proc.stderr.read() if proc.stderr is not None else b""
        rc = proc.wait(timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        _fail(f"git command timed out after {GIT_TIMEOUT_SECONDS}s")
        raise AssertionError("unreachable")
    if rc != 0:
        _fail(f"could not extract index.html from {commit_sha}: {stderr_data.decode('utf-8', errors='replace').strip()}")
    return h.hexdigest()


def op_import_series(
    manifest_arg: str,
    out_bundle_arg: str,
    existing_bundle_args: str | list[str] | tuple[str, ...] | None = None,
) -> None:
    git_bin = _require_git()
    manifest_path = _validate_regular_input(manifest_arg, "manifest json", MAX_HTML_BYTES)
    out_bundle = _validate_output_target(out_bundle_arg, "output bundle")

    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        _fail(f"invalid manifest json: {exc}", EXIT_USAGE)
    if not isinstance(raw_manifest, list):
        _fail("manifest json must be a JSON array", EXIT_USAGE)

    raw_seeds: list[str]
    if existing_bundle_args is None:
        raw_seeds = []
    elif isinstance(existing_bundle_args, str):
        raw_seeds = [existing_bundle_args]
    else:
        raw_seeds = list(existing_bundle_args)

    existing_bundles: list[Path] = []
    seen_seed_paths: set[Path] = set()
    for seed_arg in raw_seeds:
        if not seed_arg or seed_arg == "-":
            continue
        validated = _validate_regular_input(seed_arg, "existing bundle", MAX_BUNDLE_BYTES)
        resolved_seed = validated.resolve()
        if resolved_seed not in seen_seed_paths:
            seen_seed_paths.add(resolved_seed)
            existing_bundles.append(validated)

    merged: dict[int, tuple[int, str, Path, str]] = {}
    for entry in raw_manifest:
        if not isinstance(entry, dict):
            _fail("manifest entry must be an object", EXIT_USAGE)
        ver_raw = entry.get("version")
        ts_raw = entry.get("timestamp")
        path_raw = entry.get("path")
        if type(ver_raw) is not int or ver_raw < 1 or ver_raw > MAX_VERSION:
            _fail(f"invalid manifest version: {ver_raw!r}", EXIT_USAGE)
        if not isinstance(ts_raw, str) or not ts_raw.strip():
            _fail(f"invalid manifest timestamp for v{ver_raw}", EXIT_USAGE)
        if not isinstance(path_raw, str) or not path_raw:
            _fail(f"invalid manifest path for v{ver_raw}", EXIT_USAGE)
        ts_clean = ts_raw.strip()
        _iso_git_date(ts_clean)
        html_path = _validate_regular_input(path_raw, f"snapshot v{ver_raw}", MAX_HTML_BYTES)
        digest = _hash_and_check_file(html_path, MAX_HTML_BYTES, f"snapshot v{ver_raw}")
        existing_entry = merged.get(ver_raw)
        if existing_entry is not None:
            if existing_entry[3] != digest:
                _fail(f"conflicting duplicate version v{ver_raw} in manifest")
            if ts_clean < existing_entry[1]:
                merged[ver_raw] = (ver_raw, ts_clean, html_path, digest)
        else:
            merged[ver_raw] = (ver_raw, ts_clean, html_path, digest)

    with tempfile.TemporaryDirectory(prefix="artifact-bundle-import-") as tmp:
        tmp_root = Path(tmp)
        home_dir = tmp_root / "home"
        home_dir.mkdir()
        blobs_dir = tmp_root / "blobs"
        blobs_dir.mkdir()
        base_env = _git_env(home_dir)

        for idx, existing_bundle in enumerate(existing_bundles):
            ex_dir = tmp_root / f"existing-repo-{idx}"
            ex_dir.mkdir()
            _init_repo(git_bin, ex_dir, base_env)
            _verify_and_fetch_bundle(git_bin, ex_dir, existing_bundle, base_env)
            for ver, ts, blob_path, digest in _extract_version_entries(
                git_bin, ex_dir, base_env, blobs_dir, f"seed{idx}"
            ):
                existing_entry = merged.get(ver)
                if existing_entry is not None:
                    if existing_entry[3] != digest:
                        _fail(
                            f"conflicting history for v{ver}: existing bundle differs from incoming snapshot/bundle"
                        )
                    # Keep the immutable bundle timestamp when bytes are identical.
                    merged[ver] = (ver, ts, blob_path, digest)
                else:
                    merged[ver] = (ver, ts, blob_path, digest)

        if not merged:
            _fail("no versions available to import into bundle", EXIT_USAGE)

        ordered = sorted(merged.values(), key=lambda item: (item[0], item[1]))
        expected_hashes: dict[int, str] = {}

        repo_dir = tmp_root / "build-repo"
        repo_dir.mkdir()
        _init_repo(git_bin, repo_dir, base_env)
        for ver, ts, src_path, digest in ordered:
            commit_date = _iso_git_date(ts)
            env = _git_env(home_dir, commit_date=commit_date)
            target = repo_dir / "index.html"
            if target.is_symlink():
                target.unlink()
            shutil.copyfile(src_path, target)
            add_res = _run_git(git_bin, ["add", "--", "index.html"], cwd=repo_dir, env=env)
            if add_res.returncode != 0:
                _fail(f"git add failed for v{ver}: {add_res.stderr.decode('utf-8', errors='replace').strip()}")
            commit_res = _run_git(git_bin, ["commit", "-q", "--allow-empty", "-m", f"v{ver} {ts}"], cwd=repo_dir, env=env)
            if commit_res.returncode != 0:
                _fail(f"git commit failed for v{ver}: {commit_res.stderr.decode('utf-8', errors='replace').strip()}")
            expected_hashes[ver] = digest

        tmp_bundle = tmp_root / "out.bundle"
        bundle_res = _run_git(git_bin, ["bundle", "create", str(tmp_bundle), "HEAD", BRANCH_REF], cwd=repo_dir, env=base_env)
        if bundle_res.returncode != 0:
            _fail(f"git bundle create failed: {bundle_res.stderr.decode('utf-8', errors='replace').strip()}")

        bundle_size = tmp_bundle.stat().st_size
        if bundle_size > MAX_BUNDLE_BYTES:
            _fail(f"bundle exceeds {MAX_BUNDLE_BYTES} byte safety ceiling ({bundle_size} bytes)")

        # Mandatory SHA-256 round-trip verification in a fresh repo (streaming blob-by-blob).
        verify_dir = tmp_root / "verify-repo"
        verify_dir.mkdir()
        verify_blobs = tmp_root / "verify-blobs"
        verify_blobs.mkdir()
        _init_repo(git_bin, verify_dir, base_env)
        _verify_and_fetch_bundle(git_bin, verify_dir, tmp_bundle, base_env)
        actual_entries = _extract_version_entries(git_bin, verify_dir, base_env, verify_blobs, "verify")
        if len(actual_entries) != len(ordered):
            _fail(f"bundle round-trip commit count mismatch: expected {len(ordered)}, got {len(actual_entries)}")
        for ver, _ts, _vpath, got_hash in actual_entries:
            if expected_hashes.get(ver) != got_hash:
                _fail(f"bundle round-trip sha256 mismatch for v{ver}")

        with open(tmp_bundle, "rb") as handle:
            bundle_bytes = handle.read(MAX_BUNDLE_BYTES + 1)
        if len(bundle_bytes) > MAX_BUNDLE_BYTES:
            _fail(f"bundle exceeds {MAX_BUNDLE_BYTES} byte safety ceiling ({len(bundle_bytes)} bytes)")
        _atomic_write_bytes(out_bundle, bundle_bytes, mode=0o600)

        print(json.dumps({
            "versions": [item[0] for item in ordered],
            "latest_version": ordered[-1][0],
            "commits": len(ordered),
            "size": len(bundle_bytes),
        }))


def _dispatch() -> None:
    if len(sys.argv) < 2:
        _fail("usage: history_bundle.py inspect|commit|extract|import-series [ARGS...]", EXIT_USAGE)

    op = sys.argv[1]
    if op == "inspect":
        if len(sys.argv) != 3:
            _fail("usage: history_bundle.py inspect <bundle>", EXIT_USAGE)
        op_inspect(sys.argv[2])
    elif op == "commit":
        if len(sys.argv) not in (6, 7):
            _fail("usage: history_bundle.py commit <html> <out_bundle> <version> <timestamp> [existing_bundle]", EXIT_USAGE)
        existing = sys.argv[6] if len(sys.argv) == 7 else None
        op_commit(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], existing)
    elif op == "extract":
        if len(sys.argv) != 5:
            _fail("usage: history_bundle.py extract <bundle> <version|latest> <out_html>", EXIT_USAGE)
        op_extract(sys.argv[2], sys.argv[3], sys.argv[4])
    elif op == "import-series":
        if len(sys.argv) < 4:
            _fail("usage: history_bundle.py import-series <manifest_json> <out_bundle> [existing_bundle ...]", EXIT_USAGE)
        existing_list = sys.argv[4:] if len(sys.argv) > 4 else None
        op_import_series(sys.argv[2], sys.argv[3], existing_list)
    else:
        _fail(f"unknown op: {op}", EXIT_USAGE)


def main() -> None:
    require_mcp_call()
    try:
        _dispatch()
    except SystemExit:
        raise
    except Exception as exc:
        _fail(f"history_bundle failed: {exc}")


if __name__ == "__main__":
    main()
