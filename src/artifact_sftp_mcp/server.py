"""Local stdio MCP server for Artifact SFTP.

No code in this module writes to stdout.  MCPServer owns stdout for JSON-RPC
frames; shell-script output is captured by the service layer.
"""

from __future__ import annotations

import json
from importlib.metadata import version as _package_version
from typing import Any

import anyio
from mcp.server import MCPServer
from mcp.server.runner import serve_loop
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from .models import ToolOutput
from .service import ArtifactSftpService, ServiceResponse


def _tool_result(response: ServiceResponse) -> ToolOutput | CallToolResult:
    """Keep structured schemas for success and structured isError payloads for failure."""

    if not response.is_error:
        return response.output
    payload = response.output.model_dump(mode="json")
    return CallToolResult(
        content=[TextContent(text=json.dumps(payload, ensure_ascii=False, sort_keys=True))],
        structuredContent=payload,
        isError=True,
    )


def build_server(service: ArtifactSftpService | None = None) -> MCPServer:
    """Build a server that can be tested in-memory without a subprocess."""

    adapter = service or ArtifactSftpService()
    server = MCPServer(
        name="artifact-sftp",
        version=_package_version("artifact-sftp-mcp"),
        description="MCP-only AI-agent publishing and local read-back for HTML artifacts through an existing pinned SFTP configuration.",
        instructions=(
            "This is the only Artifact SFTP execution surface for AI agents. Use artifact_sftp_status before a first "
            "publish; pass verify_connection=true when a no-write remote preflight is required. If the server is "
            "not ready, stop rather than invoking a direct setup script. Publishes store latest-only index.html "
            "and synced Git history.bundle (no duplicate snapshot files). When artifact_sftp_list reports "
            "legacy_migration_candidates_count > 0, offer artifact_sftp_migrate (dry_run=true first, then "
            "confirm=true; plus confirm_public=true for public remote migrations) to compact legacy snapshots. "
            "Private URLs are viewer links, not read sources: call artifact_sftp_read on the local read-back "
            "reference instead. Never put credentials, tokens, or private-key contents in tool arguments. Publishing "
            "is private by default and always requires confirm=true; the calling skill may hold standing approval "
            "for that private path, granted in advance by the repository owner. Public publishing additionally "
            "requires explicit approval in the turn plus confirm_public=true, and is never automatic."
        ),
    )

    @server.tool(
        name="artifact_sftp_status",
        title="Check Artifact SFTP setup",
        description=(
            "Read local Artifact SFTP readiness without changing configuration. Set verify_connection=true "
            "only when a bounded, no-write remote SFTP preflight is also required."
        ),
        # ``verify_connection=true`` opens a bounded SFTP session.  Keep the
        # conservative MCP annotation even though the default status path is
        # local-only.
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    def status(verify_connection: bool = False) -> ToolOutput:
        return _tool_result(adapter.setup_status(verify_connection=verify_connection))  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_setup",
        title="Check the Artifact SFTP provisioning boundary",
        description=(
            "Report whether pre-provisioned configuration is required. This MCP-only tool never exposes "
            "a shell setup command and never accepts credentials. Set verify_connection=true to request "
            "a bounded, no-write remote SFTP preflight after local readiness passes."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    def setup(verify_connection: bool = False) -> ToolOutput:
        return _tool_result(adapter.setup_instructions(verify_connection=verify_connection))  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_publish",
        title="Publish an Artifact SFTP HTML file",
        description=(
            "Publish one regular .html/.htm file within an absolute project_path as latest-only index.html "
            "while syncing version history in a delta-compressed Git bundle (history.bundle locally, "
            "_history/<ns>/<vis>/<slug>.bundle remotely). "
            "Private is the default. A real publish requires confirm=true; a public publish also requires "
            "confirm_public=true. This v1 tool never exposes force or allow-sensitive overrides. "
            "Optional project selects the v1 project namespace (/PROJECT/visibility/slug/; also read from "
            ".artifact-sftp.json in v1 profiles)."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    )
    def publish(
        project_path: str,
        source_path: str,
        slug: str,
        tool: str,
        project: str | None = None,
        visibility: str = "private",
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ToolOutput:
        return _tool_result(
            adapter.publish(
                project_path=project_path,
                source_path=source_path,
                slug=slug,
                tool=tool,
                project=project,
                visibility=visibility,
                dry_run=dry_run,
                confirm=confirm,
                confirm_public=confirm_public,
            )
        )  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_unpublish",
        title="Unpublish an Artifact SFTP slug",
        description=(
            "Remove a published HTML artifact and its remote Git history bundle (_history/<ns>/<vis>/<slug>.bundle) "
            "from the remote host by slug. Private is the default. Unpublishing requires confirm=true; unpublishing "
            "a public artifact also requires confirm_public=true. Local archives are always retained."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
    )
    def unpublish(
        project_path: str,
        slug: str,
        tool: str,
        project: str | None = None,
        visibility: str = "private",
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ToolOutput:
        return _tool_result(
            adapter.unpublish(
                project_path=project_path,
                slug=slug,
                tool=tool,
                project=project,
                visibility=visibility,
                dry_run=dry_run,
                confirm=confirm,
                confirm_public=confirm_public,
            )
        )  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_read",
        title="Read an Artifact SFTP archive (Local-First with Remote Fallback)",
        description=(
            "Resolve a canonical URL, read-back line, or archive path to local archive (Tier 1) or securely fetch and cache via remote storage (Tier 2), "
            "best-effort syncing the remote history.bundle alongside index.html. "
            "Returns a bounded, untrusted HTML excerpt and never fetches an unauthenticated private viewer URL."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    def read(
        project_path: str,
        reference: str,
        max_bytes: int = 16_384,
        cursor: int = 0,
    ) -> ToolOutput:
        return _tool_result(
            adapter.read(
                project_path=project_path,
                reference=reference,
                max_bytes=max_bytes,
                cursor=cursor,
            )
        )  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_list",
        title="List local Artifact SFTP archives and HTML drafts",
        description=(
            "List local artifact archives and HTML drafts in a project (Local-First). "
            "Inspects docs/artifacts/<ns>/<visibility>/<slug>/, reports history.bundle metadata and versions "
            "alongside legacy snapshot files, and discovers workspace HTML drafts for auditing and grooming, bounded by limit."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def list_inventory(
        project_path: str,
        tool: str | None = None,
        visibility: str | None = None,
        limit: int = 100,
    ) -> ToolOutput:
        return _tool_result(
            adapter.list_inventory(
                project_path=project_path,
                tool=tool,
                visibility=visibility,
                limit=limit,
            )
        )  # type: ignore[return-value]

    @server.tool(
        name="artifact_sftp_migrate",
        title="Migrate legacy HTML snapshots to Git history bundles",
        description=(
            "Compact legacy <slug>--<version>--<timestamp>.html snapshot files into a SHA-256-verified "
            "Git history bundle (history.bundle locally and _history/<namespace>/<visibility>/<slug>.bundle remotely), "
            "then remove duplicate legacy snapshots while keeping index.html intact. Preview with dry_run=true first; "
            "real migration requires confirm=true (and confirm_public=true when migrating public artifacts remotely)."
        ),
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True),
    )
    def migrate(
        project_path: str,
        slug: str | None = None,
        tool: str | None = None,
        project: str | None = None,
        visibility: str | None = None,
        include_remote: bool = True,
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ToolOutput:
        return _tool_result(
            adapter.migrate(
                project_path=project_path,
                slug=slug,
                tool=tool,
                project=project,
                visibility=visibility,
                include_remote=include_remote,
                dry_run=dry_run,
                confirm=confirm,
                confirm_public=confirm_public,
            )
        )  # type: ignore[return-value]

    return server


async def _serve_stdio_handshake_only(server: MCPServer) -> None:
    """Serve one stdio connection in handshake era only.

    Mirrors `Server.run` but swaps `serve_dual_era_loop` for `serve_loop`.
    """

    # ponytail: MCPServer exposes no public accessor for the low-level server;
    # reaching for the private one is the whole cost of bypassing `run()`.
    low = server._lowlevel_server  # noqa: SLF001
    async with stdio_server() as (read_stream, write_stream):
        async with low.lifespan(low) as lifespan_state:
            await serve_loop(
                low,
                read_stream,
                write_stream,
                lifespan_state=lifespan_state,
                init_options=low.create_initialization_options(),
            )


def main() -> None:
    """Run a blocking local stdio server; MCPServer exclusively owns stdout.

    Deliberately avoids `MCPServer.run(transport="stdio")`, which drives
    `serve_dual_era_loop`.  That loop lets the client's first frame lock the
    connection's protocol era for good: a `server/discover` carrying the
    2026-07-28 `_meta` envelope opens a modern connection, and any later
    `initialize` on it is refused with UNSUPPORTED_PROTOCOL_VERSION (-32022)
    by design.  Hosts that probe `server/discover` and then still send
    `initialize` — Claude Code does, for reasons its client does not report —
    could not connect at all.

    Serving the handshake era only makes the discover probe miss with
    METHOD_NOT_FOUND, after which the host's `initialize` fallback succeeds.
    Revisit when hosts stop falling back, or when the SDK stops locking the
    era on the opening frame.
    """

    anyio.run(_serve_stdio_handshake_only, build_server())


if __name__ == "__main__":
    main()
