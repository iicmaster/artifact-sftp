#!/usr/bin/env python3
"""A real child-process stdio smoke test for the packaged MCP launcher."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


ROOT = Path(__file__).resolve().parents[1]


class ArtifactSftpMcpStdioTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def portable_parameters(*, home: Path, plugin_data: Path, path: str | None = None) -> StdioServerParameters:
        """Launch exactly the portable ``mcp.json`` contract as a host would."""

        mcp_manifest = json.loads((ROOT / "mcp.json").read_text(encoding="utf-8"))
        declared_server = mcp_manifest["mcpServers"]["artifact-sftp"]
        command = declared_server["command"]
        assert command.startswith("./")
        launcher = (ROOT / command.removeprefix("./")).resolve()
        assert launcher.is_file(), "mcp.json must point to a packaged launcher"
        host_cwd = declared_server["cwd"].replace("${PLUGIN_ROOT}", str(ROOT))
        environment = {
            "HOME": str(home),
            "PATH": path or os.environ["PATH"],
            "PLUGIN_ROOT": str(ROOT),
            "PLUGIN_DATA": str(plugin_data),
        }
        for name, value in declared_server["env"].items():
            environment[name] = value.replace("${PLUGIN_ROOT}", str(ROOT))
        return StdioServerParameters(
            command=str(launcher),
            cwd=host_cwd,
            env=environment,
        )

    async def test_clean_home_returns_a_safe_mcp_setup_boundary(self) -> None:
        """A newly installed plugin must be diagnosable without a shell fallback."""

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "clean-home"
            home.mkdir()
            parameters = self.portable_parameters(
                home=home,
                plugin_data=Path(temp) / "plugin-data",
            )
            async with stdio_client(parameters) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    status = await session.call_tool(
                        "artifact_sftp_status",
                        {"verify_connection": True},
                    )
                    boundary = await session.call_tool(
                        "artifact_sftp_setup",
                        {"verify_connection": True},
                    )

        self.assertFalse(status.is_error)
        result = status.structured_content["result"]
        self.assertFalse(result["ready"])
        self.assertFalse(result["local_ready"])
        self.assertEqual(result["agent_action"], "stop")
        self.assertTrue(result["configuration_required"])
        self.assertFalse(result["remote_connection_checked"])
        self.assertEqual(result["remote_connection"]["status"], "not_run")
        self.assertNotIn(str(home), str(result))
        self.assertFalse(boundary.is_error)
        boundary_result = boundary.structured_content["result"]
        self.assertEqual(boundary_result["mode"], "configuration_required")
        self.assertEqual(boundary_result["agent_action"], "stop")
        self.assertNotIn("command", boundary_result)

    async def test_packaged_mcp_launcher_discovers_tools_reads_and_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "project"
            archive = project / "docs/artifacts/codex/private/stdio-smoke"
            archive.mkdir(parents=True)
            archive_file = archive / "index.html"
            archive_file.write_text("<html><body>stdio smoke</body></html>", encoding="utf-8")
            source = project / "dry-run.html"
            source.write_text("<html><head><title>ไทย</title></head><body>สวัสดี MCP</body></html>", encoding="utf-8")
            home = Path(temp) / "home"
            config_dir = home / ".config/artifact-sftp"
            config_dir.mkdir(parents=True)
            config_dir.chmod(0o700)
            client_key = Path(temp) / "client-key"
            client_key.write_text("test-only key placeholder\n", encoding="utf-8")
            client_key.chmod(0o600)
            host_key = Path(temp) / "host-key"
            subprocess.run(
                ("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)),
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            host_key_fields = host_key.with_suffix(".pub").read_text(encoding="utf-8").split()
            config = config_dir / "config"
            config.write_text(
                "\n".join(
                    (
                        "SFTP_HOST=sftp.example",
                        "SFTP_USER=artifact",
                        "SFTP_PORT=22",
                        "REMOTE_DIR=/files",
                        "PUBLIC_BASE_URL=https://artifacts.example",
                        "DEFAULT_TOOL=codex",
                        f"SSH_KEY={client_key}",
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            config.chmod(0o600)
            known_hosts = config_dir / "known_hosts"
            known_hosts.write_text(
                f"sftp.example {host_key_fields[0]} {host_key_fields[1]}\n",
                encoding="utf-8",
            )
            known_hosts.chmod(0o600)
            mock_bin = Path(temp) / "mock-bin"
            mock_bin.mkdir()
            mock_sftp = mock_bin / "sftp"
            mock_sftp.write_text(
                """#!/usr/bin/env python3
