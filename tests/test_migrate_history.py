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
            curl_mock = mock_bin / "curl"
            curl_code_file = root / "curl.code"
            curl_code_file.write_text("403", encoding="utf-8")
            curl_mock.write_text(
                f"""#!/usr/bin/env bash
hdr='' prev=''
for a in "$@"; do
  [ "$prev" = "-D" ] && hdr=$a
  prev=$a
done
code="$(cat "{curl_code_file}")"
[ -n "$hdr" ] && printf 'HTTP/2 %s\\r\\n' "$code" > "$hdr"
printf '%s' "$code"
""",
                encoding="utf-8",
            )
            curl_mock.chmod(0o755)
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
        case "$3" in
          *--2--*) cp "{slug_dir / 's3doc--2--20260802T000000Z.html'}" "$4" ;;
          *) cp "{rem_v1}" "$4" ;;
        esac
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

            # 0. Private /_history preflight blocks HTTP 404 and HTTP 200 before any upload/delete
            curl_code_file.write_text("404", encoding="utf-8")
            res_p404 = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_p404.returncode, 5)
            self.assertEqual(json.loads(res_p404.stdout)["items"][0]["error_code"], "history_preflight_inconclusive")
            self.assertNotIn("put_bundle", log_file.read_text(encoding="utf-8"))

            curl_code_file.write_text("200", encoding="utf-8")
            res_p200 = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_p200.returncode, 5)
            self.assertEqual(json.loads(res_p200.stdout)["items"][0]["error_code"], "history_exposed")
            self.assertNotIn("put_bundle", log_file.read_text(encoding="utf-8"))

            curl_code_file.write_text("403", encoding="utf-8")
            log_file.write_text("", encoding="utf-8")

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

    def test_conflicting_same_version_snapshots_and_bundle_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Conflicting local snapshots sharing v1 abort without deleting anything
            proj_local = root / "proj-local"
            slug_local = proj_local / "docs/artifacts/codex/private/dup"
            slug_local.mkdir(parents=True)
            (slug_local / "dup--1--20260801T000000Z.html").write_text("<html>a</html>", encoding="utf-8")
            (slug_local / "dup--1--20260801T010000Z.html").write_text("<html>b</html>", encoding="utf-8")
            (slug_local / "index.html").write_text("<html>b</html>", encoding="utf-8")
            res_dup = _run_migrate("--project-path", str(proj_local), "--local-only")
            self.assertEqual(res_dup.returncode, 5)
            self.assertEqual(json.loads(res_dup.stdout)["items"][0]["error_code"], "version_conflict")
            self.assertEqual(len(list(slug_local.glob("dup--*.html"))), 2)

            # 2. Disjoint local bundle (v1) + remote bundle (v2) merge both versions cleanly
            proj_merge = root / "proj-merge"
            slug_merge = _make_legacy_slug(
                proj_merge, "codex", "private", "merge-doc",
                {3: ("20260803T000000Z", "<html>v3</html>")},
                index_html="<html>v3</html>",
            )
            v1_file = root / "v1.html"
            v1_file.write_text("<html>v1-local-only</html>", encoding="utf-8")
            v2_file = root / "v2.html"
            v2_file.write_text("<html>v2-remote-only</html>", encoding="utf-8")
            hb = ROOT / "skills/artifact-sftp/scripts/history_bundle.py"
            env_hb = dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1")
            subprocess.run([sys.executable, str(hb), "commit", str(v1_file), str(slug_merge / "history.bundle"), "1", "20260801T000000Z"], env=env_hb, check=True, stdout=subprocess.DEVNULL)
            rem_bundle = root / "remote.bundle"
            subprocess.run([sys.executable, str(hb), "commit", str(v2_file), str(rem_bundle), "2", "20260802T000000Z"], env=env_hb, check=True, stdout=subprocess.DEVNULL)

            rem_v3_conflict = root / "rem-v3.html"
            rem_v3_conflict.write_text("<html>v3-remote-DIVERGENT</html>", encoding="utf-8")
            home = root / "home"
            cfg = home / ".config/artifact-sftp/config"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(
                "STORAGE_DRIVER=s3\nS3_ENDPOINT=https://s3.invalid\nS3_BUCKET=b\n"
                "S3_ACCESS_KEY_ID=k\nS3_SECRET_ACCESS_KEY=v\nPUBLIC_BASE_URL=https://example.invalid\nDEFAULT_TOOL=codex\n",
                encoding="utf-8",
            )
            cfg.chmod(0o600)
            mock_bin = root / "bin"
            mock_bin.mkdir()
            curl_mock = mock_bin / "curl"
            curl_mock.write_text(
                '#!/usr/bin/env bash\nhdr="" prev=""\nfor a in "$@"; do [ "$prev" = "-D" ] && hdr=$a; prev=$a; done\n'
                '[ -n "$hdr" ] && printf "HTTP/2 403\\r\\n" > "$hdr"\nprintf "403"\n',
                encoding="utf-8",
            )
            curl_mock.chmod(0o755)
            rem_mode = root / "mode.txt"
            wrapper = mock_bin / "pywrap"
            wrapper.write_text(
                f"""#!/usr/bin/env bash
case "$1" in
  */s3_helper.py)
    op="$2"
    case "$op" in
      get_bundle)
        cp "{rem_bundle}" "$4"
        echo 'etag:"rb1"'
        exit 0
        ;;
      versions)
        if [ "$(cat "{rem_mode}")" = "conflict" ]; then
          printf 'merge-doc--3--20260803T010000Z.html\\nindex.html\\n'
        else
          printf 'index.html\\n'
        fi
        exit 0
        ;;
      get)
        cp "{rem_v3_conflict}" "$4"
        exit 0
        ;;
      put_bundle|delete_key) exit 0 ;;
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

            # 2a. Remote v3 diverging from local v3 aborts before any delete/upload
            rem_mode.write_text("conflict", encoding="utf-8")
            res_rc = _run_migrate(
                "--project-path", str(proj_merge),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_rc.returncode, 5)
            self.assertEqual(json.loads(res_rc.stdout)["items"][0]["error_code"], "version_conflict")
            self.assertTrue((slug_merge / "merge-doc--3--20260803T000000Z.html").is_file())

            # 2b. Disjoint local bundle (v1) + remote bundle (v2) + local snap (v3) all survive
            rem_mode.write_text("merge", encoding="utf-8")
            res_ok = _run_migrate(
                "--project-path", str(proj_merge),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertEqual(json.loads(res_ok.stdout)["items"][0]["versions_imported"], [1, 2, 3])
            self.assertEqual(_extract(slug_merge / "history.bundle", "1", root / "m1.html"), b"<html>v1-local-only</html>")
            self.assertEqual(_extract(slug_merge / "history.bundle", "2", root / "m2.html"), b"<html>v2-remote-only</html>")
            self.assertEqual(_extract(slug_merge / "history.bundle", "3", root / "m3.html"), b"<html>v3</html>")

            # 2c. Divergent local vs remote bundle fails closed without overwriting either
            proj_div = root / "proj-div"
            slug_div = _make_legacy_slug(
                proj_div, "codex", "private", "div-doc",
                {3: ("20260803T000000Z", "<html>v3</html>")},
                index_html="<html>v3</html>",
            )
            v2_alt = root / "v2-alt.html"
            v2_alt.write_text("<html>v2-local-CONFLICT</html>", encoding="utf-8")
            subprocess.run([sys.executable, str(hb), "commit", str(v2_alt), str(slug_div / "history.bundle"), "2", "20260802T000000Z"], env=env_hb, check=True, stdout=subprocess.DEVNULL)
            before_local_bundle = (slug_div / "history.bundle").read_bytes()
            res_bdiv = _run_migrate(
                "--project-path", str(proj_div),
                home=home, path_override=path_env,
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_bdiv.returncode, 5)
            self.assertEqual(json.loads(res_bdiv.stdout)["items"][0]["error_code"], "version_conflict")
            self.assertEqual((slug_div / "history.bundle").read_bytes(), before_local_bundle)
            self.assertTrue((slug_div / "div-doc--3--20260803T000000Z.html").is_file())

    def test_remote_migration_discovers_slug_after_local_only_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "after-local",
                {1: ("20260801T000000Z", "<html>v1</html>")},
                index_html="<html>v1</html>",
            )
            # Step 1: local-only migration deletes local legacy snapshots
            res_loc = _run_migrate("--project-path", str(project), "--local-only")
            self.assertEqual(res_loc.returncode, 0, res_loc.stdout + res_loc.stderr)
            self.assertEqual(list(slug_dir.glob("after-local--*.html")), [])
            self.assertTrue((slug_dir / "history.bundle").is_file())

            # Step 2: remote migration STILL discovers slug and compacts remote legacy snapshots
            home = root / "home"
            cfg = home / ".config/artifact-sftp/config"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(
                "STORAGE_DRIVER=s3\nS3_ENDPOINT=https://s3.invalid\nS3_BUCKET=b\n"
                "S3_ACCESS_KEY_ID=k\nS3_SECRET_ACCESS_KEY=v\nPUBLIC_BASE_URL=https://example.invalid\nDEFAULT_TOOL=codex\n",
                encoding="utf-8",
            )
            cfg.chmod(0o600)
            mock_bin = root / "bin"
            mock_bin.mkdir()
            curl_mock = mock_bin / "curl"
            curl_mock.write_text(
                '#!/usr/bin/env bash\nhdr="" prev=""\nfor a in "$@"; do [ "$prev" = "-D" ] && hdr=$a; prev=$a; done\n'
                '[ -n "$hdr" ] && printf "HTTP/2 403\\r\\n" > "$hdr"\nprintf "403"\n',
                encoding="utf-8",
            )
            curl_mock.chmod(0o755)
            log_file = root / "ops.log"
            log_file.write_text("", encoding="utf-8")
            rem_v1 = root / "rem-v1.html"
            rem_v1.write_text("<html>v1</html>", encoding="utf-8")
            wrapper = mock_bin / "pywrap"
            wrapper.write_text(
                f"""#!/usr/bin/env bash
case "$1" in
  */s3_helper.py)
    op="$2"
    echo "$op $3" >> "{log_file}"
    case "$op" in
      get_bundle) exit 1 ;;
      versions) printf 'after-local--1--20260801T000000Z.html\\nindex.html\\n'; exit 0 ;;
      get) cp "{rem_v1}" "$4"; exit 0 ;;
      put_bundle|delete_key) exit 0 ;;
    esac
    exit 0
    ;;
  *) exec "{sys.executable}" "$@" ;;
