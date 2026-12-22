#!/usr/bin/env python3
"""Offline MCP contract tests for Artifact SFTP's local stdio adapter."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from mcp import Client


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from artifact_sftp_mcp.server import build_server  # noqa: E402
from artifact_sftp_mcp.service import (  # noqa: E402
    ArtifactSftpService,
    CommandResult,
    HISTORY_BUNDLE_PATH_RE,
    READ_BACK_RE,
    SNAPSHOT_PATH_RE,
    _posix_to_win,
)


class FakeRunner:
    def __init__(self, *results: CommandResult) -> None:
        self.results = list(results)
        self.calls: list[tuple[tuple[str, ...], Path, float]] = []

    def run(self, args: list[str] | tuple[str, ...], *, cwd: Path, timeout: float) -> CommandResult:
        self.calls.append((tuple(args), cwd, timeout))
        if not self.results:
            raise AssertionError(f"unexpected command: {args}")
        return self.results.pop(0)


def command_result(returncode: int, *, stdout: str = "", stderr: str = "") -> CommandResult:
    return CommandResult(args=(), returncode=returncode, stdout=stdout, stderr=stderr)


def make_project(base: Path) -> tuple[Path, Path, Path, Path]:
    project = base / "project"
    project.mkdir()
    source = project / "report.html"
    source.write_text("<!doctype html><html><body>source</body></html>", encoding="utf-8")
    archive = project / "docs/artifacts/codex/private/report"
    archive.mkdir(parents=True)
    current = archive / "index.html"
    current.write_text("<html><body>สวัสดี from local archive</body></html>", encoding="utf-8")
    snapshot = archive / "report--1--20260810T120000Z.html"
    snapshot.write_bytes(current.read_bytes())
    return project, source, current, snapshot


class ProfileStatusRegressionTests(unittest.TestCase):
    """v1 profile status must parse without crashing (regression: PROFILE_V1_RE
    had no capture group while _first_match calls group(1), so every v1 setup
    status raised IndexError and the MCP surface reported a broken config)."""

    def test_v1_profile_status_lines_parse(self) -> None:
        from artifact_sftp_mcp import service as svc_mod

        self.assertIsNotNone(
            svc_mod.PROFILE_V1_RE.fullmatch("profile version: v1 project namespace")
        )
        self.assertEqual(
            svc_mod.ArtifactSftpService._first_match(
                ["storage driver: s3", "profile version: v1 project namespace"],
                svc_mod.PROFILE_V1_RE,
            ),
            "profile version: v1 project namespace",
        )

    def test_legacy_status_has_no_v1_match(self) -> None:
        from artifact_sftp_mcp import service as svc_mod

        self.assertIsNone(
            svc_mod.ArtifactSftpService._first_match(
                ["profile: legacy (/tool/ layout)"], svc_mod.PROFILE_V1_RE
            )
        )


class ArtifactSftpMcpTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, server, name: str, arguments: dict):
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    async def test_tool_catalog_uses_only_safe_v1_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            server = build_server(
                ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project)
            )
            async with Client(server) as client:
                listing = await client.list_tools()

        tools = {tool.name: tool for tool in listing.tools}
        self.assertEqual(
            set(tools),
            {
                "artifact_sftp_status",
                "artifact_sftp_setup",
                "artifact_sftp_publish",
                "artifact_sftp_unpublish",
                "artifact_sftp_read",
                "artifact_sftp_list",
                "artifact_sftp_migrate",
            },
        )
        publish_properties = tools["artifact_sftp_publish"].input_schema["properties"]
        self.assertNotIn("allow_sensitive", publish_properties)
        self.assertNotIn("force", publish_properties)
        self.assertNotIn("password", publish_properties)
        self.assertNotIn("secret", publish_properties)
        unpublish_properties = tools["artifact_sftp_unpublish"].input_schema["properties"]
        self.assertNotIn("force", unpublish_properties)
        self.assertNotIn("password", unpublish_properties)
        self.assertTrue(tools["artifact_sftp_unpublish"].annotations.destructive_hint)
        self.assertNotIn("reconfigure", tools["artifact_sftp_setup"].input_schema["properties"])
        self.assertIn("verify_connection", tools["artifact_sftp_status"].input_schema["properties"])
        self.assertIn("verify_connection", tools["artifact_sftp_setup"].input_schema["properties"])
        self.assertEqual(
            tools["artifact_sftp_status"].input_schema["properties"]["verify_connection"]["type"],
            "boolean",
        )
        self.assertEqual(
            tools["artifact_sftp_setup"].input_schema["properties"]["verify_connection"]["type"],
            "boolean",
        )
        self.assertTrue(tools["artifact_sftp_read"].annotations.read_only_hint)
        self.assertTrue(tools["artifact_sftp_list"].annotations.read_only_hint)
        self.assertTrue(tools["artifact_sftp_publish"].annotations.open_world_hint)
        self.assertTrue(tools["artifact_sftp_unpublish"].annotations.open_world_hint)
        self.assertTrue(tools["artifact_sftp_status"].annotations.open_world_hint)
        self.assertTrue(tools["artifact_sftp_setup"].annotations.open_world_hint)
        self.assertTrue(tools["artifact_sftp_migrate"].annotations.destructive_hint)
        self.assertTrue(tools["artifact_sftp_migrate"].annotations.open_world_hint)
        self.assertIn("artifact_sftp_migrate", server.instructions)
        self.assertIn("history.bundle", server.instructions)

    async def test_tool_names_satisfy_host_identifier_and_length_rules(self) -> None:
        # Antigravity validates exposed names as ``mcp_<serverName>_<tool>``
        # against ``^[a-zA-Z0-9_-]{1,64}$`` verbatim (dots are rejected).
        # Claude Code exposes plugin MCP tools as
        # ``mcp__plugin_<plugin>_<server>__<tool>`` (<= 64 chars for OpenAI-style
        # model gateways).
        valid_re = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
        antigravity_prefix = "mcp_artifact-sftp_artifact-sftp_"
        claude_prefix = "mcp__plugin_artifact-sftp_artifact-sftp__"
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            server = build_server(
                ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project)
            )
            async with Client(server) as client:
                listing = await client.list_tools()

        self.assertTrue(listing.tools)
        invalid = []
        for tool in listing.tools:
            for candidate in (
                tool.name,
                antigravity_prefix + tool.name,
                claude_prefix + tool.name,
            ):
                if not valid_re.fullmatch(candidate):
                    invalid.append((candidate, len(candidate)))
        self.assertEqual(invalid, [])

    async def test_publish_requires_confirmation_without_starting_a_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "confirmation_required")
        self.assertEqual(fake.calls, [])

    async def test_public_publish_requires_its_own_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                    "visibility": "public",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "public_confirmation_required")
        self.assertEqual(fake.calls, [])

    async def test_publish_parses_the_stable_success_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, current, snapshot = make_project(Path(temp))
            fake = FakeRunner(
                command_result(
                    0,
                    stdout="https://artifacts.example/codex/private/report/\n",
                    stderr=(
                        f"read-back: {current}\n"
                        f"snapshot: {snapshot}\n"
                        "published v1 (snapshot: report--1--20260810T120000Z.html)\n"
                    ),
                )
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": "report.html",
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["url"], "https://artifacts.example/codex/private/report/")
        self.assertEqual(result["read_back_path"], str(current.resolve()))
        self.assertEqual(result["snapshot_path"], str(snapshot.resolve()))
        self.assertEqual(result["verification"]["privacy"], "protected")
        argv = fake.calls[0][0]
        self.assertEqual(argv[:6], ("bash", str(ROOT / "skills/artifact-sftp/scripts/publish.sh"), "--slug", "report", "--tool", "codex"))
        self.assertNotIn("--allow-sensitive", argv)
        self.assertNotIn("--force", argv)

    async def test_publish_parses_bundle_success_contract_without_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, current, snapshot = make_project(Path(temp))
            snapshot.unlink()
            bundle = current.parent / "history.bundle"
            bundle.write_bytes(b"fake-bundle-bytes")
            fake = FakeRunner(
                command_result(
                    0,
                    stdout="https://artifacts.example/codex/private/report/\n",
                    stderr=(
                        f"read-back: {current}\n"
                        f"history-bundle: {bundle}\n"
                        "published v2 (bundle: history.bundle)\n"
                    ),
                )
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": "report.html",
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["read_back_path"], str(current.resolve()))
        self.assertEqual(result["history_bundle_path"], str(bundle.resolve()))
        self.assertIsNone(result["snapshot_path"])
        self.assertIsNone(result["snapshot_filename"])

    async def test_publish_rejects_history_bundle_outside_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, current, _ = make_project(Path(temp))
            outside = Path(temp) / "history.bundle"
            outside.write_bytes(b"fake-bundle")
            fake = FakeRunner(
                command_result(
                    0,
                    stdout="https://artifacts.example/codex/private/report/\n",
                    stderr=(
                        f"read-back: {current}\n"
                        f"history-bundle: {outside}\n"
                        "published v1 (bundle: history.bundle)\n"
                    ),
                )
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "archive_outside_project")

    async def test_publish_resolves_workspace_project_and_expects_project_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            archive = project / "docs/artifacts/apollo/private/report"
            archive.mkdir(parents=True)
            current = archive / "index.html"
            current.write_text("<html><body>apollo current</body></html>", encoding="utf-8")
            snapshot = archive / "report--1--20260810T120000Z.html"
            snapshot.write_bytes(current.read_bytes())
            (project / ".artifact-sftp.json").write_text('{"project": "apollo"}', encoding="utf-8")
            fake = FakeRunner(
                command_result(
                    0,
                    stdout="https://artifacts.example/apollo/private/report/\n",
                    stderr=(
                        f"read-back: {current}\n"
                        f"snapshot: {snapshot}\n"
                        "published v1 (snapshot: report--1--20260810T120000Z.html)\n"
                    ),
                )
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": "report.html",
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["project"], "apollo")
        self.assertEqual(result["url"], "https://artifacts.example/apollo/private/report/")
        argv = fake.calls[0][0]
        self.assertIn("--project", argv)
        self.assertEqual(argv[argv.index("--project") + 1], "apollo")

    async def test_publish_project_argument_conflicts_with_workspace_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            (project / ".artifact-sftp.json").write_text('{"project": "apollo"}', encoding="utf-8")
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                    "project": "beta",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "project_conflict")
        self.assertEqual(fake.calls, [])

    async def test_publish_rejects_malformed_workspace_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            (project / ".artifact-sftp.json").write_text('{"project": 42}', encoding="utf-8")
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "workspace_project_invalid")
        self.assertEqual(fake.calls, [])

    async def test_publish_maps_publisher_project_refusals_to_codes(self) -> None:
        cases = [
            ("project is required in a v1 profile (PROFILE_VERSION=2)", "project_required"),
            ("--project requires a v1 profile (PROFILE_VERSION=2 in the config)", "project_unsupported_in_legacy_profile"),
            ("reserved project id 'codex' — while legacy artifacts coexist", "reserved_project_id"),
            ("invalid project 'Bad_Name'", "invalid_project"),
        ]
        for stderr_line, expected_code in cases:
            with tempfile.TemporaryDirectory() as temp:
                project, source, _, _ = make_project(Path(temp))
                fake = FakeRunner(command_result(2, stderr=f"ERROR: {stderr_line}\n"))
                server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
                response = await self.call(
                    server,
                    "artifact_sftp_publish",
                    {
                        "project_path": str(project),
                        "source_path": str(source),
                        "slug": "report",
                        "tool": "codex",
                        "project": "apollo",
                        "confirm": True,
                    },
                )
            self.assertTrue(response.is_error, stderr_line)
            self.assertEqual(response.structured_content["error"]["code"], expected_code, stderr_line)

    async def test_unpublish_passes_resolved_project_to_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            fake = FakeRunner(command_result(0, stdout="", stderr=""))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_unpublish",
                {
                    "project_path": str(project),
                    "slug": "report",
                    "tool": "codex",
                    "project": "apollo",
                    "confirm": True,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["project"], "apollo")
        argv = fake.calls[0][0]
        self.assertIn("--project", argv)
        self.assertEqual(argv[argv.index("--project") + 1], "apollo")

    async def test_list_inventory_reports_project_namespaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            v1archive = project / "docs/artifacts/apollo/private/brief"
            v1archive.mkdir(parents=True)
            (v1archive / "index.html").write_text("<html>v1</html>", encoding="utf-8")
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        by_project = {item["project"]: item for item in result["artifacts"]}
        self.assertEqual(by_project["codex"]["tool"], "codex")  # legacy namespace
        self.assertEqual(by_project["apollo"]["tool"], None)  # v1 namespace
        self.assertEqual(by_project["apollo"]["slug"], "brief")

    async def test_private_exposure_hides_url_and_raw_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            fake = FakeRunner(
                command_result(
                    7,
                    stdout="https://leak.invalid/codex/private/report/\n",
                    stderr="ERROR: private URL https://leak.invalid/codex/private/report/ was exposed\n",
                )
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_publish",
                {
                    "project_path": str(project),
                    "source_path": str(source),
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        payload = response.structured_content
        self.assertEqual(payload["error"]["code"], "private_exposed")
        self.assertTrue(payload["error"]["url_withheld"])
        self.assertNotIn("leak.invalid", response.content[0].text)

    async def test_read_uses_the_real_local_resolver_and_returns_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, current, _ = make_project(Path(temp))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_read",
                {
                    "project_path": str(project),
                    "reference": "https://artifacts.example/codex/private/report/",
                    "max_bytes": 8,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["archive_path"], str(current.resolve()))
        self.assertEqual(result["source"], "local_archive")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["next_cursor"], 8)
        self.assertFalse(result["network_accessed"])
        self.assertTrue(result["content_is_untrusted"])

    async def test_read_remote_sftp_cache_fallback_resolves_and_reports_network_accessed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            mock_home = Path(temp) / "home"
            mock_home.mkdir()
            project = Path(temp) / "project"
            project.mkdir()
            cache_file = mock_home / ".cache/artifact-sftp/remote/codex/private/remote-doc/index.html"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text("<!DOCTYPE html><html><body>Remote SFTP Content</body></html>", encoding="utf-8")
            
            with unittest.mock.patch.object(Path, "home", return_value=mock_home):
                fake = FakeRunner(command_result(0, stdout=f"{cache_file.resolve()}\n"))
                server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
                response = await self.call(
                    server,
                    "artifact_sftp_read",
                    {
                        "project_path": str(project),
                        "reference": "https://artifacts.example/codex/private/remote-doc/",
                        "max_bytes": 100,
                    },
                )
                self.assertFalse(response.is_error)
                result = response.structured_content["result"]
                self.assertEqual(result["source"], "remote_sftp")
                self.assertTrue(result["network_accessed"])
                self.assertEqual(result["archive_path"], str(cache_file.resolve()))
                self.assertEqual(result["artifact"]["slug"], "remote-doc")
                self.assertIn("Remote SFTP Content", result["content"])

    async def test_read_remote_s3_cache_reports_s3_provenance(self) -> None:
        """S3 downloads cache under remote-s3/ so provenance names the delivering driver."""
        with tempfile.TemporaryDirectory() as temp:
            mock_home = Path(temp) / "home"
            mock_home.mkdir()
            project = Path(temp) / "project"
            project.mkdir()
            cache_file = mock_home / ".cache/artifact-sftp/remote-s3/codex/private/remote-doc/index.html"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text("<!DOCTYPE html><html><body>Remote S3 Content</body></html>", encoding="utf-8")

            with unittest.mock.patch.object(Path, "home", return_value=mock_home):
                fake = FakeRunner(command_result(0, stdout=f"{cache_file.resolve()}\n"))
                server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
                response = await self.call(
                    server,
                    "artifact_sftp_read",
                    {
                        "project_path": str(project),
                        "reference": "https://artifacts.example/codex/private/remote-doc/",
                        "max_bytes": 100,
                    },
                )
                self.assertFalse(response.is_error)
                result = response.structured_content["result"]
                self.assertEqual(result["source"], "remote_s3")
                self.assertTrue(result["network_accessed"])
                self.assertEqual(result["archive_path"], str(cache_file.resolve()))
                self.assertIn("Remote S3 Content", result["content"])

    async def test_publish_verification_rejects_remote_cache_paths(self) -> None:
        """Verify that publisher custody verification strictly forbids paths outside project docs/artifacts."""
        with tempfile.TemporaryDirectory() as temp:
            mock_home = Path(temp) / "home"
            mock_home.mkdir()
            project = Path(temp) / "project"
            project.mkdir()
            source = project / "doc.html"
            source.write_text("<html></html>", encoding="utf-8")
            cache_file = mock_home / ".cache/artifact-sftp/remote/codex/private/report/index.html"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text("<html></html>", encoding="utf-8")

            # Fake publisher emitting read-back pointing to cache instead of project docs/artifacts
            fake = FakeRunner(
                command_result(
                    0,
                    stdout="https://artifacts.example/codex/private/report/\n",
                    stderr=f"read-back: {cache_file.resolve()}\nsnapshot: {cache_file.resolve()}\n",
                )
            )
            with unittest.mock.patch.object(Path, "home", return_value=mock_home):
                server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
                response = await self.call(
                    server,
                    "artifact_sftp_publish",
                    {
                        "project_path": str(project),
                        "source_path": str(source),
                        "slug": "report",
                        "tool": "codex",
                        "confirm": True,
                    },
                )
            self.assertTrue(response.is_error)
            self.assertEqual(response.structured_content["error"]["code"], "archive_outside_project")

    async def test_read_rejects_oversized_artifacts(self) -> None:
        """Verify that read rejects artifacts exceeding the 5 MiB ceiling."""
        with tempfile.TemporaryDirectory() as temp:
            project, _, current, _ = make_project(Path(temp))
            # Write 6 MB file
            current.write_bytes(b"A" * (6 * 1024 * 1024))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_read",
                {
                    "project_path": str(project),
                    "reference": "https://artifacts.example/codex/private/report/",
                },
            )
            self.assertTrue(response.is_error)
            self.assertEqual(response.structured_content["error"]["code"], "oversized_artifact")

    async def test_setup_reports_not_ready_without_exposing_a_direct_shell_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            not_ready = command_result(
                3,
                stdout=(
                    "artifact-sftp setup status\n"
                    "CF_ACCESS_CLIENT_SECRET=should-not-escape\n"
                    "config: missing\n"
                    "NOT READY (1 issue(s))\n"
                ),
            )
            fake = FakeRunner(not_ready, not_ready)
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            status = await self.call(server, "artifact_sftp_status", {})
            setup = await self.call(server, "artifact_sftp_setup", {})

        self.assertFalse(status.is_error)
        status_result = status.structured_content["result"]
        self.assertFalse(status_result["ready"])
        self.assertEqual(status_result["agent_action"], "stop")
        self.assertTrue(status_result["configuration_required"])
        self.assertNotIn("next_action", status_result)
        self.assertNotIn("terminal_required", status_result)
        setup_result = setup.structured_content["result"]
        self.assertEqual(setup_result["mode"], "configuration_required")
        self.assertEqual(setup_result["agent_action"], "stop")
        self.assertNotIn("command", setup_result)
        self.assertIn("never receives or relays", setup_result["credential_boundary"])
        self.assertIn("Do not execute a direct setup script", setup_result["configuration_boundary"])
        diagnostics = status.structured_content["result"]["diagnostics"]
        self.assertIn("CF_ACCESS_CLIENT_SECRET=<redacted>", diagnostics)
        self.assertNotIn("should-not-escape", "\n".join(diagnostics))

    async def test_setup_status_structures_fresh_machine_prerequisites(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            not_ready = command_result(
                3,
                stdout=(
                    "artifact-sftp setup status\n"
                    "dependency: python3-paramiko missing\n"
                    "config: missing\n"
                    "config key: SFTP_HOST missing or duplicated\n"
                    "auth: invalid (0 methods configured)\n"
                    "known_hosts: missing or empty\n"
                    "SFTP_PASS=fixture-password-must-not-escape\n"
                    "NOT READY (5 issue(s))\n"
                ),
            )
            fake = FakeRunner(not_ready)
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(server, "artifact_sftp_status", {})

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["status"], "not_ready")
        self.assertFalse(result["ready"])
        self.assertFalse(result["remote_connection_checked"])
        self.assertEqual(result["prerequisites"]["runtime"]["status"], "missing")
        self.assertEqual(result["prerequisites"]["config"]["status"], "missing")
        self.assertEqual(result["prerequisites"]["connection"]["status"], "missing")
        missing = result["missing_prerequisites"]
        self.assertEqual(
            {item["category"] for item in missing},
            {"runtime", "config", "connection"},
        )
        self.assertTrue(any(item["code"] == "dependency_missing" for item in missing))
        self.assertNotIn("fixture-password-must-not-escape", str(result))

    async def test_setup_status_marks_local_prerequisites_ready_without_claiming_remote_probe(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            ready = command_result(
                0,
                stdout=(
                    "artifact-sftp setup status\n"
                    "config directory: present (mode 700)\n"
                    "config: present (mode 600)\n"
                    "auth: ssh-key\n"
                    "default tool: codex\n"
                    "known_hosts: present (mode 600)\n"
                    "READY\n"
                ),
            )
            fake = FakeRunner(ready)
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(server, "artifact_sftp_status", {})

        result = response.structured_content["result"]
        self.assertFalse(response.is_error)
        self.assertTrue(result["ready"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["missing_prerequisites"], [])
        self.assertTrue(all(check["ready"] for check in result["prerequisites"].values()))
        self.assertFalse(result["remote_connection_checked"])

    async def test_setup_status_can_verify_remote_connection_without_raw_transport_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            local_ready = command_result(
                0,
                stdout=(
                    "artifact-sftp setup status\n"
                    "config directory: present (mode 700)\n"
                    "config: present (mode 600)\n"
                    "auth: ssh-key\n"
                    "default tool: codex\n"
                    "known_hosts: present (mode 600)\n"
                    "READY\n"
                ),
            )
            remote_failure = command_result(
                5,
                stderr="sftp: connection refused for artifact@example.invalid\n",
            )
            fake = FakeRunner(local_ready, remote_failure)
            service = ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project)
            response = service.setup_status(verify_connection=True)

        self.assertFalse(response.is_error)
        result = response.output.result
        self.assertTrue(result["local_ready"])
        self.assertFalse(result["ready"])
        self.assertFalse(result["configuration_required"])
        self.assertTrue(result["remote_connection_checked"])
        self.assertEqual(result["remote_connection"]["status"], "failed")
        self.assertEqual(
            result["remote_connection"]["code"],
            "remote_connection_failed",
        )
        self.assertEqual(result["prerequisites"]["connection"]["status"], "failed")
        self.assertTrue(
            any(item["code"] == "remote_connection_failed" for item in result["missing_prerequisites"])
        )
        self.assertNotIn("example.invalid", str(result))
        self.assertEqual(
            fake.calls[1][0],
            ("bash", str(ROOT / "skills/artifact-sftp/scripts/publish.sh"), "--ping", "--tool", "codex"),
        )

    async def test_remote_preflight_does_not_run_when_local_setup_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            local_not_ready = command_result(
                3,
                stdout="config: missing\nknown_hosts: missing or empty\nNOT READY (2 issue(s))\n",
            )
            fake = FakeRunner(local_not_ready)
            service = ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project)
            response = service.setup_status(verify_connection=True)

        self.assertFalse(response.is_error)
        result = response.output.result
        self.assertFalse(result["local_ready"])
        self.assertFalse(result["ready"])
        self.assertFalse(result["remote_connection_checked"])
        self.assertEqual(result["remote_connection"]["status"], "not_run")
        self.assertEqual(len(fake.calls), 1)

    async def test_setup_connection_preflight_success_is_explicitly_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            local_ready = command_result(
                0,
                stdout=(
                    "artifact-sftp setup status\n"
                    "config: present (mode 600)\n"
                    "auth: ssh-key\n"
                    "default tool: codex\n"
                    "known_hosts: present (mode 600)\n"
                    "READY\n"
                ),
            )
            remote_ready = command_result(0, stdout="private/report\npublic/other\n")
            fake = FakeRunner(local_ready, remote_ready)
            service = ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project)
            response = service.setup_instructions(verify_connection=True)

        self.assertFalse(response.is_error)
        result = response.output.result
        self.assertEqual(result["mode"], "ready")
        self.assertTrue(result["setup_status"]["ready"])
        self.assertEqual(
            result["setup_status"]["remote_connection"]["operation"],
            "authenticated_storage_preflight",
        )
        self.assertNotIn("private/report", str(result))

    async def test_setup_status_connection_preflight_is_available_through_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            local_ready = command_result(
                0,
                stdout=(
                    "artifact-sftp setup status\n"
                    "config: present (mode 600)\n"
                    "auth: ssh-key\n"
                    "default tool: codex\n"
                    "known_hosts: present (mode 600)\n"
                    "READY\n"
                ),
            )
            remote_ready = command_result(0, stdout="remote entries are intentionally discarded\n")
            fake = FakeRunner(local_ready, remote_ready)
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_status",
                {"verify_connection": True},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertTrue(result["ready"])
        self.assertEqual(result["remote_connection"]["status"], "verified")
        self.assertTrue(result["remote_connection_checked"])
        self.assertNotIn("remote entries", str(result))

    async def test_setup_status_classifies_invalid_public_base_url_in_prerequisites(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            local_not_ready = command_result(
                3,
                stdout=(
                    "artifact-sftp setup status\n"
                    "config: present (mode 600)\n"
                    "config: PUBLIC_BASE_URL is invalid (must be an HTTPS origin with a host, no path/query/fragment, and no trailing slash)\n"
                    "auth: ssh-key\n"
                    "default tool: codex\n"
                    "known_hosts: present (mode 600)\n"
                    "NOT READY: 1 issue(s) found\n"
                ),
            )
            fake = FakeRunner(local_not_ready)
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(server, "artifact_sftp_status", {})

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertFalse(result["ready"])
        self.assertFalse(result["local_ready"])
        self.assertFalse(result["prerequisites"]["config"]["ready"])
        self.assertEqual(result["missing_prerequisites"][0]["category"], "config")
        self.assertEqual(result["missing_prerequisites"][0]["code"], "config_invalid")

    async def test_unpublish_requires_confirmation_without_starting_a_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_unpublish",
                {
                    "project_path": str(project),
                    "slug": "report",
                    "tool": "codex",
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(response.structured_content["error"]["code"], "confirmation_required")
        self.assertEqual(fake.calls, [])

    async def test_public_unpublish_requires_its_own_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            fake = FakeRunner()
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_unpublish",
                {
                    "project_path": str(project),
                    "slug": "report",
                    "tool": "codex",
                    "visibility": "public",
                    "confirm": True,
                },
            )

        self.assertTrue(response.is_error)
        self.assertEqual(
            response.structured_content["error"]["code"],
            "public_confirmation_required",
        )
        self.assertEqual(fake.calls, [])

    async def test_unpublish_dry_run_passes_dry_run_to_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            fake = FakeRunner(command_result(0, stdout="dry-run: would delete codex/private/report\n"))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_unpublish",
                {
                    "project_path": str(project),
                    "slug": "report",
                    "tool": "codex",
                    "dry_run": True,
                },
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["status"], "dry_run")
        self.assertTrue(result["dry_run"])
        self.assertFalse(result["remote_removed"])
        self.assertTrue(result["local_archive_retained"])
        self.assertEqual(len(fake.calls), 1)
        argv, cwd, timeout = fake.calls[0]
        self.assertIn("--delete", argv)
        self.assertIn("--dry-run", argv)

    async def test_unpublish_succeeds_and_preserves_local_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, current, _ = make_project(Path(temp))
            fake = FakeRunner(command_result(0, stderr="deleted: codex/private/report\n"))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=fake, start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_unpublish",
                {
                    "project_path": str(project),
                    "slug": "report",
                    "tool": "codex",
                    "confirm": True,
                },
            )

            self.assertFalse(response.is_error)
            result = response.structured_content["result"]
            self.assertEqual(result["status"], "unpublished")
            self.assertFalse(result["dry_run"])
            self.assertTrue(result["remote_removed"])
            self.assertTrue(result["local_archive_retained"])
            # Local archive files must remain untouched
            self.assertTrue(current.is_file())

    async def test_list_inventory_discovers_artifacts_and_local_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, current, snapshot = make_project(Path(temp))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["artifacts_count"], 1)
        self.assertEqual(len(result["artifacts"]), 1)
        item = result["artifacts"][0]
        self.assertEqual(item["tool"], "codex")
        self.assertEqual(item["visibility"], "private")
        self.assertEqual(item["slug"], "report")
        self.assertEqual(item["latest_version"], 1)
        self.assertEqual(item["snapshot_count"], 1)
        self.assertEqual(result["legacy_migration_candidates_count"], 1)
        self.assertIn("artifact_sftp_migrate", result["next_action_hint"])
        self.assertFalse(item["history_bundle_present"])
        self.assertIsNone(item["history_bundle_path"])
        self.assertEqual(item["history_bundle_size"], 0)
        self.assertIsNone(item["history_bundle_version"])
        self.assertTrue(item["index_present"])
        self.assertEqual(len(result["local_drafts"]), 1)
        draft = result["local_drafts"][0]
        self.assertEqual(draft["path"], "report.html")
        self.assertIsInstance(draft["mtime"], int)
        self.assertGreater(draft["size"], 0)
        self.assertEqual(len(draft["sha256"]), 64)

    async def test_list_inventory_counts_legacy_candidates_before_limit_slice(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            # "alpha" sorts first and uses a clean index.html only (no legacy snapshots)
            alpha = project / "docs/artifacts/codex/private/alpha"
            alpha.mkdir(parents=True)
            (alpha / "index.html").write_text("<html>alpha</html>", encoding="utf-8")
            # "zeta" sorts second and has a legacy snapshot
            zeta = project / "docs/artifacts/codex/private/zeta"
            zeta.mkdir(parents=True)
            (zeta / "index.html").write_text("<html>zeta</html>", encoding="utf-8")
            (zeta / "zeta--1--20260801T000000Z.html").write_text("<html>zeta</html>", encoding="utf-8")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project), "limit": 1},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertTrue(result["artifacts_truncated"])
        self.assertEqual(result["total_artifacts_count"], 2)
        self.assertEqual(len(result["artifacts"]), 1)
        self.assertEqual(result["artifacts"][0]["slug"], "alpha")
        self.assertEqual(result["legacy_migration_candidates_count"], 1)
        self.assertIn("artifact_sftp_migrate", result["next_action_hint"])

    async def test_list_inventory_reports_history_bundle_metadata_and_version(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            archive = project / "docs/artifacts/codex/private/bundled"
            archive.mkdir(parents=True)
            html = archive / "index.html"
            html.write_text("<html><body>v3</body></html>", encoding="utf-8")
            bundle = archive / "history.bundle"
            helper = ROOT / "skills/artifact-sftp/scripts/history_bundle.py"
            env = dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1")
            res = subprocess.run(
                [sys.executable, str(helper), "commit", str(html), str(bundle), "3", "20261222T010000Z"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("version: 3", res.stdout)

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        item = response.structured_content["result"]["artifacts"][0]
        self.assertEqual(item["slug"], "bundled")
        self.assertTrue(item["history_bundle_present"])
        self.assertEqual(item["history_bundle_path"], str(bundle.resolve()))
        self.assertGreater(item["history_bundle_size"], 0)
        self.assertEqual(item["history_bundle_version"], 3)
        self.assertEqual(item["latest_version"], 3)
        self.assertEqual(item["snapshot_count"], 0)
        self.assertEqual(response.structured_content["result"]["legacy_migration_candidates_count"], 0)
        self.assertIsNone(response.structured_content["result"]["next_action_hint"])

    async def test_list_inventory_filters_by_tool_and_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project), "tool": "openclaw", "visibility": "public"},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["artifacts_count"], 0)
        self.assertEqual(result["artifacts"], [])

    async def test_list_inventory_prunes_ignored_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            (project / "valid.html").write_text("<html></html>", encoding="utf-8")
            dist_dir = project / "dist"
            dist_dir.mkdir()
            (dist_dir / "bundle.html").write_text("<html></html>", encoding="utf-8")
            cov_dir = project / "coverage"
            cov_dir.mkdir()
            (cov_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            next_dir = project / ".next"
            next_dir.mkdir()
            (next_dir / "server.html").write_text("<html></html>", encoding="utf-8")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual([d["path"] for d in result["local_drafts"]], ["valid.html"])
        self.assertFalse(result["local_drafts_truncated"])

    async def test_list_inventory_respects_limit_and_reports_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            for i in range(5):
                (project / f"draft_{i}.html").write_text("<html></html>", encoding="utf-8")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project), "limit": 3},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["limit"], 3)
        self.assertEqual(result["local_drafts_count"], 3)
        self.assertTrue(result["local_drafts_truncated"])
        self.assertEqual(len(result["local_drafts"]), 3)

    async def test_list_inventory_breaks_snapshot_ties_by_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            archive = project / "docs/artifacts/codex/private/multi-snap"
            archive.mkdir(parents=True)
            (archive / "index.html").write_text("<html></html>", encoding="utf-8")
            (archive / "multi-snap--1--20260815T100000Z.html").write_text("<html>v1-early</html>", encoding="utf-8")
            (archive / "multi-snap--1--20260815T150000Z.html").write_text("<html>v1-late</html>", encoding="utf-8")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        self.assertEqual(result["artifacts_count"], 1)
        item = result["artifacts"][0]
        self.assertEqual(item["latest_version"], 1)
        self.assertEqual(item["latest_timestamp"], "20260815T150000Z")
        self.assertEqual(item["latest_snapshot"], "multi-snap--1--20260815T150000Z.html")

    async def test_list_inventory_discovers_drafts_inside_docs_artifacts_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            sources_dir = project / "docs/artifacts/sources"
            sources_dir.mkdir(parents=True)
            (sources_dir / "draft_source.html").write_text("<html>draft</html>", encoding="utf-8")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            response = await self.call(
                server,
                "artifact_sftp_list",
                {"project_path": str(project)},
            )

        self.assertFalse(response.is_error)
        result = response.structured_content["result"]
        paths = [d["path"] for d in result["local_drafts"]]
        self.assertIn("docs/artifacts/sources/draft_source.html", paths)


class WindowsPathMarkerTests(unittest.TestCase):
    """Git Bash publishers emit Windows drive and UNC archive paths; the
    contract must accept them without corrupting genuine POSIX paths."""

    POSIX = "/e/project/docs/artifacts/codex/private/report/index.html"
    DRIVE = "E:\\project\\docs\\artifacts\\codex\\private\\report\\index.html"
    UNC = "\\\\server\\share\\docs\\artifacts\\codex\\private\\report\\index.html"

    def test_posix_hosts_keep_posix_markers_verbatim(self) -> None:
        # On POSIX hosts /e/... is a genuine absolute path; rewriting it would
        # make the archive check reject a valid publish.
        self.assertEqual(_posix_to_win(self.POSIX), self.POSIX)
        self.assertEqual(_posix_to_win(self.DRIVE), self.DRIVE)
        self.assertEqual(_posix_to_win(self.UNC), self.UNC)

    @unittest.mock.patch("os.name", "nt")
    def test_windows_hosts_normalize_only_the_git_bash_drive_form(self) -> None:
        # The drive letter keeps its case from the POSIX form (/e/... -> e:/...).
        self.assertEqual(
            _posix_to_win(self.POSIX),
            "e:/project/docs/artifacts/codex/private/report/index.html",
        )
        self.assertEqual(_posix_to_win(self.DRIVE), self.DRIVE)
        self.assertEqual(_posix_to_win(self.UNC), self.UNC)
        self.assertEqual(
            _posix_to_win("/Users/master/project/docs/artifacts/codex/private/report/index.html"),
            "/Users/master/project/docs/artifacts/codex/private/report/index.html",
        )

    def test_markers_accept_posix_drive_and_unc_paths(self) -> None:
        for value in (self.POSIX, self.DRIVE, self.UNC):
            self.assertEqual(READ_BACK_RE.match(f"read-back: {value}").group(1), value)
            self.assertEqual(SNAPSHOT_PATH_RE.match(f"snapshot: {value}").group(1), value)
            self.assertEqual(HISTORY_BUNDLE_PATH_RE.match(f"history-bundle: {value}").group(1), value)

    def test_markers_reject_relative_paths(self) -> None:
        self.assertIsNone(READ_BACK_RE.match("read-back: docs/artifacts/codex/private/report/index.html"))
        self.assertIsNone(SNAPSHOT_PATH_RE.match("snapshot: report--1--20260810T120000Z.html"))


class HistoryBundleServiceEdgeTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, server: object, tool: str, args: dict[str, object]) -> object:
        return await server.call_tool(tool, args)

    async def test_publish_rejects_missing_version_and_bad_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, current, _ = make_project(Path(temp))
            bundle = current.parent / "history.bundle"
            bundle.write_bytes(b"")  # 0-byte

            # 0-byte bundle -> publish_contract_error
            res_zero = command_result(
                0,
                stdout="https://artifacts.example/codex/private/report/\n",
                stderr=f"read-back: {current}\nhistory-bundle: {bundle}\npublished v1 (bundle: history.bundle)\n",
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(res_zero), start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "publish_contract_error")

            # Missing published vN line -> publish_contract_error
            bundle.write_bytes(b"non-empty-bundle")
            runner_nover = FakeRunner(command_result(
                0,
                stdout="https://artifacts.example/codex/private/report/\n",
                stderr=f"read-back: {current}\nhistory-bundle: {bundle}\n",
            ))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_nover, start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "publish_contract_error")

            # Missing bundle and snapshot markers -> publish_contract_error
            runner_nomark = FakeRunner(command_result(
                0,
                stdout="https://artifacts.example/codex/private/report/\n",
                stderr=f"read-back: {current}\n",
            ))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_nomark, start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "publish_contract_error")

            # Symlinked bundle -> unsafe_archive_path
            sym = current.parent / "sym.bundle"
            sym.symlink_to(bundle)
            runner_sym = FakeRunner(command_result(
                0,
                stdout="https://artifacts.example/codex/private/report/\n",
                stderr=f"read-back: {current}\nhistory-bundle: {sym}\npublished v1 (bundle: history.bundle)\n",
            ))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_sym, start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "unsafe_archive_path")

            # Oversized bundle -> oversized_bundle
            with open(bundle, "wb") as handle:
                handle.seek(10 * 1024 * 1024)
                handle.write(b"\x00")
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(res_zero), start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "oversized_bundle")

    async def test_publish_maps_bundle_conflict_and_git_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, source, _, _ = make_project(Path(temp))
            runner_conflict = FakeRunner(
                command_result(5, stderr="ERROR: concurrent publish conflict on _history/a/b/c.bundle\n")
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_conflict, start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "bundle_conflict")
            self.assertTrue(resp.structured_content["error"]["retryable"])

            runner_git = FakeRunner(
                command_result(3, stderr="ERROR: git CLI is required for artifact history bundles\n")
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_git, start_cwd=project))
            resp = await self.call(
                server, "artifact_sftp_publish",
                {"project_path": str(project), "source_path": str(source), "slug": "report", "tool": "codex", "confirm": True},
            )
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "git_missing")

    async def test_list_inventory_handles_corrupt_bundle_and_mixed_mtime(self) -> None:
        import os
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            archive = project / "docs/artifacts/codex/private/mixed"
            archive.mkdir(parents=True)
            snap = archive / "mixed--2--20260815T100000Z.html"
            snap.write_text("<html>old</html>", encoding="utf-8")
            old_ts = time.time() - 3600
            os.utime(snap, (old_ts, old_ts))
            html = archive / "index.html"
            html.write_text("<html>v5</html>", encoding="utf-8")
            bundle = archive / "history.bundle"
            helper = ROOT / "skills/artifact-sftp/scripts/history_bundle.py"
            subprocess.run(
                [sys.executable, str(helper), "commit", str(html), str(bundle), "5", "20261222T010000Z"],
                env=dict(os.environ, ARTIFACT_SFTP_MCP_CALL="1"),
                check=True,
                stdout=subprocess.DEVNULL,
            )

            corrupt_dir = project / "docs/artifacts/codex/private/corrupt"
            corrupt_dir.mkdir(parents=True)
            (corrupt_dir / "index.html").write_text("<html>c</html>", encoding="utf-8")
            (corrupt_dir / "history.bundle").write_bytes(b"corrupt")

            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))
            resp = await self.call(server, "artifact_sftp_list", {"project_path": str(project)})
            self.assertFalse(resp.is_error)
            by_slug = {item["slug"]: item for item in resp.structured_content["result"]["artifacts"]}
            self.assertEqual(by_slug["mixed"]["latest_version"], 5)
            self.assertGreater(by_slug["mixed"]["mtime"], int(old_ts))
            self.assertEqual(by_slug["corrupt"]["latest_version"], 1)
            self.assertIsNone(by_slug["corrupt"]["history_bundle_version"])

    async def test_migrate_confirmation_gates_and_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project, _, _, _ = make_project(Path(temp))
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(), start_cwd=project))

            # Missing confirm=true
            resp = await self.call(server, "artifact_sftp_migrate", {"project_path": str(project)})
            self.assertTrue(resp.is_error)
            self.assertEqual(resp.structured_content["error"]["code"], "confirmation_required")

            # Public remote migration missing confirm_public=true
            resp_pub = await self.call(
                server, "artifact_sftp_migrate",
                {"project_path": str(project), "visibility": "public", "confirm": True},
            )
            self.assertTrue(resp_pub.is_error)
            self.assertEqual(resp_pub.structured_content["error"]["code"], "public_confirmation_required")

            # Wildcard public refusal from helper JSON
            helper_pub_err = command_result(
                2,
                stdout='{"ok": false, "error": {"code": "public_confirmation_required", "message": "public matched"}}\n',
            )
            server_pub = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(helper_pub_err), start_cwd=project))
            resp_wp = await self.call(
                server_pub, "artifact_sftp_migrate",
                {"project_path": str(project), "confirm": True},
            )
            self.assertTrue(resp_wp.is_error)
            self.assertEqual(resp_wp.structured_content["error"]["code"], "public_confirmation_required")

            # Dry-run succeeds without confirm=true
            helper_dry = command_result(
                0,
                stdout='{"ok": true, "status": "dry_run", "dry_run": true, "include_remote": false, "migrated_count": 1, "failed_count": 0, "skipped_count": 0, "items": [{"slug": "report", "status": "would_migrate"}]}\n',
            )
            runner_dry = FakeRunner(helper_dry)
            server_dry = build_server(ArtifactSftpService(plugin_root=ROOT, runner=runner_dry, start_cwd=project))
            resp_dry = await self.call(
                server_dry, "artifact_sftp_migrate",
                {"project_path": str(project), "include_remote": False, "dry_run": True},
            )
            self.assertFalse(resp_dry.is_error)
            self.assertEqual(resp_dry.structured_content["result"]["status"], "dry_run")
            called_argv = runner_dry.calls[0][0]
            self.assertIn("--local-only", called_argv)
            self.assertIn("--dry-run", called_argv)

            # Conflict failure maps to bundle_conflict (retryable)
            helper_conf = command_result(
                5,
                stdout='{"ok": false, "status": "failed", "migrated_count": 0, "failed_count": 1, "items": [{"slug": "report", "status": "failed", "error_code": "bundle_conflict", "error": "etag mismatch"}]}\n',
            )
            server_conf = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(helper_conf), start_cwd=project))
            resp_conf = await self.call(
                server_conf, "artifact_sftp_migrate",
                {"project_path": str(project), "confirm": True},
            )
            self.assertTrue(resp_conf.is_error)
            self.assertEqual(resp_conf.structured_content["error"]["code"], "bundle_conflict")
            self.assertTrue(resp_conf.structured_content["error"]["retryable"])

            # Missing git maps to git_missing
            helper_git = command_result(
                3,
                stdout='{"ok": false, "error": {"code": "git_missing", "message": "git missing"}}\n',
            )
            server_git = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(helper_git), start_cwd=project))
            resp_git = await self.call(
                server_git, "artifact_sftp_migrate",
                {"project_path": str(project), "confirm": True},
            )
            self.assertTrue(resp_git.is_error)
            self.assertEqual(resp_git.structured_content["error"]["code"], "git_missing")

    async def test_status_reports_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp)
            status_res = command_result(
                0,
                stdout="\n".join([
                    "artifact-sftp setup status",
                    "storage driver: sftp",
                    "auth: password",
                    "default tool: codex",
                    "READY",
                ]) + "\n",
            )
            server = build_server(ArtifactSftpService(plugin_root=ROOT, runner=FakeRunner(status_res), start_cwd=project))
            resp = await self.call(server, "artifact_sftp_status", {})
            self.assertFalse(resp.is_error)
            caps = resp.structured_content["result"]["capabilities"]
            self.assertIn("git_bundle_history", caps)
            self.assertIn("legacy_snapshot_migration", caps)
            self.assertIn("s3_r2_driver", caps)
        self.assertIsNone(HISTORY_BUNDLE_PATH_RE.match("history-bundle: docs/artifacts/codex/private/report/history.bundle"))


if __name__ == "__main__":
    unittest.main()


class ReportedVersionTests(unittest.TestCase):
    """The version on the wire must be the packaged one, not a copy that drifts."""

    def test_server_reports_the_packaged_version(self) -> None:
        from importlib.metadata import version

        import tomllib

        root = Path(__file__).resolve().parents[1]
        declared = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        self.assertEqual(version("artifact-sftp-mcp"), declared)
        self.assertEqual(build_server().version, declared)