import os, re, shutil, sys
args = sys.argv[1:]
batch = ""
for i, a in enumerate(args):
    if a == "-b" and i + 1 < len(args):
        batch = args[i + 1]
if not batch:
    sys.exit(0)
home = os.environ["HOME"]
lock_root = os.path.join(home, ".mock-lock-fs")
os.makedirs(lock_root, exist_ok=True)
lines = [ln.strip() for ln in open(batch, encoding="utf-8") if ln.strip()]
for ln in lines:
    if ln.startswith("put "):
        m = re.fullmatch(r'put "([^"]+)" "([^"]+)"', ln)
        if m and ".lock" not in m.group(2) and "owner." not in m.group(2):
            shutil.copyfile(m.group(1), os.path.join(home, "last-put.html"))
if any(".lock" in ln for ln in lines):
    def mp(rp): return os.path.join(lock_root, rp.strip("/"))
    for ln in lines:
        ign = ln.startswith("-")
        cl = ln[1:] if ign else ln
        rc = 0
        if (m := re.fullmatch(r'mkdir "?([^"]+)"?', cl)):
            p = mp(m.group(1))
            try:
                if ign: os.makedirs(p, exist_ok=True)
                else: os.makedirs(os.path.dirname(p), exist_ok=True); os.mkdir(p)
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
                for n in sorted(os.listdir(p)): print(f"{raw.rstrip('/')}/{n}")
            elif os.path.isfile(p): print(raw)
            else: rc = 1
        if rc != 0 and not ign: sys.exit(rc)
    sys.exit(0)
if lines and lines[0].startswith("ls "):
    sys.exit(1)
sys.exit(0)
""",
                encoding="utf-8",
            )
            mock_curl = mock_bin / "curl"
            mock_curl.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
out='' hdr='' prev=''
for argument in "$@"; do
  case "$prev" in
    -o) out=$argument ;;
    -D) hdr=$argument ;;
  esac
  prev=$argument
done
[ -z "$out" ] || : > "$out"
[ -z "$hdr" ] || printf 'HTTP/2 403 \\n' > "$hdr"
printf '403'
""",
                encoding="utf-8",
            )
            mock_sftp.chmod(0o700)
            mock_curl.chmod(0o700)
            plugin_data = Path(temp) / "plugin-data"
            parameters = self.portable_parameters(
                home=home,
                plugin_data=plugin_data,
                path=f"{mock_bin}{os.pathsep}{os.environ['PATH']}",
            )
            async with stdio_client(parameters) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    names = {tool.name for tool in listing.tools}
                    setup_status = await session.call_tool(
                        "artifact_sftp_status",
                        {"verify_connection": True},
                    )
                    setup = await session.call_tool(
                        "artifact_sftp_setup",
                        {"verify_connection": True},
                    )
                    response = await session.call_tool(
                        "artifact_sftp_read",
                        {
                            "project_path": str(project),
                            "reference": "https://artifacts.example/codex/private/stdio-smoke/",
                        },
                    )
                    dry_run = await session.call_tool(
                        "artifact_sftp_publish",
                        {
                            "project_path": str(project),
                            "source_path": str(source),
                            "slug": "dry-run-smoke",
                            "tool": "codex",
                            "dry_run": True,
                        },
                    )
                    published = await session.call_tool(
                        "artifact_sftp_publish",
                        {
                            "project_path": str(project),
                            "source_path": str(source),
                            "slug": "confirmed-smoke",
                            "tool": "codex",
                            "confirm": True,
                        },
                    )
                    unpublished = await session.call_tool(
                        "artifact_sftp_unpublish",
                        {
                            "project_path": str(project),
                            "slug": "confirmed-smoke",
                            "tool": "codex",
                            "confirm": True,
                        },
                    )
                    dry_run_archive_exists = (project / "docs/artifacts/codex/private/dry-run-smoke").exists()
                    plugin_venv_exists = (plugin_data / "venv").is_dir()
                    published_archive = project / "docs/artifacts/codex/private/confirmed-smoke/index.html"
                    published_html = published_archive.read_text(encoding="utf-8")
                    uploaded_html = (home / "last-put.html").read_text(encoding="utf-8")

        self.assertIn("artifact_sftp_publish", names)
        self.assertIn("artifact_sftp_unpublish", names)
        self.assertIn("artifact_sftp_read", names)
        self.assertIn("artifact_sftp_list", names)
        self.assertIn("artifact_sftp_migrate", names)
        self.assertIn("artifact_sftp_status", names)
        self.assertIn("artifact_sftp_setup", names)
        for name in names:
            self.assertRegex(name, r"^[a-zA-Z0-9_-]{1,64}$")
        self.assertFalse(setup_status.is_error)
        setup_status_result = setup_status.structured_content["result"]
        self.assertTrue(setup_status_result["ready"])
        self.assertTrue(setup_status_result["local_ready"])
        self.assertTrue(setup_status_result["remote_connection_checked"])
        self.assertEqual(setup_status_result["remote_connection"]["status"], "verified")
        self.assertEqual(setup_status_result["missing_prerequisites"], [])
        self.assertFalse(setup.is_error)
        self.assertEqual(setup.structured_content["result"]["mode"], "ready")
        self.assertNotIn("command", setup.structured_content["result"])
        self.assertTrue(setup.structured_content["result"]["setup_status"]["remote_connection_checked"])
        self.assertFalse(response.is_error)
        self.assertEqual(response.structured_content["result"]["content"], "<html><body>stdio smoke</body></html>")
        self.assertFalse(dry_run.is_error)
        self.assertEqual(dry_run.structured_content["result"]["status"], "dry_run")
        self.assertEqual(dry_run.structured_content["result"]["url"], "https://artifacts.example/codex/private/dry-run-smoke/")
        self.assertFalse(dry_run_archive_exists)
        self.assertFalse(published.is_error)
        self.assertEqual(published.structured_content["result"]["status"], "published")
        self.assertFalse(unpublished.is_error)
        self.assertEqual(unpublished.structured_content["result"]["status"], "unpublished")
        self.assertTrue(unpublished.structured_content["result"]["remote_removed"])
        self.assertTrue(unpublished.structured_content["result"]["local_archive_retained"])
        self.assertIn('data-artifact-sftp-font="sarabun"', published_html)
        self.assertIn("fonts.googleapis.com/css2?family=Sarabun", published_html)
        self.assertEqual(uploaded_html, published_html)
        self.assertTrue(plugin_venv_exists)


