#!/usr/bin/env python3
"""Offline tests for skills/artifact-sftp/scripts/migrate_history.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIGRATE = ROOT / "skills/artifact-sftp/scripts/migrate_history.py"
HB = ROOT / "skills/artifact-sftp/scripts/history_bundle.py"


def _run_migrate(
    *args: str,
    home: Path | None = None,
    path_override: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SFTP_MCP_CALL"}
    env["ARTIFACT_SFTP_MCP_CALL"] = "1"
    if home is not None:
        env["HOME"] = str(home)
    if path_override is not None:
        env["PATH"] = path_override
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(MIGRATE), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _extract(bundle: Path, version: str, out: Path) -> bytes:
    env = dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1")
    subprocess.run(
        [sys.executable, str(HB), "extract", str(bundle), version, str(out)],
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return out.read_bytes()


def _make_legacy_slug(
    project: Path,
    ns: str,
    vis: str,
    slug: str,
    versions: dict[int, tuple[str, str]],
    index_html: str | None = None,
) -> Path:
    d = project / "docs/artifacts" / ns / vis / slug
    d.mkdir(parents=True, exist_ok=True)
    for ver, (ts, html) in versions.items():
        (d / f"{slug}--{ver}--{ts}.html").write_text(html, encoding="utf-8")
    if index_html is not None:
        (d / "index.html").write_text(index_html, encoding="utf-8")
    return d


class MigrateHistoryTests(unittest.TestCase):
    def test_mcp_gate_rejects_direct_call(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SFTP_MCP_CALL"}
        res = subprocess.run([sys.executable, str(MIGRATE), "--project-path", "/tmp"], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 10)
        self.assertIn("artifact_sftp_migrate", res.stderr)

    def test_local_only_migration_dry_run_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            padding = "X" * 4000
            v1_html = f"<html><body>v1 {padding}</body></html>"
            v2_html = f"<html><body>v2 {padding}</body></html>"
            v3_html = f"<html><body>v3 {padding}</body></html>"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "report",
                {
                    1: ("20260801T000000Z", v1_html),
                    2: ("20260802T000000Z", v2_html),
                    3: ("20260803T000000Z", v3_html),
                },
                index_html=v3_html,
            )

            # Dry-run mutates zero files
            dry = _run_migrate("--project-path", str(project), "--local-only", "--dry-run")
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            dry_data = json.loads(dry.stdout)
            self.assertEqual(dry_data["status"], "dry_run")
            self.assertEqual(dry_data["items"][0]["versions_imported"], [1, 2, 3])
            self.assertFalse((slug_dir / "history.bundle").exists())
            self.assertEqual(len(list(slug_dir.glob("report--*.html"))), 3)

            # Real local-only migration
            real = _run_migrate("--project-path", str(project), "--local-only")
            self.assertEqual(real.returncode, 0, real.stdout + real.stderr)
            data = json.loads(real.stdout)
            self.assertEqual(data["status"], "migrated")
            item = data["items"][0]
            self.assertEqual(item["versions_imported"], [1, 2, 3])
            self.assertEqual(item["legacy_local_removed"], 3)
            self.assertGreater(item["bytes_saved_local"], 0)
            self.assertEqual(list(slug_dir.glob("report--*.html")), [])
            self.assertTrue((slug_dir / "index.html").is_file())
            bundle = slug_dir / "history.bundle"
            self.assertTrue(bundle.is_file())
            self.assertEqual(_extract(bundle, "1", root / "e1.html").decode("utf-8"), v1_html)
            self.assertEqual(_extract(bundle, "2", root / "e2.html").decode("utf-8"), v2_html)
            self.assertEqual(_extract(bundle, "3", root / "e3.html").decode("utf-8"), v3_html)

            # Idempotent second run
            again = _run_migrate("--project-path", str(project), "--local-only")
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertEqual(json.loads(again.stdout)["status"], "nothing_to_migrate")

    def test_appends_untracked_newer_index_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "doc",
                {1: ("20260801T000000Z", "<html>v1</html>")},
                index_html="<html>v2-live-index</html>",
            )
            res = _run_migrate("--project-path", str(project), "--local-only")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["items"][0]["versions_imported"], [1, 2])
            self.assertEqual(_extract(slug_dir / "history.bundle", "2", root / "e2.html"), b"<html>v2-live-index</html>")

    def test_hybrid_merge_with_existing_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "hyb",
                {
                    1: ("20260801T000000Z", "<html>v1</html>"),
                    2: ("20260802T000000Z", "<html>v2-legacy</html>"),
                },
                index_html="<html>v3-bundle</html>",
            )
            env = dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1")
            subprocess.run(
                [sys.executable, str(HB), "commit", str(slug_dir / "index.html"), str(slug_dir / "history.bundle"), "3", "20260803T000000Z"],
                env=env, check=True, stdout=subprocess.DEVNULL,
            )
            res = _run_migrate("--project-path", str(project), "--local-only")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["items"][0]["versions_imported"], [1, 2, 3])
            self.assertEqual(_extract(slug_dir / "history.bundle", "1", root / "e1.html"), b"<html>v1</html>")
            self.assertEqual(_extract(slug_dir / "history.bundle", "3", root / "e3.html"), b"<html>v3-bundle</html>")

    def test_s3_remote_migration_order_conflict_and_remote_only_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cfg_dir = home / ".config/artifact-sftp"
            cfg_dir.mkdir(parents=True)
            cfg = cfg_dir / "config"
            cfg.write_text(
                "\n".join([
                    "STORAGE_DRIVER=s3",
                    "S3_ENDPOINT=https://s3.example.invalid",
                    "S3_BUCKET=test-bucket",
                    "S3_ACCESS_KEY_ID=TESTKEY",
                    "S3_SECRET_ACCESS_KEY=TESTSECRET",
                    "S3_REGION=auto",
                    "PUBLIC_BASE_URL=https://example.invalid",
                    "DEFAULT_TOOL=codex",
                ]) + "\n",
                encoding="utf-8",
            )
            os.chmod(cfg, stat.S_IRUSR | stat.S_IWUSR)

            project = root / "project"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "s3doc",
                {2: ("20260802T000000Z", "<html>v2</html>")},
                index_html="<html>v2</html>",
            )
            rem_v1 = root / "remote-v1.html"
            rem_v1.write_text("<html>v1-remote-only</html>", encoding="utf-8")

            mock_bin = root / "mock-bin"
            mock_bin.mkdir()
            log_file = root / "s3.log"
            log_file.write_text("", encoding="utf-8")
            put_rc_file = root / "put.rc"
            del_rc_file = root / "del.rc"
            put_rc_file.write_text("0", encoding="utf-8")
            del_rc_file.write_text("0", encoding="utf-8")
            wrapper = mock_bin / "python3"
            wrapper.write_text(
                f"""#!/usr/bin/env bash
