"""Offline unit tests for skills/artifact-sftp/scripts/sftp_helper.py.

Pins the exit contract the publisher's overwrite guard depends on:

    0 ok | 1 confirmed remote ENOENT (exists/get only) | 2 usage
    | 4 every other failure | 10 outside the MCP adapter

Exit 1 must be impossible for anything that is not a REMOTE no-such-file
answer: a missing local config, a missing pinned known_hosts, DNS, connection,
auth, host-key mismatch, server refusals (IOError("Failure"), errno None),
protocol garbage (EOFError / plain-Exception SFTPError) and uncaught exceptions
all have to land on 4 — otherwise a transport failure reads as "the slug is
absent" and publish skips the custody check (gap G17).

The fakes use paramiko 5.0's real constructor shapes: IOError(errno.ENOENT, t)
IS a FileNotFoundError, IOError(errno.EACCES, t) a PermissionError, and server
refusals arrive as IOError("Failure") with errno None.
"""

import contextlib
import errno
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "skills", "artifact-sftp", "scripts", "sftp_helper.py")


def load_helper():
    spec = importlib.util.spec_from_file_location("sftp_helper_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unlink_quiet(path):
    with contextlib.suppress(OSError):
        os.unlink(path)


class FakeSSHException(Exception):
    """Stand-in for paramiko.SSHException (a plain Exception, not an OSError)."""


class FakeSFTP:
    def __init__(self, stat_exc=None, listdir_exc=None, stat_map=None, listing=None):
        self.stat_exc = stat_exc
        self.listdir_exc = listdir_exc
        self.stat_map = stat_map if stat_map is not None else {}
        self.listing = listing if listing is not None else []

    def stat(self, path):
        if self.stat_exc is not None:
            raise self.stat_exc
        if path in self.stat_map:
            return self.stat_map[path]
        raise IOError(errno.ENOENT, "No such file or directory")

    def listdir(self, path):
        if self.listdir_exc is not None:
            raise self.listdir_exc
        return list(self.listing)

    def put(self, local, remote):
        pass

    def remove(self, path):
        raise IOError(errno.ENOENT, "No such file or directory")  # first publish

    def rename(self, a, b):
        pass

    def chmod(self, path, mode):
        pass

    def mkdir(self, path):
        pass

    def rmdir(self, path):
        pass

    def get(self, rfile, lfile):
        pass


class FakeTransport:
    def __init__(self, *args):
        self.closed = False

    def start_client(self, timeout=None):
        pass

    def get_remote_server_key(self):
        return object()

    def auth_password(self, user, password):
        pass

    def close(self):
        self.closed = True


class HelperContractTests(unittest.TestCase):
    """Per-op classification with connect() faked (taxonomy per paramiko 5.0)."""

    def setUp(self):
        self.helper = load_helper()
        fd, self.cfg_path = tempfile.mkstemp()
        with os.fdopen(fd, "w") as f:
            f.write("SFTP_HOST=h.example\nSFTP_USER=u\nSFTP_PASS=p\n")
        cfg = mock.patch.object(self.helper, "CONFIG", self.cfg_path)
        cfg.start()
        self.addCleanup(cfg.stop)
        env = mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.transport = FakeTransport()
        self.sftp = FakeSFTP()
        conn = mock.patch.object(
            self.helper, "connect", return_value=(self.transport, self.sftp)
        )
        conn.start()
        self.addCleanup(conn.stop)
        self.addCleanup(_unlink_quiet, self.cfg_path)

    def run_op(self, argv, stdout=None):
        ctx = contextlib.redirect_stdout(stdout if stdout is not None else io.StringIO())
        with ctx, mock.patch.object(sys, "argv", ["sftp_helper.py"] + argv):
            self.helper.main()

    def assert_exit(self, argv, code):
        with self.assertRaises(SystemExit) as ctx:
            self.run_op(argv)
        # A str code would become interpreter status 1 — the "absent" code.
        self.assertIsInstance(ctx.exception.code, int, ctx.exception.code)
        self.assertEqual(ctx.exception.code, code)

    # ---- exists: 1 is reserved for a confirmed remote ENOENT ----

    def test_exists_remote_enoent_is_file_not_found_and_exits_1(self):
        exc = IOError(errno.ENOENT, "No such file or directory")
        self.assertIsInstance(exc, FileNotFoundError)  # pin paramiko's mapping
        self.sftp.stat_exc = exc
        self.assert_exit(["exists", "/tool/private/slug"], 1)

    def test_exists_string_only_enoent_falls_back_to_1(self):
        self.sftp.stat_exc = IOError("No such file or directory")  # errno None
        self.assert_exit(["exists", "/tool/private/slug"], 1)

    def test_present_errno_beats_message_text(self):
        # A server may word a permission denial "No such file or directory";
        # once an errno is present it is authoritative and must never be
        # overridden by the message (completion-review finding, P1).
        self.sftp.stat_exc = IOError(errno.EACCES, "No such file or directory")
        self.assert_exit(["exists", "/tool/private/slug"], 4)

    def test_exists_permission_denied_exits_4(self):
        exc = IOError(errno.EACCES, "Permission denied")
        self.assertIsInstance(exc, PermissionError)
        self.sftp.stat_exc = exc
        self.assert_exit(["exists", "/tool/private/slug"], 4)

    def test_exists_server_refusal_errno_none_exits_4(self):
        self.sftp.stat_exc = IOError("Failure")
        self.assert_exit(["exists", "/tool/private/slug"], 4)

    def test_exists_eoferror_exits_4(self):
        self.sftp.stat_exc = EOFError()
        self.assert_exit(["exists", "/tool/private/slug"], 4)

    def test_exists_ssh_exception_exits_4(self):
        self.sftp.stat_exc = FakeSSHException("Server connection dropped")
        self.assert_exit(["exists", "/tool/private/slug"], 4)

    def test_exists_ok_exits_cleanly_and_closes_transport(self):
        self.sftp.stat_map = {"/tool/private/slug/index.html": object()}
        out = io.StringIO()
        self.run_op(["exists", "/tool/private/slug"], stdout=out)
        self.assertTrue(self.transport.closed)  # finally ran even without SystemExit

    # ---- versions: ENOENT is an empty success; nothing else may be ----

    def test_versions_enoent_is_empty_success(self):
        self.sftp.listdir_exc = IOError(errno.ENOENT, "No such file or directory")
        out = io.StringIO()
        self.run_op(["versions", "/tool/private/slug"], stdout=out)
        self.assertEqual(out.getvalue(), "")

    def test_versions_failure_exits_4(self):
        self.sftp.listdir_exc = IOError("Failure")
        self.assert_exit(["versions", "/tool/private/slug"], 4)

    def test_versions_transport_death_exits_4(self):
        self.sftp.listdir_exc = FakeSSHException("Server connection dropped")
        self.assert_exit(["versions", "/tool/private/slug"], 4)

    def test_versions_prints_sorted_listing(self):
        self.sftp.listing = ["b.html", "a.html"]
        out = io.StringIO()
        self.run_op(["versions", "/tool/private/slug"], stdout=out)
        self.assertEqual(out.getvalue(), "a.html\nb.html\n")

    # ---- get: remote-only probe before the transfer (read-artifact.sh maps 1 to not-found) ----

    def test_get_remote_enoent_exits_1(self):
        self.assert_exit(["get", "/tool/private/slug/index.html", "/tmp/x"], 1)

    def test_get_remote_refusal_exits_4(self):
        self.sftp.stat_exc = IOError("Failure")
        self.assert_exit(["get", "/tool/private/slug/index.html", "/tmp/x"], 4)

    def test_get_local_write_error_is_not_not_found(self):
        self.sftp.stat_map = {"/remote/index.html": object()}
        self.sftp.get = lambda r, l: (_ for _ in ()).throw(PermissionError("local disk"))
        # In-process this must NOT surface as SystemExit(1); the __main__ guard
        # maps it to 4 at interpreter level (pinned by the subprocess tests).
        with self.assertRaises(PermissionError):
            self.run_op(["get", "/remote/index.html", "/tmp/x"])

    # ---- list: a missing visibility dir is skippable; a failure is not ----

    def test_list_missing_visibility_dirs_are_skipped(self):
        self.sftp.listdir_exc = IOError(errno.ENOENT, "No such file or directory")
        out = io.StringIO()
        self.run_op(["list", "/tool"], stdout=out)
        self.assertEqual(out.getvalue(), "")

    def test_list_failure_exits_4(self):
        self.sftp.listdir_exc = FakeSSHException("Server connection dropped")
        self.assert_exit(["list", "/tool"], 4)

    def test_list_prints_visibility_prefixed_names(self):
        self.sftp.listing = ["slug"]
        out = io.StringIO()
        self.run_op(["list", "/tool"], stdout=out)
        self.assertEqual(out.getvalue(), "private/slug\npublic/slug\n")

    # ---- delete: ENOENT is idempotent success; failures surface ----

    def test_delete_enoent_is_idempotent_success(self):
        self.sftp.listdir_exc = IOError(errno.ENOENT, "No such file or directory")
        self.run_op(["delete", "/tool/private/slug"])  # no SystemExit

    def test_delete_failure_exits_4(self):
        self.sftp.listdir_exc = IOError(errno.EACCES, "Permission denied")
        self.assert_exit(["delete", "/tool/private/slug"], 4)

    # ---- upload: chmod stays best-effort AFTER the artifact is live ----

    def test_upload_chmod_failure_is_tolerated(self):
        self.sftp.stat_map = {"": object()}  # mkdirs: root stat ok
        self.sftp.chmod = lambda p, m: (_ for _ in ()).throw(FakeSSHException("chmod refused"))
        self.run_op(["upload", __file__, "/tool/private/slug", "slug--1--x.html"])

    def test_upload_live_index_remove_absent_is_normal_first_publish(self):
        self.sftp.stat_map = {"": object()}
        self.run_op(["upload", __file__, "/tool/private/slug", "slug--1--x.html"])

    def test_upload_with_dash_skips_snapshot(self):
        puts = []
        self.sftp.stat_map = {"": object()}
        self.sftp.put = lambda local, remote: puts.append(remote)
        self.run_op(["upload", __file__, "/tool/private/slug", "-"])
        self.assertEqual(puts, ["/tool/private/slug/index.html.tmp"])

    def test_upload_file_atomic_and_delete_file_idempotent(self):
        puts, renames, removes, chmods = [], [], [], []
        self.sftp.stat_map = {"": object()}
        self.sftp.putfo = lambda flo, remote: puts.append((remote, flo.read()))
        self.sftp.chmod = lambda p, m: chmods.append((p, m))
        self.sftp.rename = lambda a, b: (renames.append((a, b)), self.sftp.stat_map.__setitem__(b, types.SimpleNamespace(st_size=len(puts[-1][1]))))
        self.sftp.remove = lambda p: removes.append(p)
        self.run_op(["upload_file", __file__, "/_history/tool/private/slug.bundle"])
        self.assertEqual(len(puts), 1)
        tmp_name = puts[0][0]
        self.assertTrue(tmp_name.startswith("/_history/tool/private/slug.bundle.tmp."))
        self.assertEqual(chmods, [(tmp_name, 0o600)])
        self.assertEqual(renames, [(tmp_name, "/_history/tool/private/slug.bundle")])
        self.run_op(["delete_file", "/_history/tool/private/slug.bundle"])
        self.assertIn("/_history/tool/private/slug.bundle", removes)

        # ENOENT on delete_file -> idempotent exit 0
        self.sftp.remove = lambda p: (_ for _ in ()).throw(IOError(errno.ENOENT, "No such file or directory"))
        self.run_op(["delete_file", "/_history/tool/private/missing.bundle"])

        # EACCES on delete_file -> exit 4
        self.sftp.remove = lambda p: (_ for _ in ()).throw(IOError(errno.EACCES, "Permission denied"))
        self.assert_exit(["delete_file", "/_history/tool/private/denied.bundle"], 4)

    def test_upload_file_backup_swap_restores_original_on_rename_failure(self):
        target = "/_history/tool/private/existing.bundle"
        files = {target: b"OLD_BUNDLE_DATA"}
        self.sftp.stat_map = {"": object(), target: types.SimpleNamespace(st_size=len(files[target]))}
        removes = []

        def _putfo(flo, remote):
            data = flo.read()
            files[remote] = data
            self.sftp.stat_map[remote] = types.SimpleNamespace(st_size=len(data))

        def _stat(p):
            if p not in self.sftp.stat_map:
                raise IOError(errno.ENOENT, "No such file or directory")
            return self.sftp.stat_map[p]

        def _rename(src, dst):
            if ".tmp." in src and dst == target:
                raise IOError("simulated rename failure")
            files[dst] = files.pop(src)
            self.sftp.stat_map[dst] = self.sftp.stat_map.pop(src)

        self.sftp.putfo = _putfo
        self.sftp.stat = _stat
        self.sftp.rename = _rename
        self.sftp.remove = lambda p: (removes.append(p), files.pop(p, None), self.sftp.stat_map.pop(p, None))
        self.sftp.posix_rename = lambda a, b: (_ for _ in ()).throw(IOError("unsupported"))

        with self.assertRaises(IOError):
            self.run_op(["upload_file", __file__, target])
        # Original bundle must be restored and never deleted prior to install
        self.assertEqual(files.get(target), b"OLD_BUNDLE_DATA")
        self.assertNotIn(target, removes)
        self.assertEqual([k for k in files if ".tmp." in k or ".bak." in k], [])

    def test_upload_file_prefers_posix_rename_and_rejects_bad_rfile(self):
        posix_renames = []
        file_len = os.path.getsize(__file__)
        self.sftp.stat_map = {"": object()}
        self.sftp.putfo = lambda flo, remote: None
        self.sftp.posix_rename = lambda a, b: (posix_renames.append((a, b)), self.sftp.stat_map.__setitem__(b, types.SimpleNamespace(st_size=file_len)))
        self.run_op(["upload_file", __file__, "/_history/tool/private/slug.bundle"])
        self.assertEqual(len(posix_renames), 1)
        self.assertTrue(posix_renames[0][0].startswith("/_history/tool/private/slug.bundle.tmp."))
        self.assertEqual(posix_renames[0][1], "/_history/tool/private/slug.bundle")
        self.assert_exit(["upload_file", __file__, "/_history/../evil.bundle"], 2)
        self.assert_exit(["delete_file", "/_history/dir/"], 2)

    def test_acquire_renew_and_release_lock_enforce_exclusivity_and_fencing(self):
        import io as _io
        import time as _time

        lockdir = "/_history/tool/private/slug.lock"
        dirs = {""}
        files = {}
        self.sftp.stat_map = {"": object()}

        def _stat(p):
            if p in dirs or p in files:
                return types.SimpleNamespace(st_size=len(files[p]) if p in files else 0, st_mtime=int(_time.time()))
            raise IOError(errno.ENOENT, "No such file or directory")

        def _mkdir(p):
            if p in dirs:
                raise IOError(errno.EEXIST, "exists")
            dirs.add(p)

        def _listdir(p):
            if p not in dirs:
                raise IOError(errno.ENOENT, "missing")
            prefix = p.rstrip("/") + "/"
            out = set()
            for k in list(files) + list(dirs):
                if k.startswith(prefix):
                    out.add(k[len(prefix):].split("/", 1)[0])
            return sorted(out)

        def _rename(src, dst):
            if src not in dirs and src not in files:
                raise IOError(errno.ENOENT, "missing")
            if dst in dirs or dst in files:
                raise IOError(errno.EEXIST, "exists")
            if src in dirs:
                dirs.remove(src)
                dirs.add(dst)
                prefix = src.rstrip("/") + "/"
                for k in [k for k in list(files) if k.startswith(prefix)]:
                    files[dst.rstrip("/") + "/" + k[len(prefix):]] = files.pop(k)
            else:
                files[dst] = files.pop(src)

        def _putfo(flo, p):
            files[p] = flo.read()

        def _getfo(p, flo):
            if p not in files:
                raise IOError(errno.ENOENT, "missing")
            flo.write(files[p])

        def _open(p, mode="r"):
            if mode == "r+" and p not in files:
                raise IOError(errno.ENOENT, "missing")

            class _Handle:
                def __enter__(self_h):
                    return self_h

                def __exit__(self_h, *exc):
                    return False

                def write(self_h, data):
                    files[p] = data

            return _Handle()

        def _remove(p):
            if p not in files:
                raise IOError(errno.ENOENT, "missing")
            files.pop(p)

        def _rmdir(p):
            if p not in dirs:
                raise IOError(errno.ENOENT, "missing")
            if _listdir(p):
                raise IOError(errno.ENOTEMPTY, "directory not empty")
            dirs.remove(p)

        self.sftp.stat = _stat
        self.sftp.mkdir = _mkdir
        self.sftp.listdir = _listdir
        self.sftp.rename = _rename
        self.sftp.putfo = _putfo
        self.sftp.getfo = _getfo
        self.sftp.open = _open
        self.sftp.remove = _remove
        self.sftp.rmdir = _rmdir

        # First acquire succeeds via stage + rename
        out = _io.StringIO()
        self.run_op(["acquire_lock", lockdir, "tok-A"], stdout=out)
        t_acq = int(out.getvalue().strip())
        self.assertIn(lockdir, dirs)
        self.assertIn(lockdir + "/owner.tok-A", files)
        self.assertEqual([d for d in dirs if ".stage." in d], [])

        # Second acquire conflicts (exit 5) and cleans up stage dir
        self.assert_exit(["acquire_lock", lockdir, "tok-B"], 5)
        self.assertEqual([d for d in dirs if ".stage." in d], [])

        # Renew succeeds while fresh and returns updated epoch
        out_r = _io.StringIO()
        self.run_op(["renew_lock", lockdir, "tok-A", str(t_acq)], stdout=out_r)
        self.assertGreaterEqual(int(out_r.getvalue().strip()), t_acq)

        # Renew fails closed once local lease age >= 270s
        self.assert_exit(["renew_lock", lockdir, "tok-A", str(int(_time.time()) - 275)], 5)

        # Wrong-token release leaves lock intact via POSIX ENOTEMPTY
        self.run_op(["release_lock", lockdir, "tok-B"])
        self.assertIn(lockdir, dirs)
        self.assertIn(lockdir + "/owner.tok-A", files)

        # Matching release cleans up lock + owner; re-release is idempotent
        self.run_op(["release_lock", lockdir, "tok-A"])
        self.assertNotIn(lockdir, dirs)
        self.assertNotIn(lockdir + "/owner.tok-A", files)
        self.run_op(["release_lock", lockdir, "tok-A"])

        # Expired owner.* (>300s) is reclaimed cleanly; fresh lock is refused
        old_epoch = int(_time.time()) - 600
        dirs.add(lockdir)
        files[lockdir + "/owner.dead"] = f"{old_epoch:010d}:dead\n".encode("utf-8")
        self.run_op(["acquire_lock", lockdir, "new-owner"])
        self.assertIn(lockdir + "/owner.new-owner", files)
        self.assertNotIn(lockdir + "/owner.dead", files)
        self.assert_exit(["acquire_lock", lockdir, "impostor"], 5)

        # Renew for lost token does NOT recreate owner file inside new owner's lock
        self.assert_exit(["renew_lock", lockdir, "tok-A", str(int(_time.time()))], 5)
        self.assertNotIn(lockdir + "/owner.tok-A", files)
        self.assertIn(lockdir + "/owner.new-owner", files)

        # Legacy expired nonce file is reclaimed cleanly
        files.pop(lockdir + "/owner.new-owner")
        files[lockdir + "/nonce"] = f"{old_epoch}:legacy-proc\n".encode("utf-8")
        self.run_op(["acquire_lock", lockdir, "after-legacy"])
        self.assertIn(lockdir + "/owner.after-legacy", files)
        self.assertNotIn(lockdir + "/nonce", files)

        # Empty abandoned lock dir (crash between rm and rmdir) is reclaimed cleanly
        files.pop(lockdir + "/owner.after-legacy")
        self.run_op(["acquire_lock", lockdir, "after-empty"])
        self.assertIn(lockdir + "/owner.after-empty", files)

    def test_get_rejects_oversized_remote_bundle_before_transfer(self):
        self.sftp.stat_map = {
            "/_history/tool/private/huge.bundle": types.SimpleNamespace(st_size=self.helper.MAX_BUNDLE_BYTES + 1)
        }
        called = []
        self.sftp.get = lambda r, l: called.append((r, l))
        self.assert_exit(["get", "/_history/tool/private/huge.bundle", "/tmp/x"], 4)
        self.assertEqual(called, [])

    def test_upload_file_rejects_oversized_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = os.path.join(tmp, "big.bundle")
            with open(big, "wb") as handle:
                handle.seek(self.helper.MAX_BUNDLE_BYTES)
                handle.write(b"\x00")
            self.assert_exit(["upload_file", big, "/_history/tool/private/big.bundle"], 4)
            sym = os.path.join(tmp, "sym.bundle")
            os.symlink(big, sym)
            self.assert_exit(["upload_file", sym, "/_history/tool/private/sym.bundle"], 4)

    # ---- usage / unknown op / guard ----

    def test_usage_exits_2(self):
        self.assert_exit([], 2)

    def test_unknown_op_exits_2(self):
        self.assert_exit("frobnicate /x".split(), 2)

    def test_outside_mcp_exits_10(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            del os.environ["ARTIFACT_SFTP_MCP_CALL"]
            self.assert_exit(["exists", "/x"], 10)


class ConnectContractTests(unittest.TestCase):
    """connect() itself: the worst exit-1 leaks lived here."""

    def setUp(self):
        self.helper = load_helper()
        fd, self.cfg_path = tempfile.mkstemp()
        with os.fdopen(fd, "w") as f:
            f.write("SFTP_HOST=h.example\nSFTP_USER=u\nSFTP_PASS=p\nSFTP_PORT=2222\n")
        cfg = mock.patch.object(self.helper, "CONFIG", self.cfg_path)
        cfg.start()
        self.addCleanup(cfg.stop)
        env = mock.patch.dict(os.environ, {"ARTIFACT_SFTP_MCP_CALL": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(_unlink_quiet, self.cfg_path)

    def fake_paramiko(self, transport_cls=None, host_check=None):
        if transport_cls is None:
            transport_cls = FakeTransport
        module = types.ModuleType("paramiko")

        class _HostKeys:
            def __init__(self, path):
                pass

            def check(self, lookup, key):
                return False if host_check == "mismatch" else True

        module.hostkeys = types.SimpleNamespace(HostKeys=_HostKeys)
        module.Transport = transport_cls
        module.SFTPClient = types.SimpleNamespace(
            from_transport=lambda t: FakeSFTP(stat_map={"": object()})
        )
        return module

    def run_connect_case(self, argv, fake_module):
        with mock.patch.dict(sys.modules, {"paramiko": fake_module}):
            with mock.patch.object(sys, "argv", ["sftp_helper.py"] + argv):
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()
        return ctx.exception.code

    def test_host_key_mismatch_exits_4_not_1(self):
        code = self.run_connect_case(
            ["exists", "/x"], self.fake_paramiko(host_check="mismatch")
        )
        self.assertIsInstance(code, int)
        self.assertEqual(code, 4)

    def test_dns_failure_exits_4(self):
        class _Dead(FakeTransport):
            def __init__(self, addr):
                raise OSError("name or service not known")

        code = self.run_connect_case(["exists", "/x"], self.fake_paramiko(_Dead))
        self.assertEqual(code, 4)

    def test_auth_failure_exits_4(self):
        class _AuthFail(FakeTransport):
            def auth_password(self, user, password):
                raise FakeSSHException("Authentication failed.")

        code = self.run_connect_case(["exists", "/x"], self.fake_paramiko(_AuthFail))
        self.assertEqual(code, 4)

    def test_missing_sftp_subsystem_exits_4(self):
        module = self.fake_paramiko()
        module.SFTPClient = types.SimpleNamespace(from_transport=lambda t: None)
        code = self.run_connect_case(["exists", "/x"], module)
        self.assertEqual(code, 4)


class SubprocessContractTests(unittest.TestCase):
    """Interpreter-level status: the guard at __main__ is what makes exit 1 rare."""

    def run_script(self, *argv, **env_over):
        env = {k: v for k, v in os.environ.items() if k != "ARTIFACT_SFTP_MCP_CALL"}
        env.update(env_over)
        return subprocess.run(
            [sys.executable, SCRIPT, *argv],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def test_outside_mcp_exits_10(self):
        proc = self.run_script("exists", "/x")
        self.assertEqual(proc.returncode, 10)

    def test_missing_config_exits_4_not_1(self):
        # A missing local config is a LOCAL failure. Before the G17 fix this
        # escaped as an unhandled FileNotFoundError -> status 1, which publish.sh
        # read as "the slug is genuinely absent".
        with tempfile.TemporaryDirectory() as home:
            proc = self.run_script(
                "exists", "/x", HOME=home, ARTIFACT_SFTP_MCP_CALL="1"
            )
        self.assertEqual(proc.returncode, 4, proc.stderr)

    def test_usage_exits_2_at_interpreter_level(self):
        with tempfile.TemporaryDirectory() as home:
            proc = self.run_script(HOME=home, ARTIFACT_SFTP_MCP_CALL="1")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