if __name__ == "__main__":
    unittest.main()


class ProtocolEraFallbackTests(unittest.IsolatedAsyncioTestCase):
    """A host may probe `server/discover` and still fall back to `initialize`.

    `MCPServer.run(transport="stdio")` drives `serve_dual_era_loop`, which lets
    the first frame lock the connection's protocol era: a discover carrying the
    2026-07-28 `_meta` envelope opens a modern connection and every later
    `initialize` on it is refused with -32022.  Claude Code probes exactly that
    way, so serving the handshake era only is what keeps it connectable.
    """

    MODERN_DISCOVER = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    }
    INITIALIZE = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "initialize",
        "params": {
            "protocolVersion": "2026-07-28",
            "capabilities": {},
            "clientInfo": {"name": "era-probe", "version": "1"},
        },
    }

    def test_initialize_survives_a_modern_discover_probe(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            home.mkdir()
            parameters = ArtifactSftpMcpStdioTests.portable_parameters(
                home=home,
                plugin_data=Path(temp) / "plugin-data",
            )
            request = "".join(
                json.dumps(frame) + "\n" for frame in (self.MODERN_DISCOVER, self.INITIALIZE)
            )
            completed = subprocess.run(
                [parameters.command],
                cwd=parameters.cwd,
                env=parameters.env,
                input=request,
                capture_output=True,
                text=True,
                timeout=180,
            )

            replies = {}
            for line in completed.stdout.splitlines():
                if line.startswith("{"):
                    frame = json.loads(line)
                    replies[frame.get("id")] = frame

            self.assertIn(2, replies, f"no reply to initialize; stdout={completed.stdout!r}")
            initialize = replies[2]
            self.assertNotIn(
                "error",
                initialize,
                "initialize was refused after a modern discover probe — the connection "
                "locked into the modern era, which makes the plugin unreachable",
            )
            self.assertEqual(initialize["result"]["serverInfo"]["name"], "artifact-sftp")