esac
""",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            res_rem = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=f"{mock_bin}:{os.environ['PATH']}",
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_rem.returncode, 0, res_rem.stdout + res_rem.stderr)
            data = json.loads(res_rem.stdout)
            self.assertEqual(data["migrated_count"], 1)
            self.assertEqual(data["items"][0]["legacy_remote_removed"], 1)
            ops = log_file.read_text(encoding="utf-8")
            self.assertIn("put_bundle ", ops)
            self.assertIn("delete_key codex/private/after-local/after-local--1--20260801T000000Z.html", ops)

            # Step 3: re-running with no legacy snapshots left reports nothing_to_migrate (not migrated)
            project_empty = root / "project-empty"
            empty_slug = project_empty / "docs/artifacts/codex/private/clean-only"
            empty_slug.mkdir(parents=True)
            (empty_slug / "index.html").write_text("<html>clean</html>", encoding="utf-8")
            wrapper_empty = mock_bin / "pywrap-empty"
            wrapper_empty.write_text(
                f"""#!/usr/bin/env bash
case "$1" in
  */s3_helper.py)
    case "$2" in
      get_bundle) exit 1 ;;
      versions) printf 'index.html\\n'; exit 0 ;;
    esac
    exit 0
    ;;
  *) exec "{sys.executable}" "$@" ;;