case "$1" in
  */s3_helper.py)
    op="$2"
    echo "$op $3 $4 $5" >> "{log_file}"
    case "$op" in
      get_bundle) exit 1 ;;
      versions)
        printf 's3doc--1--20260801T000000Z.html\\ns3doc--2--20260802T000000Z.html\\nindex.html\\n'
        exit 0
        ;;
      get)
        cp "{rem_v1}" "$4"
        exit 0
        ;;
      put_bundle)
        exit "$(cat "{put_rc_file}")"
        ;;
      delete_key)
        exit "$(cat "{del_rc_file}")"
        ;;
    esac
    exit 0
    ;;
  *) exec "{sys.executable}" "$@" ;;
esac
""",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            path_env = f"{mock_bin}:{os.environ['PATH']}"

            # 1. Conflict on put_bundle -> aborts with zero local or remote deletes
            put_rc_file.write_text("5", encoding="utf-8")
            res_conf = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_conf.returncode, 5)
            self.assertEqual(json.loads(res_conf.stdout)["items"][0]["error_code"], "bundle_conflict")
            self.assertTrue((slug_dir / "s3doc--2--20260802T000000Z.html").is_file())
            self.assertNotIn("delete_key", log_file.read_text(encoding="utf-8"))

            # 2. Remote delete failure -> keeps local legacy snapshots intact
            put_rc_file.write_text("0", encoding="utf-8")
            del_rc_file.write_text("4", encoding="utf-8")
            log_file.write_text("", encoding="utf-8")
            res_dfail = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_dfail.returncode, 5)
            self.assertTrue((slug_dir / "s3doc--2--20260802T000000Z.html").is_file())

            # 3. Happy path: remote-only v1 imported, put_bundle strictly before delete_key, index.html never deleted
            del_rc_file.write_text("0", encoding="utf-8")
            log_file.write_text("", encoding="utf-8")
            res_ok = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            ok_data = json.loads(res_ok.stdout)
            self.assertEqual(ok_data["items"][0]["versions_imported"], [1, 2])
            self.assertEqual(ok_data["items"][0]["legacy_remote_removed"], 2)
            self.assertEqual(ok_data["items"][0]["legacy_local_removed"], 1)
            self.assertEqual(_extract(slug_dir / "history.bundle", "1", root / "rem-e1.html"), b"<html>v1-remote-only</html>")
            lines = log_file.read_text(encoding="utf-8").splitlines()
            put_idx = next(i for i, ln in enumerate(lines) if ln.startswith("put_bundle "))
            del_indices = [i for i, ln in enumerate(lines) if ln.startswith("delete_key ")]
            self.assertTrue(all(put_idx < di for di in del_indices))
            self.assertFalse(any("index.html" in lines[i] for i in del_indices))
            self.assertTrue((slug_dir / "index.html").is_file())
            self.assertEqual(list(slug_dir.glob("s3doc--*.html")), [])

    def test_public_artifact_requires_confirm_public_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            _make_legacy_slug(
                project, "codex", "public", "pubdoc",
                {1: ("20260801T000000Z", "<html>pub</html>")},
                index_html="<html>pub</html>",
            )
            res = _run_migrate("--project-path", str(project))
            self.assertEqual(res.returncode, 2)
            self.assertEqual(json.loads(res.stdout)["error"]["code"], "public_confirmation_required")


if __name__ == "__main__":
    unittest.main()
