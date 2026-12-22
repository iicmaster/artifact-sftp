#!/usr/bin/env python3
"""Isolated Git bundle history helper for artifact-sftp.

Stores an artifact's version history in a single delta-compressed Git bundle
(built with `git bundle create`, never zipping a `.git` directory). Every Git
operation runs inside a disposable temp directory and never touches the
caller's project `.git`.

Operations:
  inspect BUNDLE
  commit  HTML OUT_BUNDLE VERSION TIMESTAMP [EXISTING_BUNDLE]
  extract BUNDLE VERSION_OR_LATEST OUT_HTML

Exit codes:
  0 ok | 2 usage error | 4 failed/rejected | 10 outside the MCP adapter
"""

from __future__ import annotations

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
        bundle_res = _run_git(git_bin, ["bundle", "create", str(tmp_bundle), BRANCH_REF], cwd=repo_dir, env=env)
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


def _dispatch() -> None:
    if len(sys.argv) < 2:
        _fail("usage: history_bundle.py inspect|commit|extract [ARGS...]", EXIT_USAGE)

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
