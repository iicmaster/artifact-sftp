#!/usr/bin/env python3
"""Offline tests for tools/migrate_sftp_to_r2.py."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "migrate_sftp_to_r2.py"
HB = ROOT / "skills" / "artifact-sftp" / "scripts" / "history_bundle.py"

spec = importlib.util.spec_from_file_location("migrate_sftp_to_r2", str(TOOL))
mig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mig)


def _write_cfg(path: Path, kv: dict[str, str], mode: int = 0o600) -> Path:
    path.write_text("\n".join(f"{k}={v}" for k, v in kv.items()) + "\n", encoding="utf-8")
    os.chmod(path, mode)
    return path


def _extract(bundle_bytes: bytes, ver: str, tmp: Path) -> bytes:
    bpath = tmp / "check.bundle"
    out = tmp / f"out-{ver}.html"
    bpath.write_bytes(bundle_bytes)
    subprocess.run(
        [sys.executable, str(HB), "extract", str(bpath), ver, str(out)],
        env=dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1"),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return out.read_bytes()


class FakeSftpFS:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.dirs: set[str] = set()
        self.deleted: list[str] = []
        self.lock_events: list[tuple[str, str]] = []
        self.on_before_put_bundle: Any = None

    def _dir_children(self, rdir: str) -> list[str]:
        prefix = rdir.rstrip("/") + "/"
        children: set[str] = set()
        found_any = rdir in self.dirs
        for k in list(self.files) + list(self.dirs):
            if k.startswith(prefix):
                found_any = True
                rest = k[len(prefix):]
                children.add(rest.split("/", 1)[0])
        if not found_any:
            raise IOError(errno.ENOENT, "No such file or directory")
        return sorted(children)

    def listdir(self, rdir: str) -> list[str]:
        if rdir.endswith("/doc"):
            self.lock_events.append(("listdir", rdir))
        return self._dir_children(rdir)

    def stat(self, rpath: str) -> types.SimpleNamespace:
        if rpath in self.dirs:
            return types.SimpleNamespace(st_size=0, st_mtime=1700000000)
        if rpath not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        return types.SimpleNamespace(st_size=len(self.files[rpath]), st_mtime=1700000000)

    def mkdir(self, rdir: str) -> None:
        if rdir in self.dirs:
            raise IOError(errno.EEXIST, "exists")
        self.dirs.add(rdir)

    def rename(self, src: str, dst: str) -> None:
        if src not in self.dirs and src not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        if dst in self.dirs or dst in self.files:
            raise IOError(errno.EEXIST, "exists")
        if src in self.dirs:
            self.dirs.remove(src)
            self.dirs.add(dst)
            prefix = src.rstrip("/") + "/"
            for k in [k for k in list(self.files) if k.startswith(prefix)]:
                self.files[dst.rstrip("/") + "/" + k[len(prefix):]] = self.files.pop(k)
            if dst.endswith(".lock"):
                self.lock_events.append(("acquire", dst))
        else:
            self.files[dst] = self.files.pop(src)

    def putfo(self, flo: io.BytesIO, rpath: str) -> None:
        self.files[rpath] = flo.read()

    def getfo(self, rpath: str, flo: io.BytesIO) -> None:
        if rpath not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        flo.write(self.files[rpath])

    def open(self, rpath: str, mode: str = "r") -> Any:
        if mode == "r+" and rpath not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        fs = self

        class _Handle:
            def __enter__(self_h) -> Any:
                return self_h

            def __exit__(self_h, *exc: Any) -> bool:
                return False

            def write(self_h, data: bytes) -> None:
                fs.files[rpath] = data
                if ".lock/owner." in rpath:
                    fs.lock_events.append(("renew", rpath.rsplit("/", 1)[0]))

        return _Handle()

    def get(self, rpath: str, lpath: str) -> None:
        if rpath not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        Path(lpath).write_bytes(self.files[rpath])

    def remove(self, rpath: str) -> None:
        if rpath not in self.files:
            raise IOError(errno.ENOENT, "No such file or directory")
        self.deleted.append(rpath)
        del self.files[rpath]

    def rmdir(self, rdir: str) -> None:
        if rdir not in self.dirs:
            raise IOError(errno.ENOENT, "No such file or directory")
        if self._dir_children(rdir):
            raise IOError(errno.ENOTEMPTY, "directory not empty")
        self.deleted.append(rdir)
        self.dirs.discard(rdir)
        if rdir.endswith(".lock"):
            self.lock_events.append(("release", rdir))


class FakeTransport:
    def close(self) -> None:
        pass


class InMemoryS3:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.put_log: list[tuple[str, str, dict[str, str | None]]] = []
        self.conflict_next = False
        self.corrupt_readback = False
        self.etag_counter = 0

    def _next_etag(self) -> str:
        self.etag_counter += 1
        return f'"etag-{self.etag_counter}"'

    def head_object(self, key: str) -> bool:
        return key in self.objects

    def head_object_etag(self, key: str) -> str | None:
        if key not in self.objects:
            return None
        return self.objects[key][1]

    def get_object_with_etag(self, key: str, max_bytes: int = 10 * 1024 * 1024) -> tuple[bytes | None, str | None]:
        if key not in self.objects:
            return None, None
        return self.objects[key]

    def get_object(self, key: str, max_bytes: int = 5 * 1024 * 1024) -> bytes | None:
        if key not in self.objects:
            return None
        data = self.objects[key][0]
        if self.corrupt_readback and key.endswith("index.html"):
            return data + b"CORRUPT"
        return data

    def put_object_conditional(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        cache_control: str = "private, no-store",
        if_match: str | None = None,
        if_none_match: str | None = None,
    ) -> str:
        self.put_log.append(("conditional", key, {"if_match": if_match, "if_none_match": if_none_match}))
        if self.conflict_next:
            self.conflict_next = False
            raise SystemExit(5)
        if if_none_match == "*" and key in self.objects:
            raise SystemExit(5)
        if if_match and (key not in self.objects or self.objects[key][1] != if_match):
            raise SystemExit(5)
        et = self._next_etag()
        self.objects[key] = (data, et)
        return et

    def put_object(
        self,
        key: str,
        data: bytes,
        content_type: str = "text/html; charset=utf-8",
        cache_control: str = "private, no-cache",
    ) -> None:
        self.put_log.append(("put", key, {"content_type": content_type, "cache_control": cache_control}))
        self.objects[key] = (data, self._next_etag())

    def publish_bundle_and_index(
        self,
        bundle_key: str,
        bundle_bytes: bytes,
        bundle_cond: str,
        index_key: str,
        index_bytes: bytes,
        index_cond: str,
        visibility: str = "private",
    ) -> str:
        b_if_none = "*" if bundle_cond == "*" else None
        b_if_match = None if bundle_cond == "*" else bundle_cond
        new_et = self.put_object_conditional(
            bundle_key, bundle_bytes,
            content_type="application/octet-stream",
            cache_control="private, no-store",
            if_match=b_if_match,
            if_none_match=b_if_none,
        )
        i_if_none = "*" if index_cond == "*" else None
        i_if_match = None if index_cond == "*" else index_cond
        cache_control = "public, max-age=300" if visibility == "public" else "private, no-cache"
        self.put_object_conditional(
            index_key, index_bytes,
            content_type="text/html; charset=utf-8",
            cache_control=cache_control,
            if_match=i_if_match,
            if_none_match=i_if_none,
        )
        return new_et


class MigrateSftpToR2Tests(unittest.TestCase):
    def _base_configs(self, root: Path, *, target_v2: bool = False) -> tuple[Path, Path, str, str]:
        src_fixture_val = "fake-sftp-" + "fixture-999"
        dst_fixture_val = "fake-s3-" + "fixture-888"
        src_cfg = _write_cfg(root / "src.cfg", {
            "SFTP_HOST": "sftp.example",
            "SFTP_USER": "u",
            "SFTP_PASS": src_fixture_val,
            "REMOTE_DIR": "/srv",
            "PUBLIC_BASE_URL": "https://artifacts.example",
            "DEFAULT_TOOL": "codex",
        })
        dst_kv = {
            "STORAGE_DRIVER": "s3",
            "S3_ENDPOINT": "https://acct.r2.cloudflarestorage.com",
            "S3_BUCKET": "my-bucket",
            "S3_ACCESS_KEY_ID": "AKID",
            "S3_SECRET_ACCESS_KEY": dst_fixture_val,
            "S3_REGION": "auto",
            "PUBLIC_BASE_URL": "https://r2-artifacts.example",
            "DEFAULT_TOOL": "openclaw",
        }
        if target_v2:
            dst_kv["PROFILE_VERSION"] = "2"
        dst_cfg = _write_cfg(root / "dst.cfg", dst_kv)
        return src_cfg, dst_cfg, src_fixture_val, dst_fixture_val

    def _run_main(
        self,
        argv: list[str],
        fake_sftp: FakeSftpFS,
        fake_s3: InMemoryS3,
        *,
        patch_preflight: bool = True,
    ) -> tuple[int, str, str]:
        fake_sftp_mod = types.SimpleNamespace(
            connect=lambda cfg: (FakeTransport(), fake_sftp),
            _remote_enoent=lambda exc: isinstance(exc, OSError) and exc.errno == errno.ENOENT,
        )
        fake_s3_mod = types.SimpleNamespace(S3Client=lambda cfg: fake_s3)
        orig_load = mig._load_module

        def _loader(name: str, path: Path):
            if path.name == "sftp_helper.py":
                return fake_sftp_mod
            if path.name == "s3_helper.py":
                return fake_s3_mod
            return orig_load(name, path)

        out, err = io.StringIO(), io.StringIO()
        ctx = (
            mock.patch.object(mig, "_probe_private_target_preflight", return_value=(True, "", ""))
            if patch_preflight
            else mock.patch.dict(os.environ, {}, clear=False)
        )
        with mock.patch.object(mig, "_load_module", side_effect=_loader), ctx, redirect_stdout(out), redirect_stderr(err):
            rc = mig.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_config_validation_and_v2_reserved_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, _, _ = self._base_configs(root, target_v2=True)

            # Non-0600 rejected
            bad_mode = _write_cfg(root / "bad.cfg", {"SFTP_HOST": "x"}, mode=0o644)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(mig.main(["--source-config", str(bad_mode), "--target-config", str(dst_cfg)]), 3)

            # Symlink rejected
            sym = root / "sym.cfg"
            sym.symlink_to(src_cfg)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(mig.main(["--source-config", str(sym), "--target-config", str(dst_cfg)]), 3)

            # Same file rejected
            with redirect_stderr(io.StringIO()):
                self.assertEqual(mig.main(["--source-config", str(src_cfg), "--target-config", str(src_cfg)]), 2)

            # PROFILE_VERSION=2 without --target-project fails on reserved namespace
            fs = FakeSftpFS({"/srv/codex/private/doc/index.html": b"<html>v1</html>"})
            s3 = InMemoryS3()
            rc, _, err = self._run_main(["--source-config", str(src_cfg), "--target-config", str(dst_cfg), "--dry-run"], fs, s3)
            self.assertEqual(rc, 2)
            self.assertIn("PROFILE_VERSION=2", err)

            # Reserved project id rejected
            rc2, _, _ = self._run_main(
                ["--source-config", str(src_cfg), "--target-config", str(dst_cfg), "--target-project", "codex"],
                fs, s3,
            )
            self.assertEqual(rc2, 2)

    def test_dry_run_full_migration_compaction_mirror_and_no_secret_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, src_fixture_val, dst_fixture_val = self._base_configs(root, target_v2=True)
            v1 = b"<html><body>v1 legacy " + (b"X" * 2000) + b"</body></html>"
            v2 = b"<html><body>v2 legacy " + (b"X" * 2000) + b"</body></html>"
            fs = FakeSftpFS({
                "/srv/codex/private/report/report--1--20260801T000000Z.html": v1,
                "/srv/codex/private/report/report--2--20260802T000000Z.html": v2,
                "/srv/codex/private/report/index.html": v2,
            })
            s3 = InMemoryS3()
            mirror_proj = root / "mirror-proj"
            mirror_proj.mkdir()

            # 1. Dry-run makes zero writes
            rc_d, out_d, err_d = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--target-project", "apollo",
                "--dry-run", "--json",
            ], fs, s3)
            self.assertEqual(rc_d, 0, err_d)
            d_json = json.loads(out_d)
            self.assertEqual(d_json["items"][0]["status"], "would_migrate")
            self.assertEqual(d_json["items"][0]["target_url"], "https://r2-artifacts.example/apollo/private/report/")
            self.assertEqual(s3.objects, {})
            self.assertNotIn(src_fixture_val, out_d + err_d)
            self.assertNotIn(dst_fixture_val, out_d + err_d)

            # 2. Full migration with --project-path mirror
            rc, out, err = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--target-project", "apollo",
                "--project-path", str(mirror_proj),
                "--json",
            ], fs, s3)
            self.assertEqual(rc, 0, out + err)
            data = json.loads(out)
            self.assertEqual(data["migrated_count"], 1)
            item = data["items"][0]
            self.assertTrue(item["verified"])
            self.assertEqual(item["versions_imported"], [1, 2])
            self.assertFalse(item["source_deleted"])

            # Verify bundle uploaded FIRST with If-None-Match: *, then index.html ONLY with If-None-Match: *
            self.assertEqual(len(s3.put_log), 2)
            self.assertEqual(s3.put_log[0][0], "conditional")
            self.assertEqual(s3.put_log[0][1], "_history/apollo/private/report.bundle")
            self.assertEqual(s3.put_log[0][2]["if_none_match"], "*")
            self.assertEqual(s3.put_log[1][0], "conditional")
            self.assertEqual(s3.put_log[1][1], "apollo/private/report/index.html")
            self.assertEqual(s3.put_log[1][2]["if_none_match"], "*")
            self.assertEqual(sorted(s3.objects.keys()), [
                "_history/apollo/private/report.bundle",
                "apollo/private/report/index.html",
            ])

            # Verify bundle commits match v1 and v2 byte-for-byte
            bundle_bytes = s3.objects["_history/apollo/private/report.bundle"][0]
            self.assertEqual(_extract(bundle_bytes, "1", root), v1)
            self.assertEqual(_extract(bundle_bytes, "2", root), v2)

            # Verify local mirror exists and SFTP source preserved
            self.assertEqual((mirror_proj / "docs/artifacts/apollo/private/report/index.html").read_bytes(), v2)
            self.assertEqual((mirror_proj / "docs/artifacts/apollo/private/report/history.bundle").read_bytes(), bundle_bytes)
            self.assertIn("/srv/codex/private/report/index.html", fs.files)
            self.assertNotIn(src_fixture_val, out + err)
            self.assertNotIn(dst_fixture_val, out + err)

            # 3. Idempotent re-run skips existing target
            rc_s, out_s, _ = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--namespace-map", "codex=apollo",
                "--json",
            ], fs, s3)
            self.assertEqual(rc_s, 0)
            self.assertEqual(json.loads(out_s)["skipped_count"], 1)

    def test_overwrite_conflict_verify_mismatch_and_delete_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, _, _ = self._base_configs(root, target_v2=False)
            fs = FakeSftpFS({
                "/srv/codex/private/slug1/index.html": b"<html>live</html>",
            })
            s3 = InMemoryS3()
            r2_html = root / "r2-v2.html"
            r2_html.write_bytes(b"<html>r2-only-v2</html>")
            r2_bundle = root / "r2.bundle"
            subprocess.run(
                [sys.executable, str(HB), "commit", str(r2_html), str(r2_bundle), "2", "20260802T000000Z"],
                env=dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1"),
                check=True, stdout=subprocess.DEVNULL,
            )
            s3.objects["codex/private/slug1/index.html"] = (b"<html>old</html>", '"old-idx"')
            s3.objects["_history/codex/private/slug1.bundle"] = (r2_bundle.read_bytes(), '"etag-existing"')

            # 1. Overwrite conflict (412) aborts BEFORE uploading index.html
            s3.conflict_next = True
            rc_c, out_c, _ = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--overwrite", "--json",
            ], fs, s3)
            self.assertEqual(rc_c, 5)
            self.assertEqual(json.loads(out_c)["items"][0]["error_code"], "bundle_conflict")
            self.assertEqual(s3.put_log[0][2]["if_match"], '"etag-existing"')
            self.assertEqual(len(s3.put_log), 1)

            # 2. Verify mismatch blocks --delete-source
            s3.corrupt_readback = True
            rc_v, out_v, _ = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--overwrite", "--delete-source", "--json",
            ], fs, s3)
            self.assertEqual(rc_v, 5)
            self.assertEqual(json.loads(out_v)["items"][0]["error_code"], "verify_mismatch")
            self.assertIn("/srv/codex/private/slug1/index.html", fs.files)

            # 3. Verified overwrite + --delete-source removes SFTP slug dir + history bundle
            s3.corrupt_readback = False
            fs.files["/srv/codex/private/slug1/index.html"] = b"<html>new</html>"
            # Seed valid bundles on both SFTP (v1) and R2 (v2) so overwrite merges cleanly without data loss
            src_html = root / "s.html"
            src_html.write_bytes(b"<html>old-sftp</html>")
            src_bundle = root / "src.bundle"
            subprocess.run(
                [sys.executable, str(HB), "commit", str(src_html), str(src_bundle), "1", "20260801T000000Z"],
                env=dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1"),
                check=True, stdout=subprocess.DEVNULL,
            )
            fs.files["/srv/_history/codex/private/slug1.bundle"] = src_bundle.read_bytes()
            s3.objects["_history/codex/private/slug1.bundle"] = (r2_bundle.read_bytes(), '"etag-existing"')
            rc_ok, out_ok, err_ok = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--overwrite", "--delete-source", "--json",
            ], fs, s3)
            self.assertEqual(rc_ok, 0, out_ok + err_ok)
            merged_r2 = s3.objects["_history/codex/private/slug1.bundle"][0]
            self.assertEqual(_extract(merged_r2, "1", root), b"<html>old-sftp</html>")
            self.assertEqual(_extract(merged_r2, "2", root), b"<html>r2-only-v2</html>")
            self.assertTrue(json.loads(out_ok)["items"][0]["source_deleted"])
            self.assertNotIn("/srv/codex/private/slug1/index.html", fs.files)
            self.assertNotIn("/srv/_history/codex/private/slug1.bundle", fs.files)

    def test_version_conflict_and_symlinked_mirror_slug_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, _, _ = self._base_configs(root, target_v2=True)
            fs = FakeSftpFS({
                "/srv/codex/private/dup/dup--1--20260801T000000Z.html": b"<html>a</html>",
                "/srv/codex/private/dup/dup--1--20260801T010000Z.html": b"<html>b</html>",
                "/srv/codex/private/dup/index.html": b"<html>b</html>",
            })
            s3 = InMemoryS3()
            rc, out, _ = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--target-project", "apollo",
                "--json",
            ], fs, s3)
            self.assertEqual(rc, 5)
            self.assertEqual(json.loads(out)["items"][0]["error_code"], "version_conflict")
            self.assertEqual(s3.objects, {})

            # Symlinked slug directory outside project is rejected
            mirror_proj = root / "mirror-proj"
            outside = root / "outside"
            outside.mkdir()
            sym_parent = mirror_proj / "docs/artifacts/apollo/private"
            sym_parent.mkdir(parents=True)
            (sym_parent / "report").symlink_to(outside)
            with self.assertRaisesRegex(RuntimeError, "refusing symlinked local mirror path"):
                mig._atomic_mirror(mirror_proj, "apollo", "private", "report", b"idx", b"bnd")
            self.assertEqual(list(outside.iterdir()), [])

    def test_private_preflight_and_source_lock_guard_r2_migration(self) -> None:
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, _, _ = self._base_configs(root, target_v2=True)
            fs = FakeSftpFS({"/srv/codex/private/doc/index.html": b"<html>v1</html>"})
            s3 = InMemoryS3()

            # 1. Strict Access redirect parsing matrix
            self.assertTrue(mig._is_cf_access_redirect("Location: https://team.cloudflareaccess.com/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertTrue(mig._is_cf_access_redirect("Location: https://r2.example/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertTrue(mig._is_cf_access_redirect("Location: /cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertFalse(mig._is_cf_access_redirect("Location: https://attacker.example/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertFalse(mig._is_cf_access_redirect("Location: https://evil.example/?x=team.cloudflareaccess.com\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertFalse(mig._is_cf_access_redirect("Location: http://team.cloudflareaccess.com/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertFalse(mig._is_cf_access_redirect("Location: //attacker.example/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))
            self.assertFalse(mig._is_cf_access_redirect("Location: https://team.cloudflareaccess.com:bad/cdn-cgi/access/login\r\n", "https://r2.example/apollo/private/doc/"))

            # 2. _run_main integration: failed preflight (404 / 200 / spoofed 302) blocks; 403 succeeds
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
            with mock.patch.dict(os.environ, {"PATH": f"{mock_bin}:{os.environ['PATH']}"}):
                for payload, expected_code in (
                    ("404|", "target_preflight_inconclusive"),
                    ("200|", "target_exposed"),
                    ("302|https://attacker.example/cdn-cgi/access/login", "target_preflight_inconclusive"),
                ):
                    resp_file.write_text(payload, encoding="utf-8")
                    rc_pre, out_pre, _ = self._run_main([
                        "--source-config", str(src_cfg),
                        "--target-config", str(dst_cfg),
                        "--target-project", "apollo",
                        "--delete-source", "--json",
                    ], fs, s3, patch_preflight=False)
                    self.assertEqual(rc_pre, 5)
                    self.assertEqual(json.loads(out_pre)["items"][0]["error_code"], expected_code)
                    self.assertEqual(s3.objects, {})
                    self.assertIn("/srv/codex/private/doc/index.html", fs.files)

                # HTTP 403 passes unpatched private-target preflight and migrates cleanly
                resp_file.write_text("403|", encoding="utf-8")
                fs_403 = FakeSftpFS({"/srv/codex/private/doc/index.html": b"<html>403-ok</html>"})
                s3_403 = InMemoryS3()
                rc_403, out_403, err_403 = self._run_main([
                    "--source-config", str(src_cfg),
                    "--target-config", str(dst_cfg),
                    "--target-project", "apollo",
                    "--json",
                ], fs_403, s3_403, patch_preflight=False)
                self.assertEqual(rc_403, 0, out_403 + err_403)
                self.assertIn("apollo/private/doc/index.html", s3_403.objects)
                self.assertIn("_history/apollo/private/doc.bundle", s3_403.objects)

            # 3. Active SFTP source lock aborts migration with source_locked (zero R2 writes, zero SFTP deletes)
            lock_dir = "/srv/_history/codex/private/doc.lock"
            fs.dirs.add(lock_dir)
            fs.files[lock_dir + "/owner.active"] = f"{int(_time.time()):010d}:active-writer\n".encode("utf-8")
            rc_lk, out_lk, _ = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--target-project", "apollo",
                "--delete-source", "--json",
            ], fs, s3)
            self.assertEqual(rc_lk, 5)
            self.assertEqual(json.loads(out_lk)["items"][0]["error_code"], "source_locked")
            self.assertEqual(s3.objects, {})
            self.assertIn("/srv/codex/private/doc/index.html", fs.files)

            # 4. After lock clears, acquire happens BEFORE authoritative listdir, then renew -> release around --delete-source
            fs.dirs.discard(lock_dir)
            fs.files.pop(lock_dir + "/owner.active", None)
            rc_ok, out_ok, err_ok = self._run_main([
                "--source-config", str(src_cfg),
                "--target-config", str(dst_cfg),
                "--target-project", "apollo",
                "--delete-source", "--json",
            ], fs, s3)
            self.assertEqual(rc_ok, 0, out_ok + err_ok)
            acq_idx = fs.lock_events.index(("acquire", lock_dir))
            ls_idx = fs.lock_events.index(("listdir", "/srv/codex/private/doc"))
            ren_idx = fs.lock_events.index(("renew", lock_dir))
            rel_idx = fs.lock_events.index(("release", lock_dir))
            self.assertTrue(acq_idx < ls_idx < ren_idx < rel_idx, fs.lock_events)

            # 5. Clock advancing +301s / stolen lock before --delete-source aborts with source_lock_lost and preserves source + foreign lock
            fs2 = FakeSftpFS({"/srv/codex/private/doc/index.html": b"<html>v2</html>"})
            s3_2 = InMemoryS3()
            orig_pub = s3_2.publish_bundle_and_index
            fake_clock = [1800000000.0]

            def _steal_after_upload(*args, **kwargs):
                res = orig_pub(*args, **kwargs)
                fake_clock[0] += 301.0
                for k in [k for k in list(fs2.files) if k.startswith(lock_dir + "/")]:
                    del fs2.files[k]
                fs2.files[lock_dir + "/owner.new"] = f"{int(fake_clock[0]):010d}:new\n".encode("utf-8")
                return res

            s3_2.publish_bundle_and_index = _steal_after_upload
            with mock.patch.object(mig.time, "time", side_effect=lambda: fake_clock[0]):
                rc_lost, out_lost, _ = self._run_main([
                    "--source-config", str(src_cfg),
                    "--target-config", str(dst_cfg),
                    "--target-project", "apollo",
                    "--delete-source", "--json",
                ], fs2, s3_2)
            self.assertEqual(rc_lost, 5)
            self.assertEqual(json.loads(out_lost)["items"][0]["error_code"], "source_lock_lost")
            self.assertIn("/srv/codex/private/doc/index.html", fs2.files)
            self.assertIn(lock_dir + "/owner.new", fs2.files)

            # 6. Long-running migration (>300s total across snapshots) renews cleanly and succeeds
            fs3 = FakeSftpFS({
                "/srv/codex/private/doc/index.html": b"<html>v5</html>",
                "/srv/codex/private/doc/doc--1--20260801T000000Z.html": b"<html>v1</html>",
                "/srv/codex/private/doc/doc--2--20260802T000000Z.html": b"<html>v2</html>",
                "/srv/codex/private/doc/doc--3--20260803T000000Z.html": b"<html>v3</html>",
                "/srv/codex/private/doc/doc--4--20260804T000000Z.html": b"<html>v4</html>",
                "/srv/codex/private/doc/doc--5--20260805T000000Z.html": b"<html>v5</html>",
            })
            s3_3 = InMemoryS3()
            long_clock = [1800000000.0]
            orig_get = fs3.get

            def _slow_get(rpath: str, lpath: str) -> None:
                long_clock[0] += 70.0
                orig_get(rpath, lpath)

            fs3.get = _slow_get
            with mock.patch.object(mig.time, "time", side_effect=lambda: long_clock[0]):
                rc_long, out_long, err_long = self._run_main([
                    "--source-config", str(src_cfg),
                    "--target-config", str(dst_cfg),
                    "--target-project", "apollo",
                    "--delete-source", "--json",
                ], fs3, s3_3)
            self.assertEqual(rc_long, 0, out_long + err_long)
            self.assertGreater(long_clock[0] - 1800000000.0, 300.0)
            self.assertGreaterEqual(sum(1 for ev in fs3.lock_events if ev[0] == "renew"), 4)

    def test_sftp_source_openssh_lock_reclaim_renew_release(self) -> None:
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_fs = root / "lock-fs"
            lock_dir = lock_fs / "srv/_history/codex/private/ssh-doc.lock"
            lock_dir.mkdir(parents=True)
            (lock_dir / "owner.stale").write_text(f"{int(_time.time()) - 600:010d}:stale\n", encoding="utf-8")
            sftp_bin = root / "bin"
            sftp_bin.mkdir()
            mock_sftp = sftp_bin / "sftp"
            mock_sftp.write_text(
                f"""#!/usr/bin/env python3
