#!/usr/bin/env python3
"""Per-project configuration profiles: a bound project uses only its own config,
an unbound one behaves exactly as before, and a broken binding never falls back.

The end-to-end cases run the real shell and Python helpers under a fake HOME
against an in-process HTTP server that stands in for S3.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from artifact_sftp_mcp import service as service_module  # noqa: E402
from artifact_sftp_mcp.service import ArtifactSftpService, CommandResult  # noqa: E402

SCRIPTS = ROOT / "skills/artifact-sftp/scripts"
READ = ROOT / "skills/artifact-sftp-read/scripts/read-artifact.sh"


class RecordingRunner:
    def __init__(self) -> None:
        self.kwargs: list[dict] = []

    def run(self, args, **kwargs) -> CommandResult:
        self.kwargs.append(kwargs)
        return CommandResult(args=tuple(args), returncode=3, stdout="", stderr="")

    @property
    def profiles(self) -> list[str | None]:
        return [kwargs.get("profile") for kwargs in self.kwargs]


class ProfileCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.config_root = self.home / ".config/artifact-sftp"
        self.config_root.mkdir(parents=True, mode=0o700)
        self.project = self.make_project("bound")
        self.other = self.make_project("other")
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        # An ambient value must never choose a destination.
        os.environ["ARTIFACT_SFTP_PROFILE"] = "ambient"

    def make_project(self, name: str) -> Path:
        project = self.base / name
        project.mkdir()
        (project / "doc.html").write_text(
            "<!doctype html><html><head><title>t</title></head><body>new</body></html>", encoding="utf-8"
        )
        return project

    def bind(self, *lines: str) -> None:
        path = self.config_root / "projects"
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        path.chmod(0o600)

    def write_config(self, profile: str | None, text: str = "STORAGE_DRIVER=s3\n") -> Path:
        directory = self.config_root if profile is None else self.config_root / "profiles" / profile
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        config = directory / "config"
        config.write_text(text, encoding="utf-8")
        config.chmod(0o600)
        return config

    def resolve(self, project: Path):
        """The profile name, None when unbound, or the error code."""
        found = ArtifactSftpService(plugin_root=ROOT, start_cwd=project)._config_profile(project, "publish")
        if isinstance(found, service_module.ServiceResponse):
            self.assertTrue(found.is_error)
            return f"error:{found.output.error.code}"
        return found

    def operations(self, project: Path, runner=None):
        service = ArtifactSftpService(plugin_root=ROOT, runner=runner, start_cwd=project)
        target = {"project_path": str(project), "slug": "doc", "tool": "claude"}
        return [
            service.setup_status(),
            service.publish(**target, source_path="doc.html", confirm=True),
            service.unpublish(**target, confirm=True),
            service.migrate(**target, confirm=True),
            service.read(project_path=str(project), reference="https://a.example/claude/private/doc/"),
        ]


class ResolutionTests(ProfileCase):
    def test_binding_covers_the_directory_and_the_deepest_one_wins(self) -> None:
        inner = self.project / "apps/inner"
        inner.mkdir(parents=True)
        sibling = self.make_project("bound-sibling")
        self.write_config("alpha")
        self.write_config("beta")
        self.bind("# comment", "", f"beta={inner}", f"alpha={self.project}")
        self.assertEqual(self.resolve(self.project), "alpha")
        self.assertEqual(self.resolve(self.project / "apps"), "alpha")
        self.assertEqual(self.resolve(inner), "beta")
        self.assertIsNone(self.resolve(self.other))
        self.assertIsNone(self.resolve(sibling))

    def test_binding_through_a_symlink_matches_the_real_directory(self) -> None:
        link = self.base / "link"
        link.symlink_to(self.project)
        self.write_config("alpha")
        self.bind(f"alpha={link}")
        self.assertEqual(self.resolve(self.project), "alpha")

    def test_a_symlinked_spelling_of_a_bound_subdirectory_stays_bound(self) -> None:
        inner = self.project / "apps/inner"
        inner.mkdir(parents=True)
        link = self.base / "shortcut"
        link.symlink_to(inner)
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        self.assertEqual(self.resolve(link), "alpha")

    def test_every_operation_passes_the_profile_only_when_bound(self) -> None:
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        runner = RecordingRunner()
        self.operations(self.project, runner)
        self.assertEqual(runner.profiles, ["alpha"] * 5)
        runner = RecordingRunner()
        self.operations(self.other, runner)
        self.assertEqual([set(kwargs) for kwargs in runner.kwargs], [{"cwd", "timeout"}] * 5)

    def test_unbound_child_argv_and_environment_are_unchanged(self) -> None:
        def captured() -> list[tuple]:
            calls = []

            def fake(argv, **kwargs):
                calls.append((argv, kwargs["env"], kwargs["cwd"], kwargs["timeout"]))
                return subprocess.CompletedProcess(argv, 3, "", "")

            with mock.patch.object(service_module.subprocess, "run", fake):
                self.operations(self.other)
            return calls

        without_file = captured()
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        self.assertEqual(captured(), without_file)
        self.assertEqual(len(without_file), 5)
        for _, env, _, _ in without_file:
            self.assertNotIn("ARTIFACT_SFTP_PROFILE", env)
        publish = str(SCRIPTS / "publish.sh")
        self.assertEqual(
            without_file[1][0],
            ("bash", publish, "--slug", "doc", "--tool", "claude", str(self.other / "doc.html")),
        )

    def test_broken_bindings_fail_closed_for_every_operation(self) -> None:
        broken = "error:config_profile_invalid"
        good = f"alpha={self.project}"
        self.write_config("alpha")
        for line in (
            "no separator",
            f"../../evil={self.project}",
            f"Upper={self.project}",
            f"={self.project}",
            "alpha=relative/dir",
            "alpha=",
            f"alpha={self.project} ",
            f"beta={self.project}",
        ):
            with self.subTest(line=line):
                self.bind(good, line)
                self.assertEqual(self.resolve(self.project), broken)

        self.bind(good)
        self.assertEqual(self.resolve(self.project), "alpha")
        config = self.config_root / "profiles/alpha/config"
        with self.subTest("config mode"):
            config.chmod(0o644)
            self.assertEqual(self.resolve(self.project), broken)
            self.assertIsNone(self.resolve(self.other))
            config.chmod(0o600)
        with self.subTest("bindings writable by others"):
            (self.config_root / "projects").chmod(0o666)
            self.assertEqual(self.resolve(self.project), broken)
            (self.config_root / "projects").chmod(0o600)
        with self.subTest("config symlink"):
            real = config.with_name("real")
            config.rename(real)
            config.symlink_to(real)
            response = ArtifactSftpService(plugin_root=ROOT, start_cwd=self.project)._config_profile(
                self.project, "publish"
            )
            self.assertTrue(isinstance(response, service_module.ServiceResponse))
            self.assertIn("config", response.output.error.message)
            self.assertNotIn("directory", response.output.error.message)
            config.unlink()
        with self.subTest("config missing"):
            runner = RecordingRunner()
            for response in self.operations(self.project, runner):
                self.assertTrue(response.is_error)
                self.assertEqual(response.output.error.code, "config_profile_invalid")
                self.assertIn("alpha", response.output.error.message)
            self.assertEqual(runner.kwargs, [])
        with self.subTest("profile directory symlink"):
            real.rename(config)
            config.parent.rename(self.config_root / "moved")
            config.parent.symlink_to(self.config_root / "moved")
            self.assertEqual(self.resolve(self.project), broken)
        with self.subTest("bindings symlink"):
            (self.config_root / "projects").unlink()
            (self.config_root / "projects").symlink_to(self.base / "nowhere")
            self.assertEqual(self.resolve(self.project), broken)

    def test_profile_directory_must_be_private(self) -> None:
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        directory = self.config_root / "profiles/alpha"
        directory.chmod(0o755)
        self.addCleanup(directory.chmod, 0o700)
        self.assertEqual(self.resolve(self.project), "error:config_profile_invalid")

    def test_a_binding_must_name_a_directory(self) -> None:
        self.write_config("alpha")
        afile = self.base / "notadir"
        afile.write_text("x", encoding="utf-8")
        self.bind(f"alpha={self.project}", f"beta={afile}")
        self.assertEqual(self.resolve(self.project), "error:config_profile_invalid")

    def test_an_unreadable_ancestor_fails_closed(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        locked = self.project / "locked"
        inner = locked / "inner"
        inner.mkdir(parents=True)
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o700)
        self.assertEqual(self.resolve(inner), "error:config_profile_invalid")

    def test_an_uncheckable_directory_fails_closed_for_every_project(self) -> None:
        loop = self.base / "loop"
        loop.symlink_to(loop)
        self.write_config("alpha")
        self.bind(f"alpha={self.project}", f"beta={loop}")
        self.assertEqual(self.resolve(self.project), "error:config_profile_invalid")
        self.assertEqual(self.resolve(self.other), "error:config_profile_invalid")

    def test_blank_lines_and_a_byte_order_mark_are_ignored(self) -> None:
        self.write_config("alpha")
        self.bind(f"\ufeffalpha={self.project}", "  ", "\t")
        self.assertEqual(self.resolve(self.project), "alpha")
        self.assertIsNone(self.resolve(self.other))

    def test_publish_refuses_a_source_owned_by_another_profile(self) -> None:
        inner = self.project / "inner"
        inner.mkdir()
        (inner / "doc.html").write_text("<html></html>", encoding="utf-8")
        self.write_config("alpha")
        self.write_config("beta")

        def publish(project: Path, source: str):
            runner = RecordingRunner()
            response = ArtifactSftpService(plugin_root=ROOT, runner=runner, start_cwd=project).publish(
                project_path=str(project), source_path=source, slug="doc", tool="claude", confirm=True
            )
            return response.output.error.code, runner.profiles

        refused = ("config_profile_conflict", [])
        self.bind(f"alpha={self.project}", f"beta={inner}")
        self.assertEqual(publish(self.base, "bound/doc.html"), refused)
        self.assertEqual(publish(self.project, "inner/doc.html"), refused)
        self.assertEqual(publish(inner, "doc.html")[1], ["beta"])
        self.bind(f"alpha={self.project}")
        self.assertEqual(publish(self.project, "inner/doc.html")[1], ["alpha"])


class WorktreeTests(ProfileCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_config("alpha")
        self.bind(f"alpha={self.project}")
        self.git(self.project, "init", "-q")
        self.git(self.project, "add", ".")
        self.git(self.project, "commit", "-q", "-m", "x")
        self.worktree = self.base / "elsewhere"
        self.git(self.project, "worktree", "add", "-q", "--detach", str(self.worktree))

    def git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=cwd, check=True, capture_output=True,
        )

    def test_linked_worktree_follows_the_main_checkout(self) -> None:
        nested = self.worktree / "docs"
        nested.mkdir()
        self.assertEqual(self.resolve(self.worktree), "alpha")
        self.assertEqual(self.resolve(nested), "alpha")

    def test_relative_pointers_and_a_bound_subdirectory(self) -> None:
        admin = self.project / ".git/worktrees/elsewhere"
        (self.worktree / ".git").write_text(f"gitdir: {os.path.relpath(admin, self.worktree)}\n")
        (admin / "gitdir").write_text(f"{os.path.relpath(self.worktree / '.git', admin)}\n")
        self.assertEqual(self.resolve(self.worktree), "alpha")
        for root in (self.project, self.worktree):
            (root / "app").mkdir()
        self.write_config("beta")
        self.bind(f"beta={self.project / 'app'}")
        self.assertEqual(self.resolve(self.worktree / "app"), "beta")
        self.assertIsNone(self.resolve(self.worktree))

    def test_worktree_inside_its_main_checkout_reaches_a_deeper_binding(self) -> None:
        nested = self.project / ".claude/worktrees/x"
        self.git(self.project, "worktree", "add", "-q", "--detach", str(nested))
        for root in (self.project, nested):
            (root / "app").mkdir()
        self.write_config("beta")
        self.write_config("gamma")
        lines = (f"alpha={self.project}", f"beta={self.project / 'app'}")
        self.bind(*lines)
        self.assertEqual(self.resolve(nested / "app"), "beta")
        self.assertEqual(self.resolve(nested), "alpha")
        # A binding on the worktree itself still wins.
        self.bind(*lines, f"gamma={nested}")
        self.assertEqual(self.resolve(nested / "app"), "gamma")

    def test_moved_worktree_is_refused_until_repaired(self) -> None:
        moved = self.base / "moved"
        self.worktree.rename(moved)
        runner = RecordingRunner()
        for response in self.operations(moved, runner):
            self.assertTrue(response.is_error)
            self.assertEqual(response.output.error.code, "config_profile_worktree_stale")
        self.assertEqual(runner.kwargs, [])
        self.bind(f"alpha={self.project}", f"beta={moved}")
        self.write_config("beta")
        self.assertEqual(self.resolve(moved), "beta")
        self.bind(f"alpha={self.project}")
        self.git(moved, "worktree", "repair")
        self.assertEqual(self.resolve(moved), "alpha")

    def test_a_worktree_record_with_a_nul_byte_fails_closed(self) -> None:
        admin = self.project / ".git/worktrees/elsewhere"
        (admin / "gitdir").write_bytes(b"/x\x00/.git")
        self.assertEqual(self.resolve(self.worktree), "error:config_profile_worktree_stale")

    def test_unreadable_worktree_record_fails_closed(self) -> None:
        admin = self.project / ".git/worktrees/elsewhere"
        (admin / "gitdir").write_bytes(b"\xff\xfe")
        self.assertEqual(self.resolve(self.worktree), "error:config_profile_worktree_stale")

    def test_forged_pointer_does_not_bind(self) -> None:
        # The target is a real, live entry of the bound repository.
        genuine = self.worktree / ".git"
        (self.other / ".git").write_bytes(genuine.read_bytes())
        self.assertEqual(self.resolve(self.other), "error:config_profile_worktree_stale")
        # A hard link is the same file, but the directory is still not the worktree.
        (self.other / ".git").unlink()
        os.link(genuine, self.other / ".git")
        self.assertEqual(self.resolve(self.other), "error:config_profile_worktree_stale")
        (self.other / ".git").unlink()
        (self.other / ".git").write_text(f"gitdir: {self.project / '.git'}\n")
        self.assertIsNone(self.resolve(self.other))

    def test_forged_main_checkout_cannot_symlink_to_a_bound_project(self) -> None:
        admin = self.other / "main/.git/worktrees/x"
        admin.mkdir(parents=True)
        (admin / "gitdir").write_text(f"{self.other / '.git'}\n")
        (self.other / ".git").write_text(f"gitdir: {admin}\n")
        (self.other / "sub").mkdir()
        (self.other / "main/sub").symlink_to(self.project)
        self.assertIsNone(self.resolve(self.other / "sub"))


class ScriptTests(ProfileCase):
    def run_script(self, *argv: object, profile: str | None = None) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": os.environ["PATH"],
            "ARTIFACT_SFTP_MCP_CALL": "1",
            "ARTIFACT_SFTP_PYTHON": sys.executable,
        }
        if profile is not None:
            env["ARTIFACT_SFTP_PROFILE"] = profile
        return subprocess.run(
            [str(arg) for arg in argv], env=env, cwd=self.project, capture_output=True, text=True, timeout=60
        )

    def test_scripts_reject_an_unsafe_name_themselves(self) -> None:
        # A readable config at the traversal target: only the name check can stop it.
        self.write_config("alpha")
        self.write_config(None)
        doc = self.project / "doc.html"
        reference = "https://a.example/claude/private/doc/"
        for name in ("..", "../..", "alpha/../alpha", "alpha\n", ""):
            for argv, code in (
                (("bash", SCRIPTS / "publish.sh", "--slug", "doc", "--dry-run", doc), 3),
                (("bash", SCRIPTS / "setup.sh", "--status"), 2),
                (("bash", READ, reference), 3),
                # Never 1, which these helpers reserve for "the object is absent".
                ((sys.executable, SCRIPTS / "s3_helper.py", "exists", "x"), 4),
                ((sys.executable, SCRIPTS / "sftp_helper.py", "exists", "x"), 4),
                ((sys.executable, SCRIPTS / "migrate_history.py", "--project-path", self.project), 3),
            ):
                with self.subTest(name=name, script=Path(argv[1]).name):
                    result = self.run_script(*argv, profile=name)
                    self.assertEqual(result.returncode, code, result.stderr)
                    self.assertIn("invalid ARTIFACT_SFTP_PROFILE name", result.stdout + result.stderr)

    def test_python_helpers_select_the_config_path(self) -> None:
        code = (
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import s3_helper, sftp_helper, migrate_history as m\n"
            "print(s3_helper.CONFIG, sftp_helper.CONFIG, m.CONFIG_PATH, sep='\\n')\n"
        )
        for profile, expected in ((None, "config"), ("alpha", "profiles/alpha/config")):
            result = self.run_script(sys.executable, "-B", "-c", code, profile=profile)
            self.assertEqual(result.stdout.splitlines(), [str(self.config_root / expected)] * 3, result.stderr)

    def test_known_hosts_path_must_be_absolute(self) -> None:
        text = "STORAGE_DRIVER=s3\nKNOWN_HOSTS=pinned/known_hosts\n"  # pragma: allowlist secret
        self.write_config(None, text)
        self.write_config("alpha", text)
        invalid = "config: invalid or unsafe line"
        self.assertIn(invalid, self.run_script("bash", SCRIPTS / "setup.sh", "--status").stdout)
        bound = self.run_script("bash", SCRIPTS / "setup.sh", "--status", profile="alpha")
        self.assertIn(invalid, bound.stdout)

    def test_sftp_profile_reads_its_known_hosts_path(self) -> None:
        kh = self.base / "profile_known_hosts"
        kh.write_text("not a key\n", encoding="utf-8")
        kh.chmod(0o600)
        text = (
            "STORAGE_DRIVER=sftp\nSFTP_HOST=a.invalid\nSFTP_USER=u\nSFTP_PORT=22\n"
            "REMOTE_DIR=/files\nPUBLIC_BASE_URL=https://a.invalid\nDEFAULT_TOOL=claude\n"
            "SFTP_PASS=fake\n"  # pragma: allowlist secret
            f"KNOWN_HOSTS={kh}\n"
        )
        self.write_config("alpha", text)
        stdout = self.run_script("bash", SCRIPTS / "setup.sh", "--status", profile="alpha").stdout
        self.assertIn("known_hosts: malformed key data", stdout)

    def test_a_profile_config_may_be_read_only(self) -> None:
        config = self.write_config("alpha")
        config.chmod(0o400)
        stdout = self.run_script("bash", SCRIPTS / "setup.sh", "--status", profile="alpha").stdout
        self.assertIn("config: present (mode 400)", stdout)

    def test_setup_under_a_profile_takes_only_status(self) -> None:
        self.write_config("alpha")
        result = self.run_script("bash", SCRIPTS / "setup.sh", "--status", "--driver", "s3", profile="alpha")
        self.assertEqual(result.returncode, 2)
        self.assertIn("only supports --status", result.stderr)

    def test_setup_under_a_profile_never_writes(self) -> None:
        result = self.run_script("bash", SCRIPTS / "setup.sh", "--driver", "s3", profile="alpha")
        self.assertEqual(result.returncode, 2)
        self.assertIn("only supports --status", result.stderr)

    def test_status_accepts_a_known_hosts_path_only_in_a_profile(self) -> None:
        text = "STORAGE_DRIVER=s3\nKNOWN_HOSTS=/pinned/known_hosts\n"  # pragma: allowlist secret
        self.write_config(None, text)
        self.write_config("alpha", text)
        invalid = "config: invalid or unsafe line"
        self.assertIn(invalid, self.run_script("bash", SCRIPTS / "setup.sh", "--status").stdout)
        bound = self.run_script("bash", SCRIPTS / "setup.sh", "--status", profile="alpha")
        self.assertIn("config: present", bound.stdout)
        self.assertNotIn(invalid, bound.stdout)


class EndToEndTests(ProfileCase):
    """Real adapter, real scripts, fake HOME; the bucket name shows which config was read."""

    LIVE = "<!doctype html><html><body>live in {}</body></html>"

    def setUp(self) -> None:
        super().setUp()
        self.requests: list[tuple[str, str]] = []
        case = self

        class Storage(BaseHTTPRequestHandler):
            def answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                bucket, _, key = self.path.partition("?")[0].lstrip("/").partition("/")
                case.requests.append((self.command, bucket))
                body = b""
                if key == "claude/public/doc/index.html":
                    body = case.LIVE.format(bucket).encode()
                elif "list-type=2" in self.path:
                    body = b"<ListBucketResult/>"
                found = self.command in ("GET", "HEAD") and body
                self.send_response(200 if found else 404 if self.command in ("GET", "HEAD") else 500)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"1"')
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_HEAD = do_PUT = do_DELETE = answer

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Storage)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for profile, bucket in ((None, "global-bucket"), ("alpha", "alpha-bucket")):
            self.write_config(
                profile,
                "STORAGE_DRIVER=s3\n"
                f"S3_ENDPOINT=http://127.0.0.1:{server.server_port}\n"
                f"S3_BUCKET={bucket}\n"
                "S3_ACCESS_KEY_ID=fake-id\n"
                "S3_SECRET_ACCESS_KEY=fake\n"  # pragma: allowlist secret
                "PUBLIC_BASE_URL=https://a.invalid\n"
                f"DEFAULT_TOOL={'codex' if profile is None else 'claude'}\n",
            )
        self.bind(f"alpha={self.project}")
        self.cache = self.home / ".cache/artifact-sftp"

    def read(self, project: Path) -> dict:
        response = ArtifactSftpService(plugin_root=ROOT, start_cwd=project).read(
            project_path=str(project), reference="https://a.invalid/claude/public/doc/"
        )
        self.assertFalse(response.is_error, response.output)
        return response.output.result

    def publish_reaches_upload(self, project: Path) -> bool:
        self.requests.clear()
        response = ArtifactSftpService(plugin_root=ROOT, start_cwd=project).publish(
            project_path=str(project), source_path="doc.html", slug="doc", tool="claude",
            visibility="public", confirm=True, confirm_public=True,
        )
        # The fake storage refuses every write, so a publish stops at exit 5 either way.
        self.assertEqual(response.output.exit_code, 5, response.output)
        return any(method == "PUT" for method, _ in self.requests)

    def test_status_reports_the_start_directory(self) -> None:
        bound = ArtifactSftpService(plugin_root=ROOT, start_cwd=self.project).setup_status().output.result
        self.assertEqual((bound["config_profile"], bound["default_tool"]), ("alpha", "claude"))
        self.assertEqual(bound["profile"], "legacy")
        unbound = ArtifactSftpService(plugin_root=ROOT, start_cwd=self.other).setup_status().output.result
        self.assertEqual(unbound["default_tool"], "codex")
        self.assertNotIn("config_profile", unbound)

    def test_connection_check_uses_the_profile(self) -> None:
        for project, bucket in ((self.project, "alpha-bucket"), (self.other, "global-bucket")):
            self.requests.clear()
            service = ArtifactSftpService(plugin_root=ROOT, start_cwd=project)
            service._verify_connection("claude", service._config_profile(project, "setup_status"))
            self.assertEqual({used for _, used in self.requests}, {bucket})

    def test_read_uses_the_profile_destination_and_cache(self) -> None:
        for project, bucket, cache in (
            (self.project, "alpha-bucket", self.cache / "profiles/alpha/remote-s3"),
            (self.other, "global-bucket", self.cache / "remote-s3"),
        ):
            self.requests.clear()
            result = self.read(project)
            self.assertEqual(result["content"], self.LIVE.format(bucket))
            self.assertEqual(result["archive_path"], str(cache / "claude/public/doc/index.html"))
            self.assertEqual(result["source"], "remote_s3")
            self.assertEqual({used for _, used in self.requests}, {bucket})

    def test_publish_custody_uses_the_profile_cache_and_list(self) -> None:
        # Global custody records, even with the exact live bytes, prove nothing here.
        stale = self.cache / "remote-s3/claude/public/doc/index.html"
        stale.parent.mkdir(parents=True)
        stale.write_text(self.LIVE.format("alpha-bucket"), encoding="utf-8")
        (self.config_root / "published.list").write_text("claude/public/doc\n")
        self.assertFalse(self.publish_reaches_upload(self.project))

        self.read(self.project)
        self.assertTrue(self.publish_reaches_upload(self.project))
        self.assertEqual({bucket for _, bucket in self.requests}, {"alpha-bucket"})

        (self.cache / "profiles/alpha/remote-s3/claude/public/doc/index.html").unlink()
        self.assertFalse(self.publish_reaches_upload(self.project))
        (self.config_root / "profiles/alpha/published.list").write_text("claude/public/doc\n")
        self.assertTrue(self.publish_reaches_upload(self.project))

        # The unbound project still honours the global list.
        self.assertTrue(self.publish_reaches_upload(self.other))
        self.assertEqual({bucket for _, bucket in self.requests}, {"global-bucket"})

    def test_migrate_helpers_inherit_the_profile(self) -> None:
        for project, bucket in ((self.project, "alpha-bucket"), (self.other, "global-bucket")):
            archive = project / "docs/artifacts/claude/public/doc"
            archive.mkdir(parents=True)
            (archive / "index.html").write_text("<html>1</html>")
            (archive / "doc--1--20260810T120000Z.html").write_text("<html>1</html>")
            self.requests.clear()
            ArtifactSftpService(plugin_root=ROOT, start_cwd=project).migrate(
                project_path=str(project), slug="doc", tool="claude", confirm=True, confirm_public=True
            )
            self.assertEqual({used for _, used in self.requests}, {bucket})


if __name__ == "__main__":
    unittest.main()