esac
""",
                encoding="utf-8",
            )
            wrapper_empty.chmod(0o755)
            res_noop = _run_migrate(
                "--project-path", str(project_empty),
                home=home, path_override=f"{mock_bin}:{os.environ['PATH']}",
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper_empty)},
            )
            self.assertEqual(res_noop.returncode, 0, res_noop.stdout + res_noop.stderr)
            self.assertEqual(json.loads(res_noop.stdout)["status"], "nothing_to_migrate")

    def test_spoofed_access_redirect_and_sftp_lock_loss_abort_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            slug_dir = _make_legacy_slug(
                project, "codex", "private", "lock-loss",
                {1: ("20260801T000000Z", "<html>v1</html>")},
                index_html="<html>v1</html>",
            )
            home = root / "home"
            cfg = home / ".config/artifact-sftp/config"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(
                "SFTP_HOST=example.invalid\nSFTP_USER=u\nSFTP_PASS=offline-pw\n"
                "REMOTE_DIR=/srv\nPUBLIC_BASE_URL=https://example.invalid\nDEFAULT_TOOL=codex\n",
                encoding="utf-8",
            )
            cfg.chmod(0o600)
            mock_bin = root / "bin"
            mock_bin.mkdir()
            resp_file = root / "curl.resp"
            curl_mock = mock_bin / "curl"
            curl_mock.write_text(
                f'#!/usr/bin/env bash\nhdr="" prev=""\nfor a in "$@"; do [ "$prev" = "-D" ] && hdr=$a; prev=$a; done\n'
                f'IFS="|" read -r c loc < "{resp_file}"\n'
                f'[ -n "$hdr" ] && {{ printf "HTTP/2 %s\\r\\n" "$c"; [ -n "$loc" ] && printf "Location: %s\\r\\n" "$loc"; }} > "$hdr"\n'
                f'printf "%s" "$c"\n',
                encoding="utf-8",
            )
            curl_mock.chmod(0o755)
            log_file = root / "sftp.log"
            log_file.write_text("", encoding="utf-8")
            wrapper = mock_bin / "pywrap"
            wrapper.write_text(
                f"""#!/usr/bin/env bash