import os, re, shutil, sys
batch = ""
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "-b" and i + 1 < len(args):
        batch = args[i + 1]
root = {str(lock_fs)!r}
def mp(rp): return os.path.join(root, rp.strip("/"))
for line in open(batch, encoding="utf-8"):
    line = line.strip()
    if not line: continue
    ign = line.startswith("-")
    cl = line[1:] if ign else line
    rc = 0
    if (m := re.fullmatch(r'mkdir "?([^"]+)"?', cl)):
        p = mp(m.group(1))
        try:
            os.makedirs(p, exist_ok=True) if ign else (os.makedirs(os.path.dirname(p), exist_ok=True), os.mkdir(p))
        except OSError: rc = 1
    elif (m := re.fullmatch(r'put "([^"]+)" "([^"]+)"', cl)):
        dst = mp(m.group(2))
        if not os.path.isdir(os.path.dirname(dst)): rc = 1
        else: shutil.copyfile(m.group(1), dst)
    elif (m := re.fullmatch(r'get "([^"]+)" "([^"]+)"', cl)):
        src = mp(m.group(1))
        if not os.path.isfile(src): rc = 1
        else: shutil.copyfile(src, m.group(2))
    elif (m := re.fullmatch(r'rename "([^"]+)" "([^"]+)"', cl)):
        s, d = mp(m.group(1)), mp(m.group(2))
        if not os.path.exists(s) or os.path.exists(d): rc = 1
        else: os.rename(s, d)
    elif (m := re.fullmatch(r'rm "([^"]+)"', cl)):
        try: os.unlink(mp(m.group(1)))
        except OSError: rc = 1
    elif (m := re.fullmatch(r'rmdir "([^"]+)"', cl)):
        try: os.rmdir(mp(m.group(1)))
        except OSError: rc = 1
    elif (m := re.fullmatch(r'ls -1 "([^"]+)"', cl)):
        raw = m.group(1); p = mp(raw)
        if os.path.isdir(p):
            for n in sorted(os.listdir(p)): print(f"{{raw.rstrip('/')}}/{{n}}")
        elif os.path.isfile(p): print(raw)
        else: rc = 1
    if rc != 0 and not ign: sys.exit(rc)
