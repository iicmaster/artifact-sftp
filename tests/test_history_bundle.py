"""Offline unit tests for skills/artifact-sftp/scripts/history_bundle.py."""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "artifact-sftp" / "scripts" / "history_bundle.py"
spec = importlib.util.spec_from_file_location("history_bundle", str(SCRIPT))
hb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hb)


def _run_cli(*args: str, env_over: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SFTP_MCP_CALL"}
    env["ARTIFACT_SFTP_MCP_CALL"] = "1"
    if env_over:
        for k, v in env_over.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


class HistoryBundleTests(unittest.TestCase):
    def test_mcp_gate_rejects_direct_call(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SFTP_MCP_CALL"}
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "inspect", "/nonexistent"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 10)
        self.assertIn("Artifact SFTP MCP", res.stderr)

    def test_commit_inspect_extract_roundtrip_and_deterministic_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1_html = root / "v1.html"
            v2_html = root / "v2.html"
            bundle = root / "history.bundle"
            out_v1 = root / "out-v1.html"
            out_v2 = root / "out-v2.html"
            out_latest = root / "out-latest.html"

            v1_html.write_text("<html><body>hello v1 สวัสดี</body></html>", encoding="utf-8")
            v2_html.write_text("<html><body>hello v2 อัปเดต</body></html>", encoding="utf-8")

            r1 = _run_cli("commit", str(v1_html), str(bundle), "1", "20261222T010000Z")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(bundle.is_file())
            self.assertIn("version: 1", r1.stdout)

            ins1 = _run_cli("inspect", str(bundle))
            self.assertEqual(ins1.returncode, 0, ins1.stderr)
            self.assertIn("version: 1", ins1.stdout)
            self.assertIn("commits: 1", ins1.stdout)

            # Commit v2 on top of existing bundle
            r2 = _run_cli("commit", str(v2_html), str(bundle), "2", "20261222T020000Z", str(bundle))
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("version: 2", r2.stdout)

            ins2 = _run_cli("inspect", str(bundle))
            self.assertEqual(ins2.returncode, 0, ins2.stderr)
            self.assertIn("version: 2", ins2.stdout)
            self.assertIn("commits: 2", ins2.stdout)

            # Extract v1, v2, and latest
            e1 = _run_cli("extract", str(bundle), "1", str(out_v1))
            self.assertEqual(e1.returncode, 0, e1.stderr)
            self.assertEqual(out_v1.read_bytes(), v1_html.read_bytes())

            e2 = _run_cli("extract", str(bundle), "2", str(out_v2))
            self.assertEqual(e2.returncode, 0, e2.stderr)
            self.assertEqual(out_v2.read_bytes(), v2_html.read_bytes())

            el = _run_cli("extract", str(bundle), "latest", str(out_latest))
            self.assertEqual(el.returncode, 0, el.stderr)
            self.assertEqual(out_latest.read_bytes(), v2_html.read_bytes())

            # Verify deterministic commit identity even when init.defaultBranch is master
            clone_dir = root / "clone"
            subprocess.run(
                ["git", "-c", "init.defaultBranch=master", "clone", "-q", str(bundle), str(clone_dir)],
                check=True,
            )
            ident = subprocess.run(
                ["git", "-C", str(clone_dir), "log", "--format=%an <%ae> | %cn <%ce>"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip().splitlines()
            self.assertEqual(
                ident,
                [
                    "artifact-sftp <artifact-sftp@local> | artifact-sftp <artifact-sftp@local>",
                    "artifact-sftp <artifact-sftp@local> | artifact-sftp <artifact-sftp@local>",
                ],
            )

    def test_legacy_upgrade_initial_version_and_identical_recommit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = root / "page.html"
            bundle = root / "history.bundle"
            html.write_text("<html><body>v4</body></html>", encoding="utf-8")

            r4 = _run_cli("commit", str(html), str(bundle), "4", "20261222T030000Z")
            self.assertEqual(r4.returncode, 0, r4.stderr)
            ins4 = _run_cli("inspect", str(bundle))
            self.assertEqual(ins4.returncode, 0, ins4.stderr)
            self.assertIn("version: 4", ins4.stdout)
            self.assertIn("commits: 1", ins4.stdout)

            # Re-commit identical bytes -> succeeds (--allow-empty)
            r5 = _run_cli("commit", str(html), str(bundle), "5", "20261222T030000Z", str(bundle))
            self.assertEqual(r5.returncode, 0, r5.stderr)
            ins5 = _run_cli("inspect", str(bundle))
            self.assertIn("version: 5", ins5.stdout)
            self.assertIn("commits: 2", ins5.stdout)

    def test_rejects_symlinks_corrupt_and_missing_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.html"
            real.write_text("<html>ok</html>", encoding="utf-8")
            sym_html = root / "link.html"
            sym_html.symlink_to(real)
            bundle = root / "history.bundle"

            r_sym = _run_cli("commit", str(sym_html), str(bundle), "1", "20261222T010000Z")
            self.assertEqual(r_sym.returncode, 4)

            bad_bundle = root / "bad.bundle"
            bad_bundle.write_bytes(b"not a git bundle")
            r_bad = _run_cli("inspect", str(bad_bundle))
            self.assertEqual(r_bad.returncode, 4)

            sym_bundle = root / "sym.bundle"
            sym_bundle.symlink_to(bad_bundle)
            r_sb = _run_cli("inspect", str(sym_bundle))
            self.assertEqual(r_sb.returncode, 4)

            # Bundle with wrong branch name (refs/heads/other instead of refs/heads/main)
            other_repo = root / "other"
            other_repo.mkdir()
            env = hb._git_env(root, commit_date="2026-12-22T00:00:00Z")
            subprocess.run(["git", "init", "-q"], cwd=other_repo, env=env, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/other"], cwd=other_repo, env=env, check=True)
            (other_repo / "index.html").write_text("<html>x</html>", encoding="utf-8")
            subprocess.run(["git", "add", "index.html"], cwd=other_repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "v1 x"], cwd=other_repo, env=env, check=True)
            wrong_ref_bundle = root / "wrong.bundle"
            subprocess.run(
                ["git", "bundle", "create", str(wrong_ref_bundle), "refs/heads/other"],
                cwd=other_repo,
                env=env,
                check=True,
            )
            r_wrong = _run_cli("inspect", str(wrong_ref_bundle))
            self.assertEqual(r_wrong.returncode, 4)
            self.assertIn("refs/heads/main", r_wrong.stderr)

    def test_rejects_oversized_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.bundle"
            with open(big, "wb") as handle:
                handle.seek(hb.MAX_BUNDLE_BYTES)
                handle.write(b"\x00")
            r = _run_cli("inspect", str(big))
            self.assertEqual(r.returncode, 4)
            self.assertIn("safety ceiling", r.stderr)

    def test_missing_git_exits_4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "history.bundle"
            bundle.write_bytes(b"placeholder")
            with mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"}), \
                 mock.patch.object(hb.shutil, "which", return_value=None), \
                 redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as ctx:
                    hb.op_inspect(str(bundle))
            self.assertEqual(ctx.exception.code, 4)
            self.assertIn("git CLI", err.getvalue())

    def test_does_not_touch_caller_project_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "project"
            proj.mkdir()
            env = hb._git_env(Path(tmp), commit_date="2026-12-22T00:00:00Z")
            subprocess.run(["git", "init", "-q"], cwd=proj, env=env, check=True)
            (proj / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=proj, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=proj, env=env, check=True)
            before_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True, check=True
            ).stdout.strip()
            html = proj / "artifact.html"
            html.write_text("<html><body>test</body></html>", encoding="utf-8")
            before_status = subprocess.run(
                ["git", "status", "--porcelain"], cwd=proj, capture_output=True, text=True, check=True
            ).stdout
            bundle = Path(tmp) / "history.bundle"
            r = _run_cli("commit", str(html), str(bundle), "1", "20261222T010000Z", cwd=proj)
            self.assertEqual(r.returncode, 0, r.stderr)

            after_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=proj, capture_output=True, text=True, check=True
            ).stdout.strip()
            self.assertEqual(before_head, after_head)
            after_status = subprocess.run(
                ["git", "status", "--porcelain"], cwd=proj, capture_output=True, text=True, check=True
            ).stdout
            self.assertEqual(before_status, after_status)

    def test_extract_missing_version_exits_4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = root / "v1.html"
            html.write_text("<html>v1</html>", encoding="utf-8")
            bundle = root / "history.bundle"
            out = root / "out.html"
            self.assertEqual(_run_cli("commit", str(html), str(bundle), "1", "20261222T010000Z").returncode, 0)
            r = _run_cli("extract", str(bundle), "99", str(out))
            self.assertEqual(r.returncode, 4)
            self.assertIn("v99", r.stderr)
            self.assertFalse(out.exists())

    def test_rejects_zero_and_unicode_digits_and_dir_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = root / "v1.html"
            html.write_text("<html>v1</html>", encoding="utf-8")
            bundle = root / "history.bundle"
            self.assertEqual(_run_cli("commit", str(html), str(bundle), "1", "20261222T010000Z").returncode, 0)
            self.assertEqual(_run_cli("extract", str(bundle), "0", str(root / "out0.html")).returncode, 2)
            self.assertEqual(_run_cli("extract", str(bundle), "²", str(root / "outu.html")).returncode, 2)
            self.assertEqual(_run_cli("commit", str(html), str(bundle), "²", "20261222T010000Z").returncode, 2)
            out_dir = root / "outdir"
            out_dir.mkdir()
            self.assertEqual(_run_cli("commit", str(html), str(out_dir), "1", "20261222T010000Z").returncode, 2)
            self.assertEqual(_run_cli("commit", str(html), str(bundle) + "/", "1", "20261222T010000Z").returncode, 2)

    def test_inspect_rejects_bundle_without_version_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            env = hb._git_env(root, commit_date="2026-12-22T00:00:00Z")
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=repo, env=env, check=True)
            (repo / "index.html").write_text("<html>x</html>", encoding="utf-8")
            subprocess.run(["git", "add", "index.html"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, env=env, check=True)
            bundle = root / "no-ver.bundle"
            subprocess.run(["git", "bundle", "create", str(bundle), "refs/heads/main"], cwd=repo, env=env, check=True)
            r = _run_cli("inspect", str(bundle))
            self.assertEqual(r.returncode, 4)
            self.assertIn("vN version prefix", r.stderr)

    def test_commit_and_extract_guard_symlink_index_in_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.txt"
            victim.write_text("ORIGINAL", encoding="utf-8")
            repo = root / "repo"
            repo.mkdir()
            env = hb._git_env(root, commit_date="2026-12-22T00:00:00Z")
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=repo, env=env, check=True)
            (repo / "index.html").symlink_to(victim)
            subprocess.run(["git", "add", "index.html"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "v1 symlink"], cwd=repo, env=env, check=True)
            bad = root / "sym.bundle"
            subprocess.run(["git", "bundle", "create", str(bad), "refs/heads/main"], cwd=repo, env=env, check=True)

            # extract must refuse non-regular (120000 symlink) entry
            out = root / "extracted.html"
            rext = _run_cli("extract", str(bad), "1", str(out))
            self.assertEqual(rext.returncode, 4)
            self.assertIn("non-regular", rext.stderr)
            self.assertFalse(out.exists())

            # commit must unlink symlink and NOT overwrite victim file
            new_html = root / "safe.html"
            new_html.write_text("<html>safe</html>", encoding="utf-8")
            safe_out = root / "safe.bundle"
            rcom = _run_cli("commit", str(new_html), str(safe_out), "2", "20261222T020000Z", str(bad))
            self.assertEqual(rcom.returncode, 0, rcom.stderr)
            self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")

    def test_import_series_fresh_and_hybrid_merge_with_sha256_verify(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1 = root / "v1.html"
            v2 = root / "v2.html"
            v2_alt = root / "v2-alt.html"
            v3 = root / "v3.html"
            v1.write_text("<html>v1 สวัสดี</html>", encoding="utf-8")
            v2.write_text("<html>v2</html>", encoding="utf-8")
            v2_alt.write_text("<html>v2-legacy-should-lose</html>", encoding="utf-8")
            v3.write_text("<html>v3</html>", encoding="utf-8")

            # Seed an existing bundle at v2 & v3
            existing = root / "existing.bundle"
            self.assertEqual(_run_cli("commit", str(v2), str(existing), "2", "20261222T020000Z").returncode, 0)
            self.assertEqual(_run_cli("commit", str(v3), str(existing), "3", "20261222T030000Z", str(existing)).returncode, 0)

            # Divergent same-version snapshot vs existing bundle fails closed
            conflict_manifest = root / "conflict-manifest.json"
            conflict_manifest.write_text(json.dumps([
                {"version": 1, "timestamp": "20261222T010000Z", "path": str(v1)},
                {"version": 2, "timestamp": "20261222T020000Z", "path": str(v2_alt)},
            ]), encoding="utf-8")
            conflict_res = _run_cli("import-series", str(conflict_manifest), str(root / "bad-conf.bundle"), str(existing))
            self.assertEqual(conflict_res.returncode, 4)
            self.assertIn("conflicting history for v2", conflict_res.stderr)

            # Divergent duplicate version inside manifest itself fails closed
            dup_conflict = root / "dup-conflict.json"
            dup_conflict.write_text(json.dumps([
                {"version": 2, "timestamp": "20261222T020000Z", "path": str(v2)},
                {"version": 2, "timestamp": "20261222T020500Z", "path": str(v2_alt)},
            ]), encoding="utf-8")
            dup_res = _run_cli("import-series", str(dup_conflict), str(root / "bad-dup.bundle"))
            self.assertEqual(dup_res.returncode, 4)
            self.assertIn("conflicting duplicate version v2", dup_res.stderr)

            # Identical bytes sharing v2 deduplicate cleanly; disjoint seed bundles merge cleanly
            v2_same = root / "v2-same.html"
            v2_same.write_bytes(v2.read_bytes())
            second_seed = root / "second.bundle"
            v4 = root / "v4.html"
            v4.write_text("<html>v4</html>", encoding="utf-8")
            self.assertEqual(_run_cli("commit", str(v4), str(second_seed), "4", "20261222T040000Z").returncode, 0)

            manifest = root / "manifest.json"
            manifest.write_text(json.dumps([
                {"version": 1, "timestamp": "20261222T010000Z", "path": str(v1)},
                {"version": 2, "timestamp": "20261222T020000Z", "path": str(v2_same)},
            ]), encoding="utf-8")
            out_bundle = root / "merged.bundle"
            res = _run_cli("import-series", str(manifest), str(out_bundle), str(existing), str(second_seed))
            self.assertEqual(res.returncode, 0, res.stderr)
            summary = json.loads(res.stdout)
            self.assertEqual(summary["versions"], [1, 2, 3, 4])
            self.assertEqual(summary["latest_version"], 4)
            self.assertEqual(summary["commits"], 4)

            # Verify every merged version matches byte-for-byte
            for ver, want in ((1, v1.read_bytes()), (2, v2.read_bytes()), (3, v3.read_bytes()), (4, v4.read_bytes())):
                extracted = root / f"ex-{ver}.html"
                r = _run_cli("extract", str(out_bundle), str(ver), str(extracted))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(extracted.read_bytes(), want)

            # Divergent seed bundles fail closed
            div_seed = root / "div.bundle"
            self.assertEqual(_run_cli("commit", str(v2_alt), str(div_seed), "2", "20261222T020000Z").returncode, 0)
            div_res = _run_cli("import-series", str(manifest), str(root / "bad-div.bundle"), str(existing), str(div_seed))
            self.assertEqual(div_res.returncode, 4)
            self.assertIn("conflicting history for v2", div_res.stderr)

            # Symlink in manifest is rejected
            sym = root / "sym.html"
            sym.symlink_to(v1)
            bad_manifest = root / "bad.json"
            bad_manifest.write_text(json.dumps([
                {"version": 1, "timestamp": "20261222T010000Z", "path": str(sym)},
            ]), encoding="utf-8")
            self.assertEqual(_run_cli("import-series", str(bad_manifest), str(root / "bad.bundle")).returncode, 4)


if __name__ == "__main__":
    unittest.main()