case "$1" in
  */sftp_helper.py)
    op="$2"
    echo "$op" >> "{log_file}"
    case "$op" in
      acquire_lock) date -u +%s; exit 0 ;;
      renew_lock) exit 5 ;;
      get) exit 1 ;;
      versions) printf 'index.html\\n'; exit 0 ;;
      release_lock|upload_file|delete_file) exit 0 ;;
    esac
    exit 0
    ;;
  *) exec "{sys.executable}" "$@" ;;
esac
""",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

            # 1. Spoofed Cloudflare Access redirect host fails preflight before lock/upload
            resp_file.write_text("302|https://attacker.example/cdn-cgi/access/login", encoding="utf-8")
            res_spoof = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=f"{mock_bin}:{os.environ['PATH']}",
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_spoof.returncode, 5)
            self.assertEqual(json.loads(res_spoof.stdout)["items"][0]["error_code"], "history_preflight_inconclusive")
            self.assertEqual(log_file.read_text(encoding="utf-8"), "")

            # 2. Lost lock on renew aborts with lock_lost before upload_file or snapshot deletion
            resp_file.write_text("403|", encoding="utf-8")
            res_lost = _run_migrate(
                "--project-path", str(project),
                home=home, path_override=f"{mock_bin}:{os.environ['PATH']}",
                extra_env={"ARTIFACT_SFTP_PYTHON": str(wrapper)},
            )
            self.assertEqual(res_lost.returncode, 5)
            self.assertEqual(json.loads(res_lost.stdout)["items"][0]["error_code"], "lock_lost")
            ops = log_file.read_text(encoding="utf-8")
            self.assertIn("acquire_lock", ops)
            self.assertIn("renew_lock", ops)
            self.assertNotIn("upload_file", ops)
            self.assertNotIn("delete_file", ops)
            self.assertTrue((slug_dir / "lock-loss--1--20260801T000000Z.html").is_file())


if __name__ == "__main__":
    unittest.main()