""",
                encoding="utf-8",
            )
            mock_sftp.chmod(0o755)
            src = mig._SftpSource.__new__(mig._SftpSource)
            src.use_py = False
            src.remote_dir = "/srv"
            src.dest = "u@h"
            src.ssh_opts = []
            with mock.patch.dict(os.environ, {"PATH": f"{sftp_bin}:{os.environ['PATH']}"}):
                ok, tok, last_rn, err = src.acquire_lock("codex", "private", "ssh-doc")
                self.assertTrue(ok, err)
                self.assertFalse((lock_dir / "owner.stale").exists())
                self.assertTrue((lock_dir / f"owner.{tok}").is_file())
                ok_r, new_rn, err_r = src.renew_lock("codex", "private", "ssh-doc", tok, last_rn)
                self.assertTrue(ok_r, err_r)
                self.assertGreaterEqual(new_rn, last_rn)
                src.release_lock("codex", "private", "ssh-doc", tok)
                self.assertFalse(lock_dir.exists())

    def test_delete_source_in_loop_renewal_mid_delete_loss_and_unlistable_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_cfg, dst_cfg, _, _ = self._base_configs(root, target_v2=True)
            lock_dir = "/srv/_history/codex/private/doc.lock"

            # 1. Slow per-file remove() (>300s total during cleanup) renews cleanly and completes
            fs_slow = FakeSftpFS({
                "/srv/codex/private/doc/index.html": b"<html>v6</html>",
                "/srv/codex/private/doc/doc--1--20260801T000000Z.html": b"<html>v1</html>",
                "/srv/codex/private/doc/doc--2--20260802T000000Z.html": b"<html>v2</html>",
                "/srv/codex/private/doc/doc--3--20260803T000000Z.html": b"<html>v3</html>",
                "/srv/codex/private/doc/doc--4--20260804T000000Z.html": b"<html>v4</html>",
                "/srv/codex/private/doc/doc--5--20260805T000000Z.html": b"<html>v5</html>",
            })
            s3_slow = InMemoryS3()
            del_clock = [1800000000.0]
            orig_rm = fs_slow.remove

            def _slow_rm(rpath: str) -> None:
                if rpath.startswith("/srv/codex/private/doc/"):
                    del_clock[0] += 70.0
                orig_rm(rpath)

            fs_slow.remove = _slow_rm
            with mock.patch.object(mig.time, "time", side_effect=lambda: del_clock[0]):
                rc_s, out_s, err_s = self._run_main([
                    "--source-config", str(src_cfg),
                    "--target-config", str(dst_cfg),
                    "--target-project", "apollo",
                    "--delete-source", "--json",
                ], fs_slow, s3_slow)
            self.assertEqual(rc_s, 0, out_s + err_s)
            self.assertGreater(del_clock[0] - 1800000000.0, 300.0)
            self.assertGreaterEqual(sum(1 for ev in fs_slow.lock_events if ev[0] == "renew"), 5)

            # 2. Mid-delete lock loss (+301s + stolen owner) stops remaining deletes and preserves foreign lock
            fs_mid = FakeSftpFS({
                "/srv/codex/private/doc/index.html": b"<html>v3</html>",
                "/srv/codex/private/doc/doc--1--20260801T000000Z.html": b"<html>v1</html>",
                "/srv/codex/private/doc/doc--2--20260802T000000Z.html": b"<html>v2</html>",
            })
            s3_mid = InMemoryS3()
            mid_clock = [1800000000.0]
            orig_mid_rm = fs_mid.remove
            steal_done = [False]

            def _steal_mid_rm(rpath: str) -> None:
                orig_mid_rm(rpath)
                if not steal_done[0] and rpath.startswith("/srv/codex/private/doc/"):
                    steal_done[0] = True
                    mid_clock[0] += 301.0
                    for k in [k for k in list(fs_mid.files) if k.startswith(lock_dir + "/")]:
                        del fs_mid.files[k]
                    fs_mid.files[lock_dir + "/owner.thief"] = f"{int(mid_clock[0]):010d}:thief\n".encode("utf-8")

            fs_mid.remove = _steal_mid_rm
            with mock.patch.object(mig.time, "time", side_effect=lambda: mid_clock[0]):
                rc_m, out_m, _ = self._run_main([
                    "--source-config", str(src_cfg),
                    "--target-config", str(dst_cfg),
                    "--target-project", "apollo",
                    "--delete-source", "--json",
                ], fs_mid, s3_mid)
            self.assertEqual(rc_m, 5)
            self.assertEqual(json.loads(out_m)["items"][0]["error_code"], "source_lock_lost")
            self.assertTrue(any(k.startswith("/srv/codex/private/doc/") for k in fs_mid.files))
            self.assertIn(lock_dir + "/owner.thief", fs_mid.files)

            # 3. OpenSSH get_file returns "error" (never "absent") when parent dir is unlistable
            src_ssh = mig._SftpSource.__new__(mig._SftpSource)
            src_ssh.use_py = False
            src_ssh._root_alive = lambda: True

            def _deny_batch(cmd: str, timeout: int = 30):
                return subprocess.CompletedProcess(args=["sftp"], returncode=1, stdout="", stderr="Permission denied")

            src_ssh._ssh_batch = _deny_batch
            st_g, _, err_g = src_ssh.get_file("/srv/_history/codex/private/doc.bundle", root / "out.bundle", max_bytes=mig.MAX_BUNDLE_BYTES)
            self.assertEqual(st_g, "error")
            self.assertIn("SFTP ls exit 1", err_g)


if __name__ == "__main__":
    unittest.main()
