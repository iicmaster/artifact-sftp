"""Safe, local wrappers around Artifact SFTP's existing script contracts.

The shell scripts remain the single source of truth for configuration, host-key
pinning, archive-before-upload, SFTP delivery, and privacy probes.  This module
only validates MCP input, invokes a fixed argv array, and translates the stable
script contract into structured results.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence
from urllib.parse import urlsplit

from .models import ErrorDetail, ToolOutput


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
SNAPSHOT_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,62})--([1-9][0-9]*)--([0-9]{8}T[0-9]{6}Z)\.html$")
PROFILE_V1_RE = re.compile(r"^(profile version: v1 project namespace)$")
PUBLISHED_RE = re.compile(r"^published v([1-9][0-9]*) \((?:snapshot|bundle): ([^)]+)\)$")
MAX_BUNDLE_BYTES = 10 * 1024 * 1024
def _posix_to_win(value: str) -> str:
    # Windows hosts: Git Bash child scripts print POSIX drive paths (/e/...);
    # Windows pathlib treats those as relative. Normalize to e:/... before use.
    # POSIX hosts must pass through untouched — /e/... is a genuine path there.
    if os.name != "nt":
        return value
    m = re.match(r"^/([A-Za-z])/(.+)$", value)
    return f"{m.group(1)}:/{m.group(2)}" if m else value

READ_BACK_RE = re.compile(r"^read-back: ((?:/|[A-Za-z]:[\\/]|\\\\).+)$")
SNAPSHOT_PATH_RE = re.compile(r"^snapshot: ((?:/|[A-Za-z]:[\\/]|\\\\).+)$")
HISTORY_BUNDLE_PATH_RE = re.compile(r"^history-bundle: ((?:/|[A-Za-z]:[\\/]|\\\\).+)$")
AUTH_RE = re.compile(r"^auth: (password|ssh-key|1password|s3-api-token)$")
STORAGE_DRIVER_RE = re.compile(r"^storage driver: (sftp|s3)$")
DEFAULT_TOOL_RE = re.compile(r"^default tool: (codex|openclaw|claude)$")
TOOLS = frozenset({"codex", "openclaw", "claude"})
VISIBILITIES = frozenset({"private", "public"})
WORKSPACE_FILE = ".artifact-sftp.json"
MAX_READ_BYTES = 65_536
DEFAULT_READ_BYTES = 16_384
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 1_000

IGNORED_DRAFT_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".agents",
        ".gemini",
        ".system_generated",
        "dist",
        "build",
        "out",
        "target",
        "coverage",
        "htmlcov",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".next",
        ".nuxt",
        ".output",
        "storybook-static",
        "tmp",
        "temp",
        ".cache",
        ".idea",
        ".vscode",
    }
)

_SETUP_CATEGORIES = ("runtime", "config", "connection")
_SETUP_ISSUE_MARKERS = (
    "missing",
    "invalid",
    "unsafe",
    "malformed",
    "unreadable",
    "not a ",
    "no valid ",
)
_SETUP_SECRET_RE = re.compile(
    r"(?i)([A-Z0-9_]*(?:PASS(?:WORD)?|SECRET|TOKEN|AUTHORIZATION|"
    r"PRIVATE[_-]?KEY|SSH[_-]?KEY|CREDENTIALS?)[A-Z0-9_]*)\s*[=:]\s*\S+"
)
_SETUP_PEM_RE = re.compile(r"(?i)-----BEGIN [^-]*PRIVATE KEY-----.*")


@dataclass(frozen=True)
class CommandResult:
    """A subprocess result that never needs to expose its command output to MCP."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    spawn_error: bool = False


class Runner(Protocol):
    def run(self, args: Sequence[str], *, cwd: Path, timeout: float) -> CommandResult:
        """Run a fixed argv vector without a shell."""


class SubprocessRunner:
    """Run trusted implementation scripts with a minimal MCP-owned environment."""

    _ENV_KEYS = frozenset(
        {
            "HOME",
            "PATH",
            "TMPDIR",
            "TMP",
            "TEMP",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "TERM",
            "USER",
            "USERPROFILE",
            "SystemRoot",
            "SYSTEMROOT",
            "COMSPEC",
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "XDG_CONFIG_HOME",
            "XDG_RUNTIME_DIR",
        }
    )

    @staticmethod
    def _path_without_own_runtime(path: str) -> str:
        """Drop this adapter's own virtual environment from a child's PATH.

        The scripts must never be handed an interpreter without paramiko.  The
        primary guarantee is ``ARTIFACT_SFTP_PYTHON`` (see ``_script_python``):
        this runtime declares paramiko in pyproject.toml, so the scripts run
        their helpers with it and no longer depend on whichever ``python3`` the
        system or Homebrew put first on PATH — whose site-packages are lost on
        every minor upgrade.

        This stripping stays for the fallback.  When the adapter is started
        some other way and its runtime lacks paramiko, the scripts resolve bare
        ``python3`` from PATH; ``uv run`` prepends the adapter's own venv, so
        without this they would answer about the very interpreter that cannot
        import paramiko (``setup.sh --status`` reporting ``python3-paramiko
        missing`` through MCP while a shell reports READY).
        """
        own: set[str] = set()
        for prefix in (sys.prefix, os.environ.get("VIRTUAL_ENV")):
            # Outside a virtual environment ``sys.prefix`` is the base install,
            # whose ``bin`` is where the system tools live.  Removing that would
            # be far worse than the bug being fixed.
            if not prefix or os.path.realpath(prefix) == os.path.realpath(sys.base_prefix):
                continue
            for leaf in ("bin", "Scripts"):
                own.add(os.path.normcase(os.path.realpath(Path(prefix, leaf))))
        if not own:
            return path
        kept = [
            entry
            for entry in path.split(os.pathsep)
            if entry and os.path.normcase(os.path.realpath(entry)) not in own
        ]
        return os.pathsep.join(kept) if kept else os.defpath

    @staticmethod
    def _script_python() -> str | None:
        """The interpreter the bundled scripts should run their helpers with.

        This adapter's own runtime, because pyproject.toml makes it carry
        paramiko.  Status and publish both read the same variable, so status
        always reports on the interpreter publish will use.  ``None`` when this
        runtime cannot import paramiko, leaving the scripts on their PATH
        fallback rather than pinning them to an interpreter known to fail.
        """
        if not sys.executable or importlib.util.find_spec("paramiko") is None:
            return None
        return sys.executable

    def run(
        self, args: Sequence[str], *, cwd: Path, timeout: float, profile: str | None = None
    ) -> CommandResult:
        argv = tuple(str(arg) for arg in args)
        environment = {
            key: value for key, value in os.environ.items() if key in self._ENV_KEYS
        }
        environment.setdefault("HOME", str(Path.home()))
        environment.setdefault("PATH", os.defpath)
        environment["PATH"] = self._path_without_own_runtime(environment["PATH"])
        python = self._script_python()
        if python:
            environment["ARTIFACT_SFTP_PYTHON"] = python
        # The bundled scripts are implementation details, not an agent-facing
        # command surface. This marker is deliberately set only by the adapter.
        environment["ARTIFACT_SFTP_MCP_CALL"] = "1"
        if profile is not None:
            environment["ARTIFACT_SFTP_PROFILE"] = profile
        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                env=environment,
                text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                args=argv,
                returncode=124,
                stdout="",
                stderr="",
                timed_out=True,
            )
        except OSError:
            return CommandResult(
                args=argv,
                returncode=127,
                stdout="",
                stderr="",
                spawn_error=True,
            )
        return CommandResult(
            args=argv,
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
        )


@dataclass(frozen=True)
class ServiceResponse:
    output: ToolOutput
    is_error: bool = False


class ArtifactSftpService:
    """MCP-facing operations, intentionally constrained to Artifact SFTP v1."""

    def __init__(
        self,
        *,
        plugin_root: Path | None = None,
        runner: Runner | None = None,
        start_cwd: Path | None = None,
    ) -> None:
        self.start_cwd = (start_cwd or Path.cwd()).resolve()
        self.plugin_root = self._resolve_plugin_root(plugin_root)
        self.runner = runner or SubprocessRunner()

    def setup_status(self, *, verify_connection: bool = False) -> ServiceResponse:
        """Inspect readiness, optionally including a no-write remote preflight.

        The default remains a local-only status check for API compatibility.
        When ``verify_connection`` is requested, the service invokes the
        publisher's existing ``--ping`` contract with the selected default
        tool. That path authenticates with the owner-managed configuration and
        performs a bounded no-write storage preflight; it never receives credentials in
        MCP arguments and never writes configuration, artifacts, or remote
        state. Authentication may use secure temporary files that are removed
        by the publisher before it returns.
        """

        script = self._script("skills/artifact-sftp/scripts/setup.sh")
        if isinstance(script, ServiceResponse):
            return script
        config_profile = self._config_profile(self.start_cwd, "setup_status")
        if isinstance(config_profile, ServiceResponse):
            return config_profile
        command = self._run_script(
            ("bash", str(script), "--status"), cwd=self.start_cwd, timeout=20, profile=config_profile
        )
        if command.timed_out or command.spawn_error:
            return self._server_failure("setup_status", command)
        if command.returncode not in (0, 3):
            return self._error(
                "setup_status",
                command.returncode,
                "setup_status_failed",
                "Could not inspect Artifact SFTP readiness.",
                "Ask the MCP owner to repair the pre-provisioned configuration boundary.",
            )

        lines = self._safe_lines(command.stdout)
        local_ready = command.returncode == 0 and any(line == "READY" for line in lines)
        storage_driver = self._first_match(lines, STORAGE_DRIVER_RE) or "sftp"
        auth_mode = self._first_match(lines, AUTH_RE)
        default_tool = self._first_match(lines, DEFAULT_TOOL_RE)
        profile = "v1" if self._first_match(lines, PROFILE_V1_RE) else "legacy"
        prerequisites, missing = self._setup_prerequisites(lines, overall_ready=local_ready)
        connection_probe: dict[str, object] = {
            "requested": verify_connection,
            "attempted": False,
            "status": "not_requested" if not verify_connection else "not_run",
            "operation": "authenticated_storage_preflight",
        }
        if verify_connection and local_ready:
            connection_probe = self._verify_connection(default_tool, config_profile)
            if connection_probe["status"] != "verified":
                prerequisites["connection"]["ready"] = False
                prerequisites["connection"]["status"] = str(connection_probe["status"])
                missing.append(
                    {
                        "category": "connection",
                        "code": str(connection_probe["code"]),
                        "diagnostic": str(connection_probe["diagnostic"]),
                    }
                )
        ready = local_ready and (
            not verify_connection or connection_probe["status"] == "verified"
        )
        result = {
            "ready": ready,
            "local_ready": local_ready,
            "storage_driver": storage_driver,
            "profile": profile,
            "auth_mode": auth_mode,
            "default_tool": default_tool,
            "diagnostics": lines,
            "status": "ready" if ready else "not_ready",
            "prerequisites": prerequisites,
            "missing_prerequisites": missing,
            "remote_connection": connection_probe,
            "remote_connection_checked": bool(connection_probe["attempted"]),
            "agent_action": "continue" if ready else "stop",
            # Preserve the historical meaning of this field: it describes the
            # owner-managed local config boundary, not remote reachability.
            "configuration_required": not local_ready,
            "remote_connection_required": verify_connection and not ready,
            "capabilities": [
                "git_bundle_history",
                "legacy_snapshot_migration",
                "s3_r2_driver",
            ],
        }
        if config_profile is not None:
            result["config_profile"] = config_profile
        return ServiceResponse(
            ToolOutput(ok=True, operation="setup_status", exit_code=command.returncode, result=result)
        )

    def setup_instructions(self, *, verify_connection: bool = False) -> ServiceResponse:
        """Report the MCP-only boundary without exposing a shell fallback."""

        status = self.setup_status(verify_connection=verify_connection)
        if status.is_error:
            return status
        ready = bool(status.output.result["ready"])
        local_ready = bool(status.output.result.get("local_ready", ready))
        if ready:
            result = {
                "mode": "ready",
                "agent_action": "continue",
                "setup_status": status.output.result,
            }
        elif verify_connection and local_ready:
            result = {
                "mode": "connection_verification_required",
                "agent_action": "stop",
                "setup_status": status.output.result,
                "credential_boundary": (
                    "This MCP-only agent server never receives or relays passwords, Cloudflare secrets, or private keys."
                ),
                "configuration_boundary": (
                    "The local configuration is present, but the no-write remote connection preflight failed. "
                    "An MCP owner must repair the connection boundary out of band."
                ),
            }
        else:
            result = {
                "mode": "configuration_required",
                "agent_action": "stop",
                "setup_status": status.output.result,
                "credential_boundary": (
                    "This MCP-only agent server never receives or relays passwords, Cloudflare secrets, or private keys."
                ),
                "configuration_boundary": (
                    "Artifact SFTP must be provisioned out of band before an agent can publish. "
                    "Do not execute a direct setup script as a fallback."
                ),
            }
        return ServiceResponse(
            ToolOutput(ok=True, operation="setup", exit_code=status.output.exit_code, result=result)
        )

    def publish(
        self,
        *,
        project_path: str,
        source_path: str,
        slug: str,
        tool: str,
        project: str | None = None,
        visibility: str = "private",
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ServiceResponse:
        """Publish one project-local HTML file through the hardened publisher."""

        project_arg = project
        project = self._project(project_path, "publish")
        if isinstance(project, ServiceResponse):
            return project
        source = self._source_file(source_path, project)
        if isinstance(source, ServiceResponse):
            return source
        if not SLUG_RE.fullmatch(slug):
            return self._error(
                "publish", 2, "invalid_slug", "Slug must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens.",
            )
        if tool not in TOOLS:
            return self._error(
                "publish", 2, "invalid_tool", "Tool must be codex, openclaw, or claude.",
                "Choose one supported runtime namespace.",
            )
        if visibility not in VISIBILITIES:
            return self._error(
                "publish", 2, "invalid_visibility", "Visibility must be private or public.",
                "Use private unless public sharing is intentional.",
            )
        bound = self._workspace_project(project, "publish")
        if isinstance(bound, ServiceResponse):
            return bound
        project_id: str | None = project_arg or bound
        if project_arg and bound and project_arg != bound:
            return self._error(
                "publish", 2, "project_conflict",
                "The project argument does not match the workspace binding in .artifact-sftp.json.",
                "Use one value for both, or update the workspace binding deliberately.",
            )
        if project_id is not None and not SLUG_RE.fullmatch(project_id):
            return self._error(
                "publish", 2, "invalid_project",
                "Project must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens (no leading/trailing hyphen).",
            )
        if not dry_run and not confirm:
            return self._error(
                "publish", None, "confirmation_required",
                "Publishing sends the local HTML to the configured SFTP host.",
                "Show the target to the user and call again with confirm=true after approval.",
            )
        if visibility == "public" and not dry_run and not confirm_public:
            return self._error(
                "publish", None, "public_confirmation_required",
                "Public publishing makes the artifact readable to anyone with the URL.",
                "Obtain explicit public-sharing approval and call again with confirm_public=true.",
            )

        script = self._script("skills/artifact-sftp/scripts/publish.sh")
        if isinstance(script, ServiceResponse):
            return script
        config_profile = self._config_profile(project, "publish")
        if isinstance(config_profile, ServiceResponse):
            return config_profile
        # A parent project_path must not choose the store for a deeper binding's file.
        source_profile = self._config_profile(source.parent, "publish")
        if isinstance(source_profile, ServiceResponse):
            return source_profile
        if source_profile != config_profile:
            return self._error(
                "publish", 2, "config_profile_conflict",
                "The source file belongs to a different configuration profile than project_path.",
                "Pass the project directory that owns the source file as project_path.",
            )
        argv = ["bash", str(script), "--slug", slug, "--tool", tool]
        namespace = project_id or tool
        if project_id is not None:
            argv.extend(["--project", project_id])
        if visibility == "public":
            argv.append("--public")
        if dry_run:
            argv.append("--dry-run")
        argv.append(str(source))
        command = self._run_script(argv, cwd=project, timeout=120, profile=config_profile)
        if command.timed_out or command.spawn_error:
            return self._server_failure("publish", command)
        if command.returncode != 0:
            return self._publish_failure(command.returncode, command.stderr)

        url = self._published_url(command.stdout, namespace, visibility, slug)
        if url is None:
            return self._error(
                "publish", 0, "publish_contract_error",
                "Publisher succeeded without a valid final artifact URL.",
                "Do not assume delivery; inspect the local publisher contract before retrying.",
            )
        if dry_run:
            return ServiceResponse(
                ToolOutput(
                    ok=True,
                    operation="publish",
                    exit_code=0,
                    result={
                        "status": "dry_run",
                        "dry_run": True,
                        "url": url,
                        "slug": slug,
                        "tool": tool,
                        "project": project_id,
                        "visibility": visibility,
                        "local_archive_created": False,
                    },
                )
            )

        markers = self._publish_markers(command.stderr)
        read_back = markers.get("read_back")
        snapshot = markers.get("snapshot")
        history_bundle = markers.get("history_bundle")
        if read_back is None or (snapshot is None and history_bundle is None):
            return self._error(
                "publish", 0, "publish_contract_error",
                "Publisher succeeded without the required local archive markers.",
                "Do not treat the remote URL as readable evidence; inspect the local archive gate.",
            )
        current = self._archive_details(_posix_to_win(read_back), project, "publish")
        if isinstance(current, ServiceResponse):
            return current
        if current["kind"] != "current":
            return self._error(
                "publish", 0, "publish_contract_error",
                "Publisher returned archive paths with unexpected identities.",
                "Do not retry blindly; inspect the archive path contract.",
            )
        if current["project"] != namespace or current["visibility"] != visibility or current["slug"] != slug:
            return self._error(
                "publish", 0, "publish_contract_error",
                "Publisher archive identity does not match the requested target.",
                "Stop and inspect the local project before publishing again.",
            )
        snapshot_path: str | None = None
        snapshot_filename: str | None = None
        if snapshot is not None:
            snapshot_details = self._archive_details(_posix_to_win(snapshot), project, "publish")
            if isinstance(snapshot_details, ServiceResponse):
                return snapshot_details
            if snapshot_details["kind"] != "snapshot":
                return self._error(
                    "publish", 0, "publish_contract_error",
                    "Publisher returned archive paths with unexpected identities.",
                    "Do not retry blindly; inspect the archive path contract.",
                )
            snapshot_path = snapshot_details["path"]
            snapshot_filename = snapshot_details["filename"]
        history_bundle_path: str | None = None
        if history_bundle is not None:
            bundle_details = self._bundle_details(
                _posix_to_win(history_bundle), project, namespace, visibility, slug
            )
            if isinstance(bundle_details, ServiceResponse):
                return bundle_details
            history_bundle_path = bundle_details["path"]
        version = markers.get("version")
        if history_bundle is not None and version is None:
            return self._error(
                "publish", 0, "publish_contract_error",
                "Publisher returned a history bundle marker without a published version.",
                "Do not treat the publish as complete; inspect the publisher output contract.",
            )
        result = {
            "status": "published",
            "dry_run": False,
            "url": url,
            "slug": slug,
            "tool": tool,
            "project": project_id,
            "visibility": visibility,
            "version": version,
            "read_back_path": current["path"],
            "history_bundle_path": history_bundle_path,
            "snapshot_path": snapshot_path,
            "snapshot_filename": snapshot_filename,
            "archive_sha256": current["sha256"],
            "verification": {
                "local_archive": "written",
                "privacy": "protected" if visibility == "private" else "not_applicable",
                "content": "public_hash_match" if visibility == "public" else "not_independently_byte_verified",
            },
        }
        return ServiceResponse(ToolOutput(ok=True, operation="publish", exit_code=0, result=result))

    def unpublish(
        self,
        *,
        project_path: str,
        slug: str,
        tool: str,
        project: str | None = None,
        visibility: str = "private",
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ServiceResponse:
        """Remove a published artifact slug from the remote SFTP server."""

        project_arg = project
        project = self._project(project_path, "unpublish")
        if isinstance(project, ServiceResponse):
            return project
        if not SLUG_RE.fullmatch(slug):
            return self._error(
                "unpublish", 2, "invalid_slug", "Slug must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens.",
            )
        if tool not in TOOLS:
            return self._error(
                "unpublish", 2, "invalid_tool", "Tool must be codex, openclaw, or claude.",
                "Choose one supported runtime namespace.",
            )
        if visibility not in VISIBILITIES:
            return self._error(
                "unpublish", 2, "invalid_visibility", "Visibility must be private or public.",
                "Use private unless public sharing is intentional.",
            )
        if not dry_run and not confirm:
            return self._error(
                "unpublish", None, "confirmation_required",
                "Unpublishing removes the remote HTML artifact from the SFTP host.",
                "Show the target to the user and call again with confirm=true after approval.",
            )
        if visibility == "public" and not dry_run and not confirm_public:
            return self._error(
                "unpublish", None, "public_confirmation_required",
                "Public unpublishing removes a publicly accessible URL.",
                "Obtain explicit public-sharing approval and call again with confirm_public=true.",
            )
        bound = self._workspace_project(project, "unpublish")
        if isinstance(bound, ServiceResponse):
            return bound
        project_id: str | None = project_arg or bound
        if project_arg and bound and project_arg != bound:
            return self._error(
                "unpublish", 2, "project_conflict",
                "The project argument does not match the workspace binding in .artifact-sftp.json.",
                "Use one value for both, or update the workspace binding deliberately.",
            )
        if project_id is not None and not SLUG_RE.fullmatch(project_id):
            return self._error(
                "unpublish", 2, "invalid_project",
                "Project must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens (no leading/trailing hyphen).",
            )

        script = self._script("skills/artifact-sftp/scripts/publish.sh")
        if isinstance(script, ServiceResponse):
            return script
        config_profile = self._config_profile(project, "unpublish")
        if isinstance(config_profile, ServiceResponse):
            return config_profile
        argv = ["bash", str(script), "--delete", slug, "--tool", tool]
        if project_id is not None:
            argv.extend(["--project", project_id])
        if visibility == "public":
            argv.append("--public")
        if dry_run:
            argv.append("--dry-run")
        command = self._run_script(argv, cwd=project, timeout=120, profile=config_profile)
        if command.timed_out or command.spawn_error:
            return self._server_failure("unpublish", command)
        if command.returncode != 0:
            return self._unpublish_failure(command.returncode, command.stderr)

        result = {
            "status": "dry_run" if dry_run else "unpublished",
            "dry_run": dry_run,
            "slug": slug,
            "tool": tool,
            "project": project_id,
            "visibility": visibility,
            "remote_removed": not dry_run,
            "local_archive_retained": True,
        }
        return ServiceResponse(
            ToolOutput(ok=True, operation="unpublish", exit_code=0, result=result)
        )

    def _workspace_project(self, root: Path, operation: str) -> str | None | ServiceResponse:
        """Resolve the optional v1 project namespace from the workspace binding.

        ``.artifact-sftp.json`` at the project root may carry exactly one key,
        ``"project"``. The file is optional; anything malformed fails closed
        rather than being silently ignored.
        """

        path = root / ".artifact-sftp.json"
        try:
            if path.is_symlink() or not path.is_file():
                return None
            raw = path.read_bytes()
        except OSError:
            return None
        if len(raw) > 65536:
            return self._error(
                operation, 2, "workspace_project_invalid",
                f"{WORKSPACE_FILE} is larger than 64 KiB.",
                "Keep the workspace binding to a single small JSON object.",
            )
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return self._error(
                operation, 2, "workspace_project_invalid",
                f"{WORKSPACE_FILE} is not valid JSON.",
                "Fix the JSON so it holds exactly {\"project\": \"<id>\"}.",
            )
        if not isinstance(data, dict) or set(data) != {"project"} or not isinstance(data["project"], str):
            return self._error(
                operation, 2, "workspace_project_invalid",
                f"{WORKSPACE_FILE} must hold exactly {{\"project\": \"<id>\"}}.",
                "Add the single project key, or remove the file to use the legacy layout.",
            )
        if not SLUG_RE.fullmatch(data["project"]):
            return self._error(
                operation, 2, "workspace_project_invalid",
                f"{WORKSPACE_FILE} project does not match the slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens (no leading/trailing hyphen).",
            )
        return data["project"]

    def _unpublish_failure(self, exit_code: int, stderr: str = "") -> ServiceResponse:
        if exit_code == 2:
            classified = self._project_arg_failure("unpublish", stderr)
            if classified is not None:
                return classified
        mapping = {
            2: ("invalid_input", "Publisher rejected the unpublish arguments.", "Correct the tool arguments and retry."),
            3: ("config_or_auth_failed", "Artifact SFTP configuration or authentication is not ready.", "Call artifact_sftp_status and stop; an MCP owner must provision the environment out of band."),
            5: ("remote_operation_failed", "SFTP remote deletion failed.", "Check the pinned host, account access, and remote permissions."),
        }
        code, message, recovery = mapping.get(
            exit_code,
            ("unpublish_failed", "Unpublish failed without a recognized exit code.", "Stop and ask the MCP owner to inspect the server implementation before retrying."),
        )
        return self._error("unpublish", exit_code, code, message, recovery, retryable=exit_code == 5)

    def list_inventory(
        self,
        *,
        project_path: str,
        tool: str | None = None,
        visibility: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> ServiceResponse:
        """List local artifact archives and HTML drafts in a project (Local-First)."""

        project = self._project(project_path, "list")
        if isinstance(project, ServiceResponse):
            return project

        if tool is not None and tool not in TOOLS:
            return self._error(
                "list", 2, "invalid_tool",
                f"tool must be one of: {', '.join(sorted(TOOLS))}.",
                "Filter by a valid tool namespace or omit the filter.",
            )
        if visibility is not None and visibility not in VISIBILITIES:
            return self._error(
                "list", 2, "invalid_visibility",
                f"visibility must be one of: {', '.join(sorted(VISIBILITIES))}.",
                "Filter by a valid visibility ('private' or 'public') or omit the filter.",
            )

        clamped_limit = max(1, min(limit, MAX_LIST_LIMIT))

        artifacts_root = project / "docs/artifacts"
        artifacts: list[dict[str, object]] = []
        known_archive_dirs: set[Path] = set()

        allowed_vis = (visibility,) if visibility else tuple(sorted(VISIBILITIES))

        if artifacts_root.is_dir() and not artifacts_root.is_symlink():
            # First-level directories are namespaces: legacy tool roots when the
            # name is a supported tool, otherwise a v1 project id. Reserved-root
            # discipline (ADR 0002) keeps the two unambiguous.
            if tool is not None:
                namespaces: list[str] = [tool]
            else:
                namespaces = sorted(
                    d.name for d in artifacts_root.iterdir()
                    if d.is_dir() and not d.is_symlink() and SLUG_RE.fullmatch(d.name)
                )
            for t_name in namespaces:
                t_dir = artifacts_root / t_name
                if not t_dir.is_dir() or t_dir.is_symlink():
                    continue
                for v_name in allowed_vis:
                    v_dir = t_dir / v_name
                    if not v_dir.is_dir() or v_dir.is_symlink():
                        continue
                    for slug_dir in sorted(v_dir.iterdir()):
                        if not slug_dir.is_dir() or slug_dir.is_symlink():
                            continue
                        slug = slug_dir.name
                        if not SLUG_RE.fullmatch(slug):
                            continue

                        known_archive_dirs.add(slug_dir.resolve())

                        index_file = slug_dir / "index.html"
                        index_present = index_file.is_file() and not index_file.is_symlink()
                        index_sha256 = ""
                        if index_present:
                            try:
                                index_sha256 = hashlib.sha256(index_file.read_bytes()).hexdigest()
                            except OSError:
                                pass

                        snapshots: list[tuple[int, str, Path]] = []
                        for child in slug_dir.iterdir():
                            if not child.is_file() or child.is_symlink():
                                continue
                            match = SNAPSHOT_RE.fullmatch(child.name)
                            if match and match.group(1) == slug:
                                v_num = int(match.group(2))
                                ts = match.group(3)
                                snapshots.append((v_num, ts, child))

                        snapshots.sort(key=lambda s: (s[0], s[1]))
                        artifacts.append({
                            "project": t_name,
                            "tool": t_name if t_name in TOOLS else None,
                            "visibility": v_name,
                            "slug": slug,
                            "latest_version": snapshots[-1][0] if snapshots else (1 if index_present else 0),
                            "latest_snapshot": snapshots[-1][2].name if snapshots else ("index.html" if index_present else ""),
                            "latest_timestamp": snapshots[-1][1] if snapshots else "",
                            "snapshot_count": len(snapshots),
                            "history_bundle_present": (slug_dir / "history.bundle").is_file() and not (slug_dir / "history.bundle").is_symlink(),
                            "history_bundle_path": str(slug_dir / "history.bundle") if ((slug_dir / "history.bundle").is_file() and not (slug_dir / "history.bundle").is_symlink()) else None,
                            "history_bundle_size": 0,
                            "history_bundle_version": None,
                            "archive_dir": str(slug_dir),
                            "index_present": index_present,
                            "index_sha256": index_sha256,
                            "mtime": None,
                            "_slug_dir": slug_dir,
                            "_index_file": index_file if index_present else None,
                            "_latest_snapshot_path": snapshots[-1][2] if snapshots else None,
                        })

        legacy_migration_candidates_count = sum(
            1 for item in artifacts if int(item["snapshot_count"]) > 0
        )
        total_artifacts_count = len(artifacts)
        artifacts_truncated = total_artifacts_count > clamped_limit
        if artifacts_truncated:
            artifacts = artifacts[:clamped_limit]

        # Inspect history bundles only for the truncated result window to avoid
        # N+1 subprocess storms on large project inventories.
        for item in artifacts:
            slug_dir = item.pop("_slug_dir")
            index_file = item.pop("_index_file")
            latest_snap_path = item.pop("_latest_snapshot_path")
            assert isinstance(slug_dir, Path)
            bundle_file = slug_dir / "history.bundle"
            bundle_present = bool(item["history_bundle_present"])
            bundle_size = 0
            bundle_version: int | None = None
            if bundle_present:
                try:
                    bundle_size = int(bundle_file.stat().st_size)
                except OSError:
                    pass
                bundle_version = self._inspect_bundle_version(bundle_file)
            item["history_bundle_size"] = bundle_size
            item["history_bundle_version"] = bundle_version
            snap_ver = int(item["latest_version"]) if int(item["snapshot_count"]) > 0 else 0
            latest_ver = max(snap_ver, bundle_version or 0)
            if latest_ver == 0 and bool(item["index_present"]):
                latest_ver = 1
            item["latest_version"] = latest_ver
            candidates: list[tuple[int, Path]] = []
            for p in (latest_snap_path, index_file, bundle_file if bundle_present else None):
                if p is None:
                    continue
                try:
                    candidates.append((int(p.stat().st_mtime), p))
                except OSError:
                    continue
            if candidates:
                item["mtime"] = max(c[0] for c in candidates)
            else:
                try:
                    item["mtime"] = int(slug_dir.stat().st_mtime)
                except OSError:
                    pass

        local_drafts: list[dict[str, object]] = []
        local_drafts_truncated = False

        for root, dirs, files in os.walk(project):
            dirs[:] = [d for d in dirs if d not in IGNORED_DRAFT_DIRS and not d.startswith(".")]
            root_path = Path(root).resolve()
            if any(root_path == a_dir or a_dir in root_path.parents for a_dir in known_archive_dirs):
                continue
            for f in sorted(files):
                if f.lower().endswith((".html", ".htm")):
                    f_path = Path(root) / f
                    if not f_path.is_symlink():
                        if len(local_drafts) >= clamped_limit:
                            local_drafts_truncated = True
                            break
                        draft_rel = str(f_path.relative_to(project))
                        draft_mtime: int | None = None
                        draft_size = 0
                        draft_sha256 = ""
                        try:
                            st = f_path.stat()
                            draft_mtime = int(st.st_mtime)
                            draft_size = int(st.st_size)
                            draft_sha256 = hashlib.sha256(f_path.read_bytes()).hexdigest()
                        except OSError:
                            pass
                        local_drafts.append({
                            "path": draft_rel,
                            "mtime": draft_mtime,
                            "size": draft_size,
                            "sha256": draft_sha256,
                        })
            if local_drafts_truncated:
                break

        next_action_hint = (
            f"{legacy_migration_candidates_count} artifact(s) still store duplicate legacy snapshots; "
            "call artifact_sftp_migrate with dry_run=true to preview compacting them into history.bundle."
            if legacy_migration_candidates_count > 0
            else None
        )
        result = {
            "project_path": str(project),
            "limit": clamped_limit,
            "artifacts_count": len(artifacts),
            "total_artifacts_count": total_artifacts_count,
            "artifacts_truncated": artifacts_truncated,
            "legacy_migration_candidates_count": legacy_migration_candidates_count,
            "next_action_hint": next_action_hint,
            "artifacts": artifacts,
            "local_drafts_count": len(local_drafts),
            "local_drafts_truncated": local_drafts_truncated,
            "local_drafts": local_drafts,
        }
        return ServiceResponse(
            ToolOutput(ok=True, operation="list", exit_code=0, result=result)
        )

    def migrate(
        self,
        *,
        project_path: str,
        slug: str | None = None,
        tool: str | None = None,
        project: str | None = None,
        visibility: str | None = None,
        include_remote: bool = True,
        dry_run: bool = False,
        confirm: bool = False,
        confirm_public: bool = False,
    ) -> ServiceResponse:
        """Compact legacy --<v>--<ts>.html snapshots into verified Git history bundles."""

        project_arg = project
        project_dir = self._project(project_path, "migrate")
        if isinstance(project_dir, ServiceResponse):
            return project_dir
        if slug is not None and not SLUG_RE.fullmatch(slug):
            return self._error(
                "migrate", 2, "invalid_slug",
                "Slug must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens.",
            )
        if tool is not None and tool not in TOOLS:
            return self._error(
                "migrate", 2, "invalid_tool",
                "Tool must be codex, openclaw, or claude.",
                "Choose one supported runtime namespace or omit the filter.",
            )
        if visibility is not None and visibility not in VISIBILITIES:
            return self._error(
                "migrate", 2, "invalid_visibility",
                "Visibility must be private or public.",
                "Use private or public, or omit to inspect both.",
            )
        bound = self._workspace_project(project_dir, "migrate")
        if isinstance(bound, ServiceResponse):
            return bound
        project_id: str | None = project_arg or (bound if tool is None else None)
        if project_arg and bound and project_arg != bound:
            return self._error(
                "migrate", 2, "project_conflict",
                "The project argument does not match the workspace binding in .artifact-sftp.json.",
                "Use one value for both, or update the workspace binding deliberately.",
            )
        if project_id is not None and not SLUG_RE.fullmatch(project_id):
            return self._error(
                "migrate", 2, "invalid_project",
                "Project must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens (no leading/trailing hyphen).",
            )
        if not dry_run and not confirm:
            return self._error(
                "migrate", None, "confirmation_required",
                "Migration replaces legacy duplicate snapshot files with history.bundle (and updates remote storage when include_remote=true).",
                "Preview with dry_run=true first, then call again with confirm=true after approval.",
            )
        if include_remote and visibility == "public" and not dry_run and not confirm_public:
            return self._error(
                "migrate", None, "public_confirmation_required",
                "Remote migration of public artifacts modifies remote history and removes remote legacy snapshot files.",
                "Obtain explicit approval and call again with confirm_public=true.",
            )

        script = self._script("skills/artifact-sftp/scripts/migrate_history.py")
        if isinstance(script, ServiceResponse):
            return script
        config_profile = self._config_profile(project_dir, "migrate")
        if isinstance(config_profile, ServiceResponse):
            return config_profile
        argv = [sys.executable, str(script), "--project-path", str(project_dir)]
        if slug is not None:
            argv.extend(["--slug", slug])
        if project_id is not None:
            argv.extend(["--project", project_id])
        elif tool is not None:
            argv.extend(["--tool", tool])
        if visibility is not None:
            argv.extend(["--visibility", visibility])
        if not include_remote:
            argv.append("--local-only")
        if dry_run:
            argv.append("--dry-run")
        if confirm_public:
            argv.append("--confirm-public")

        command = self._run_script(argv, cwd=project_dir, timeout=300, profile=config_profile)
        if command.timed_out or command.spawn_error:
            return self._server_failure("migrate", command)

        raw_stdout = command.stdout.strip()
        parsed: dict[str, object] | None = None
        if raw_stdout:
            try:
                loaded = json.loads(raw_stdout.splitlines()[-1])
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = None

        if parsed is None:
            return self._error(
                "migrate", command.returncode, "migrate_contract_error",
                "Migration helper did not return valid structured JSON output.",
                "Stop and ask the MCP owner to inspect the migration helper before retrying.",
            )

        if command.returncode == 0 and parsed.get("ok") is True:
            return ServiceResponse(
                ToolOutput(ok=True, operation="migrate", exit_code=0, result=parsed)
            )

        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
        err_code = str(err_obj.get("code") or "")
        err_msg = str(err_obj.get("message") or "")
        if not err_code:
            items = parsed.get("items")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("status") == "failed":
                        err_code = str(item.get("error_code") or "remote_operation_failed")
                        err_msg = str(item.get("error") or "One or more artifacts failed migration.")
                        break
        mapping = {
            "public_confirmation_required": (
                "public_confirmation_required",
                err_msg or "Public artifacts require confirm_public=true before remote migration.",
                "Obtain explicit approval for public artifacts and call again with confirm_public=true.",
                False,
            ),
            "git_missing": (
                "git_missing",
                err_msg or "The git CLI is required for artifact history bundles.",
                "Install git on the MCP host and retry migration.",
                False,
            ),
            "config_or_auth_failed": (
                "config_or_auth_failed",
                err_msg or "Artifact SFTP configuration or authentication is not ready.",
                "Call artifact_sftp_status and stop; an MCP owner must provision the environment out of band.",
                False,
            ),
            "bundle_conflict": (
                "bundle_conflict",
                err_msg or "Another publish updated the remote history bundle concurrently.",
                "Retry migration so it re-syncs the latest remote bundle before removing legacy snapshots.",
                True,
            ),
            "invalid_slug": ("invalid_slug", err_msg or "Invalid slug.", "Correct the slug argument and retry.", False),
            "invalid_tool": ("invalid_tool", err_msg or "Invalid tool.", "Correct the tool argument and retry.", False),
            "invalid_project": ("invalid_project", err_msg or "Invalid project.", "Correct the project argument and retry.", False),
            "invalid_visibility": ("invalid_visibility", err_msg or "Invalid visibility.", "Correct the visibility argument and retry.", False),
        }
        code, message, recovery, retryable = mapping.get(
            err_code,
            (
                err_code or "migrate_failed",
                err_msg or "Legacy snapshot migration failed; unmigrated legacy files were kept intact.",
                "Inspect the item details, resolve the failure, and retry migration safely.",
                err_code in {"remote_operation_failed", "bundle_conflict"},
            ),
        )
        return ServiceResponse(
            ToolOutput(
                ok=False,
                operation="migrate",
                exit_code=command.returncode,
                result=parsed,
                error=ErrorDetail(
                    code=code,
                    message=message,
                    retryable=retryable,
                    recovery=recovery,
                ),
            ),
            is_error=True,
        )

    def read(
        self,
        *,
        project_path: str,
        reference: str,
        max_bytes: int = DEFAULT_READ_BYTES,
        cursor: int = 0,
    ) -> ServiceResponse:
        """Resolve and return a bounded local archive excerpt, never a viewer fetch."""

        project = self._project(project_path, "read")
        if isinstance(project, ServiceResponse):
            return project
        if not reference.strip():
            return self._error(
                "read", 2, "invalid_reference", "Artifact reference must not be empty.",
                "Provide a canonical URL, read-back line, or local archive path.",
            )
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_READ_BYTES:
            return self._error(
                "read", 2, "invalid_max_bytes",
                f"max_bytes must be between 1 and {MAX_READ_BYTES}.",
                "Request a bounded chunk and continue with next_cursor when needed.",
            )
        if type(cursor) is not int or cursor < 0:
            return self._error(
                "read", 2, "invalid_cursor", "cursor must be a non-negative byte offset.",
                "Start at cursor=0 or use the prior next_cursor value.",
            )

        script = self._script("skills/artifact-sftp-read/scripts/read-artifact.sh")
        if isinstance(script, ServiceResponse):
            return script
        config_profile = self._config_profile(project, "read")
        if isinstance(config_profile, ServiceResponse):
            return config_profile
        command = self._run_script(
            ("bash", str(script), "--project", str(project), reference),
            cwd=project,
            timeout=20,
            profile=config_profile,
        )
        if command.timed_out or command.spawn_error:
            return self._server_failure("read", command)
        if command.returncode != 0:
            code = "invalid_reference" if command.returncode == 2 else "archive_unavailable"
            recovery = (
                "Provide a canonical Artifact SFTP reference inside this project's docs/artifacts tree."
                if command.returncode == 2
                else "Run from the publishing project or pass the correct absolute project_path."
            )
            return self._error(
                "read", command.returncode, code,
                "The requested local artifact archive is not available for safe reading.", recovery,
            )
        paths = [line.strip() for line in command.stdout.splitlines() if line.strip()]
        if len(paths) != 1 or not Path(paths[0]).is_absolute():
            return self._error(
                "read", 0, "read_contract_error",
                "Resolver succeeded without exactly one absolute local archive path.",
                "Do not fetch the viewer URL; inspect the local resolver contract.",
            )
        details = self._archive_details(paths[0], project, "read", config_profile)
        if isinstance(details, ServiceResponse):
            return details
        try:
            raw = Path(details["path"]).read_bytes()
        except OSError:
            return self._error(
                "read", 3, "archive_unavailable",
                "The local archive disappeared before it could be read safely.",
                "Retry only after confirming the publishing project's docs/artifacts archive is intact.",
            )
        end = min(cursor + max_bytes, len(raw))
        chunk = raw[cursor:end]
        result = {
            "source": details["source"],
            "archive_path": details["path"],
            "relative_archive_path": details["relative_path"],
            "artifact": {
                "tool": details["tool"],
                "visibility": details["visibility"],
                "slug": details["slug"],
                "kind": details["kind"],
                "version": details["version"],
            },
            "byte_length": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "cursor": cursor,
            "max_bytes": max_bytes,
            "content": chunk.decode("utf-8", errors="replace"),
            "truncated": end < len(raw),
            "next_cursor": end if end < len(raw) else None,
            "network_accessed": details["network_accessed"],
            "content_is_untrusted": True,
            "rendering_checked": False,
        }
        return ServiceResponse(ToolOutput(ok=True, operation="read", exit_code=0, result=result))

    def _resolve_plugin_root(self, configured: Path | None) -> Path | None:
        candidates: list[Path] = []
        if configured is not None:
            candidates.append(configured)
        env_root = os.environ.get("ARTIFACT_SFTP_PLUGIN_ROOT")
        if env_root:
            candidates.append(Path(env_root))
        for base in (self.start_cwd, Path(__file__).resolve()):
            candidates.append(base)
            candidates.extend(base.parents)
        seen: set[Path] = set()
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved in seen or not resolved.is_dir():
                continue
            seen.add(resolved)
            if (resolved / "plugin.json").is_file() and (
                resolved / "skills/artifact-sftp/scripts/publish.sh"
            ).is_file():
                return resolved
        return None

    def _script(self, relative: str) -> Path | ServiceResponse:
        if self.plugin_root is None:
            return self._error(
                "server", None, "plugin_root_not_found",
                "Artifact SFTP plugin root could not be located.",
                "Set ARTIFACT_SFTP_PLUGIN_ROOT to the absolute plugin checkout path.",
            )
        path = self.plugin_root / relative
        if path.is_symlink() or not path.is_file():
            return self._error(
                "server", None, "plugin_script_unavailable",
                "A required Artifact SFTP script is unavailable or unsafe.",
                "Reinstall the plugin from a trusted checkout and set ARTIFACT_SFTP_PLUGIN_ROOT.",
            )
        return path

    def _run_script(
        self, args: Sequence[str], *, cwd: Path, timeout: float, profile: str | None
    ) -> CommandResult:
        if profile is None:
            return self.runner.run(args, cwd=cwd, timeout=timeout)
        return self.runner.run(args, cwd=cwd, timeout=timeout, profile=profile)

    def _config_profile(self, project: Path, operation: str) -> str | None | ServiceResponse:
        """Resolve the owner's optional per-project configuration profile.

        ``~/.config/artifact-sftp/projects`` holds ``<profile>=<absolute dir>``
        lines.  ``None`` means unbound: the global configuration applies.  Any
        defect is an error, never a fallback to the global destination.
        """

        def broken(message: str) -> ServiceResponse:
            return self._error(
                operation, 3, "config_profile_invalid", message,
                "Stop; the MCP owner must repair the per-project binding out of band (docs/setup.md).",
            )

        # Directory identity is the resolved one: a symlinked spelling of a
        # bound project (or a subdirectory of one) must not read as unbound.
        project = project.resolve()
        root = Path.home() / ".config/artifact-sftp"
        try:
            info = (root / "projects").lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            return broken("The project binding file could not be checked.")
        # Windows reports synthetic mode bits, so only its file type is checked.
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o022):
            return broken("The project binding file must be a regular file writable only by its owner.")
        try:
            lines = (root / "projects").read_text(encoding="utf-8-sig").split("\n")
        except (OSError, UnicodeDecodeError):
            return broken("The project binding file is unreadable.")

        # Directory identity, not path text: a differently cased spelling on a
        # case-insensitive filesystem must not slip past its binding.
        bindings: dict[tuple[int, int], str] = {}
        for number, line in enumerate(lines, 1):
            line = line.rstrip("\r")
            if not line.strip() or line.startswith("#"):
                continue
            name, _, directory = line.partition("=")
            if (
                not SLUG_RE.fullmatch(name)
                or directory != directory.strip()
                or "\0" in directory
                or not Path(directory).is_absolute()
            ):
                return broken(f"Project binding line {number} is not <profile>=<absolute project dir>.")
            try:
                found = os.stat(directory)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                # It may be the current project under another path, so never skip it.
                return broken(f"The directory on project binding line {number} could not be checked.")
            if not stat.S_ISDIR(found.st_mode):
                return broken(f"Project binding line {number} does not name a directory.")
            if bindings.setdefault((found.st_dev, found.st_ino), name) != name:
                return broken(f"Project binding line {number} binds a directory to a second profile.")

        def covering(directory: Path) -> list[tuple[int, int]] | None:
            """Bound directories at or above this one, deepest first.

            An ancestor that exists but cannot be checked (permission denied,
            symlink loop) may be the bound one: fail closed, never skip it.
            """

            keys = []
            for candidate in (directory, *directory.parents):
                try:
                    found = os.stat(candidate)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    return None
                if (found.st_dev, found.st_ino) in bindings:
                    keys.append((found.st_dev, found.st_ino))
            return keys

        bound = covering(project)
        if bound is None:
            return broken("A directory above this project could not be checked.")
        main, linked = self._main_checkout(project)
        mapped = covering(main) if main is not None else []
        if mapped is None:
            return broken("A directory above this project's main checkout could not be checked.")
        # A worktree nested in its main checkout may map to a deeper binding there.
        if mapped and (not bound or bound[0] in mapped):
            if linked:
                bound = mapped
            elif not bound or bound[0] != mapped[0]:
                return self._error(
                    operation, 3, "config_profile_worktree_stale",
                    "This Git worktree no longer matches the records of a repository bound to a profile.",
                    "Run `git worktree repair` in the worktree, or bind its directory directly (docs/setup.md).",
                )
        if not bound:
            return None
        profile = bindings[bound[0]]

        config = root / "profiles" / profile / "config"
        try:
            dir_unsafe = any(path.is_symlink() for path in config.parents[:2])
            info = config.lstat()
            directory = config.parent.lstat()
        except OSError:
            return broken(f"Profile {profile} is bound to this project but its config is missing or unreadable.")
        if dir_unsafe or not stat.S_ISDIR(directory.st_mode):
            return broken(f"Profile {profile} directory must be a real directory, not reached through a symlink.")
        if os.name != "nt" and stat.S_IMODE(directory.st_mode) != 0o700:
            return broken(f"Profile {profile} directory must be mode 0700.")
        if config.is_symlink() or not stat.S_ISREG(info.st_mode):
            return broken(f"Profile {profile} config must be a regular file, not reached through a symlink.")
        if os.name != "nt" and stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
            return broken(f"Profile {profile} config must be mode 0600 or 0400.")
        return profile

    @staticmethod
    def _main_checkout(project: Path) -> tuple[Path | None, bool]:
        """Map a path inside a linked Git worktree to its main checkout.

        A repository can write any ``.git`` pointer it likes, so the link is
        confirmed only when the main repository's own ``worktrees/<n>/gitdir``
        names this worktree back. An unconfirmed pointer (moved or pruned
        worktree, or a copy) is returned with ``False`` and never selects a
        profile.
        """

        for top in (project, *project.parents):
            pointer = top / ".git"
            try:
                if pointer.is_symlink() or not pointer.is_file():
                    continue
                text = pointer.read_text(encoding="utf-8")
                if not text.startswith("gitdir: "):
                    continue
                admin = (top / text[len("gitdir: "):].rstrip("\r\n")).resolve()
                if admin.parent.name != "worktrees":
                    continue
                common = admin.parent.parent
                main = common
                if common.name == ".git":
                    main = common.parent / project.relative_to(top)
                    # A symlink inside a forged main checkout could lead to a bound project.
                    if main.resolve() != main:
                        main = common.parent
                try:
                    back = admin / (admin / "gitdir").read_text(encoding="utf-8").rstrip("\r\n")
                    linked = back.name == ".git" and os.path.samefile(back.parent, top)
                except (OSError, ValueError):  # ValueError: UnicodeDecodeError, NUL byte
                    linked = False
                return main, linked
            except (OSError, ValueError, RuntimeError):  # RuntimeError: symlink loop before Python 3.13
                continue
        return None, False

    def _project(self, value: str, operation: str) -> Path | ServiceResponse:
        if not value:
            return self._error(
                operation, 2, "project_path_required",
                "project_path must be an absolute project directory.",
                "Pass the project that owns docs/artifacts and the HTML source.",
            )
        path = Path(value)
        if not path.is_absolute() or path.is_symlink() or not path.is_dir():
            return self._error(
                operation, 2, "invalid_project_path",
                "project_path must be an existing, non-symlink absolute directory.",
                "Pass the canonical absolute publishing-project path.",
            )
        return path.resolve()

    def _source_file(self, value: str, project: Path) -> Path | ServiceResponse:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = project / candidate
        if candidate.is_symlink() or not candidate.is_file():
            return self._error(
                "publish", 2, "invalid_source_path",
                "source_path must name a regular local HTML file.",
                "Write the artifact into the selected project and pass its path.",
            )
        try:
            source = candidate.resolve(strict=True)
            source.relative_to(project)
        except (OSError, ValueError):
            return self._error(
                "publish", 2, "source_outside_project",
                "source_path must resolve inside project_path.",
                "Stage the HTML inside the selected project before publishing.",
            )
        if source.suffix.lower() not in {".html", ".htm"}:
            return self._error(
                "publish", 2, "invalid_source_extension",
                "Artifact SFTP only publishes .html or .htm files.",
                "Create an HTML artifact inside the selected project first.",
            )
        return source

    def _archive_details(
        self, value: str, project: Path, operation: str, config_profile: str | None = None
    ) -> dict[str, object] | ServiceResponse:
        candidate = Path(value)
        if not candidate.is_absolute() or candidate.is_symlink() or not candidate.is_file():
            return self._error(
                operation, 3, "unsafe_archive_path",
                "Local archive path is missing, unsafe, or not a regular file.",
                "Use the publishing project's verified docs/artifacts archive or remote SFTP fetch.",
            )
        try:
            stat_info = candidate.stat()
            if stat_info.st_size > 5 * 1024 * 1024:
                return self._error(
                    operation, 2, "oversized_artifact",
                    f"Artifact file size ({stat_info.st_size} bytes) exceeds the 5 MiB safety limit.",
                    "Artifact SFTP artifacts must be 5 MiB or smaller.",
                )
        except OSError:
            return self._error(
                operation, 3, "unsafe_archive_path",
                "Local archive path could not be checked safely.",
                "Use the publishing project's verified docs/artifacts archive.",
            )

        source = "local_archive"
        network_accessed = False
        relative: Path | None = None
        try:
            resolved = candidate.resolve(strict=True)
            archive_root = (project / "docs/artifacts").resolve(strict=True)
            relative = resolved.relative_to(archive_root)
            source = "local_archive"
            network_accessed = False
        except (OSError, ValueError):
            pass

        # Remote cache paths are ONLY accepted for read operations (never for publish custody verification)
        if relative is None and operation == "read":
            # The cache directory encodes the driver, so provenance reflects
            # which transport actually delivered the bytes.
            cache_base = Path.home() / ".cache/artifact-sftp"
            if config_profile is not None:
                cache_base = cache_base / "profiles" / config_profile
            for cache_name, cache_source in (
                ("remote", "remote_sftp"),
                ("remote-s3", "remote_s3"),
            ):
                try:
                    resolved = candidate.resolve(strict=True)
                    cache_root = (cache_base / cache_name).resolve(strict=True)
                    relative = resolved.relative_to(cache_root)
                    source = cache_source
                    network_accessed = True
                    break
                except (OSError, ValueError):
                    continue

        if relative is None:
            return self._error(
                operation, 2, "archive_outside_project",
                "Resolved artifact archive is outside this project's docs/artifacts tree"
                + (" and remote cache." if operation == "read" else "."),
                "Do not use an arbitrary local path as an Artifact SFTP read-back archive.",
            )

        parts = relative.parts
        if len(parts) != 4 or not SLUG_RE.fullmatch(parts[0]) or parts[1] not in VISIBILITIES or not SLUG_RE.fullmatch(parts[2]):
            return self._error(
                operation, 2, "invalid_archive_identity",
                "Archive path does not match the Artifact SFTP layout.",
                "Use the read-back path returned by the publisher, a canonical artifact URL, or remote SFTP fetch.",
            )
        filename = parts[3]
        kind = "current" if filename == "index.html" else "snapshot"
        version: int | None = None
        if kind == "snapshot":
            match = SNAPSHOT_RE.fullmatch(filename)
            if match is None or match.group(1) != parts[2]:
                return self._error(
                    operation, 2, "invalid_archive_identity",
                    "Snapshot filename does not match the artifact slug/version contract.",
                    "Use an immutable snapshot produced by Artifact SFTP.",
                )
            version = int(match.group(2))
        try:
            archive_sha256 = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError:
            return self._error(
                operation, 3, "unsafe_archive_path",
                "Local archive path could not be read safely.",
                "Use the publishing project's verified docs/artifacts archive.",
            )
        return {
            "source": source,
            "network_accessed": network_accessed,
            "path": str(resolved),
            "relative_path": str(relative),
            "project": parts[0],
            "tool": parts[0] if parts[0] in TOOLS else None,
            "visibility": parts[1],
            "slug": parts[2],
            "filename": filename,
            "kind": kind,
            "version": version,
            "sha256": archive_sha256,
        }

    def _project_arg_failure(self, operation: str, stderr: str) -> ServiceResponse | None:
        """Map the publisher's specific project-argument refusals to codes."""

        if "project is required in a v1 profile" in stderr:
            return self._error(
                operation, 2, "project_required",
                "A v1 profile (PROFILE_VERSION=2) publishes under a project namespace and requires one.",
                "Pass project=... or create .artifact-sftp.json with {\"project\": \"<id>\"} at the project root.",
            )
        if "--project requires a v1 profile" in stderr:
            return self._error(
                operation, 2, "project_unsupported_in_legacy_profile",
                "This profile has no PROFILE_VERSION=2 marker, so it keeps the legacy /tool/ layout and cannot take a project.",
                "Remove the project argument, or have the owner provision a v1 profile.",
            )
        if "reserved project id" in stderr:
            return self._error(
                operation, 2, "reserved_project_id",
                "codex, openclaw, and claude are reserved as legacy tool namespaces while legacy artifacts coexist.",
                "Choose a different project name.",
            )
        if "invalid project" in stderr:
            return self._error(
                operation, 2, "invalid_project",
                "Project must match the Artifact SFTP slug format.",
                "Use 1–63 lowercase letters, digits, and single hyphens (no leading/trailing hyphen).",
            )
        return None

    def _published_url(self, stdout: str, namespace: str, visibility: str, slug: str) -> str | None:
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not lines:
            return None
        value = lines[-1]
        parsed = urlsplit(value)
        expected = f"/{namespace}/{visibility}/{slug}/"
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        if parsed.query or parsed.fragment or parsed.path.rstrip("/") + "/" != expected:
            return None
        return value

    def _bundle_details(
        self,
        value: str,
        project: Path,
        namespace: str,
        visibility: str,
        slug: str,
    ) -> dict[str, object] | ServiceResponse:
        candidate = Path(value)
        if not candidate.is_absolute() or candidate.is_symlink() or not candidate.is_file():
            return self._error(
                "publish", 3, "unsafe_archive_path",
                "Local history bundle path is missing, unsafe, or not a regular file.",
                "Use the publishing project's verified docs/artifacts archive.",
            )
        try:
            stat_info = candidate.stat()
            if stat_info.st_size == 0:
                return self._error(
                    "publish", 2, "publish_contract_error",
                    "Local history bundle is empty (0 bytes).",
                    "Do not treat an empty bundle as valid history; republish or inspect the bundle helper.",
                )
            if stat_info.st_size > MAX_BUNDLE_BYTES:
                return self._error(
                    "publish", 2, "oversized_bundle",
                    f"History bundle size ({stat_info.st_size} bytes) exceeds the 10 MiB safety limit.",
                    "Artifact history bundles must be 10 MiB or smaller.",
                )
        except OSError:
            return self._error(
                "publish", 3, "unsafe_archive_path",
                "Local history bundle path could not be checked safely.",
                "Use the publishing project's verified docs/artifacts archive.",
            )
        try:
            resolved = candidate.resolve(strict=True)
            archive_root = (project / "docs/artifacts").resolve(strict=True)
            relative = resolved.relative_to(archive_root)
        except (OSError, ValueError):
            return self._error(
                "publish", 2, "archive_outside_project",
                "Resolved history bundle is outside this project's docs/artifacts tree.",
                "Do not use an arbitrary local path as an Artifact SFTP history bundle.",
            )
        if relative.parts != (namespace, visibility, slug, "history.bundle"):
            return self._error(
                "publish", 2, "publish_contract_error",
                "Publisher history bundle identity does not match the requested target.",
                "Stop and inspect the local project before publishing again.",
            )
        return {"path": str(resolved), "size": int(stat_info.st_size)}

    def _inspect_bundle_version(self, bundle_path: Path) -> int | None:
        if self.plugin_root is None:
            return None
        helper = self.plugin_root / "skills/artifact-sftp/scripts/history_bundle.py"
        if helper.is_symlink() or not helper.is_file():
            return None
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(Path.home()),
            "ARTIFACT_SFTP_MCP_CALL": "1",
        }
        for key in ("SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"):
            if key in os.environ:
                env[key] = os.environ[key]
        try:
            completed = subprocess.run(
                [sys.executable, str(helper), "inspect", str(bundle_path)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode != 0:
            return None
        for line in completed.stdout.splitlines():
            if line.startswith("version: "):
                raw_ver = line[len("version: "):].strip()
                if raw_ver.isdigit():
                    return int(raw_ver)
        return None

    def _publish_markers(self, stderr: str) -> dict[str, object]:
        markers: dict[str, object] = {}
        for line in stderr.splitlines():
            if match := READ_BACK_RE.fullmatch(line):
                markers["read_back"] = match.group(1)
            elif match := HISTORY_BUNDLE_PATH_RE.fullmatch(line):
                markers["history_bundle"] = match.group(1)
            elif match := SNAPSHOT_PATH_RE.fullmatch(line):
                markers["snapshot"] = match.group(1)
            elif match := PUBLISHED_RE.fullmatch(line):
                markers["version"] = int(match.group(1))
        return markers

    def _publish_failure(self, exit_code: int, stderr: str = "") -> ServiceResponse:
        if exit_code == 2:
            classified = self._project_arg_failure("publish", stderr)
            if classified is not None:
                return classified
        if exit_code == 3 and "git CLI is required" in stderr:
            return self._error(
                "publish", 3, "git_missing",
                "The git CLI is required for artifact history bundles but was not found on PATH.",
                "Install git on the MCP host and retry publishing.",
            )
        if exit_code == 4 and "shared-origin audit gate" in stderr:
            return self._error(
                "publish", 4, "external_content_blocked",
                "The publisher's shared-origin audit gate detected external active content (artifact-audit Dimension 5).",
                "Rewrite the highlighted source as inline or relative; the gate has no override.",
            )
        if exit_code == 5 and "concurrent publish conflict" in stderr:
            return self._error(
                "publish", 5, "bundle_conflict",
                "Another publish updated the remote history bundle concurrently; the live index was left unchanged.",
                "Retry publishing so the publisher re-syncs the latest remote bundle and commits the next version.",
                retryable=True,
            )
        mapping = {
            2: ("invalid_input", "Publisher rejected the requested input.", "Correct the tool arguments and retry."),
            3: ("config_or_auth_failed", "Artifact SFTP configuration or authentication is not ready.", "Call artifact_sftp_status and stop; an MCP owner must provision the environment out of band."),
            4: ("secret_scan_blocked", "Publisher detected a possible secret and blocked upload.", "Remove the secret; the MCP server deliberately does not expose the unsafe override."),
            5: ("remote_operation_failed", "SFTP upload or remote-state operation failed.", "Check the pinned host and account access. If the slug already exists from another machine: update this project's docs/artifacts copy if it has one (e.g. git pull), otherwise call artifact_sftp_read on it first; then publish again."),
            6: ("served_content_mismatch", "Published content did not pass its verification check.", "Do not share the URL; inspect the host and retry only after resolving the mismatch."),
            7: ("private_exposed", "The requested private artifact was publicly reachable.", "URL withheld. Fix the access policy before publishing another private artifact."),
            8: ("privacy_inconclusive", "Private protection could not be verified conclusively.", "URL withheld. Investigate the access gate rather than assuming privacy."),
            9: ("local_archive_failed", "The required local archive could not be written safely.", "Fix the project docs/artifacts path before retrying upload."),
        }
        code, message, recovery = mapping.get(
            exit_code,
            ("publish_failed", "Publisher failed without a recognized exit code.", "Stop and ask the MCP owner to inspect the trusted implementation before retrying."),
        )
        return self._error(
            "publish", exit_code, code, message, recovery,
            url_withheld=exit_code in {6, 7, 8}, retryable=exit_code == 5,
        )

    def _server_failure(self, operation: str, command: CommandResult) -> ServiceResponse:
        if command.timed_out:
            message = "Artifact SFTP command timed out without a usable result."
            recovery = "Check local connectivity and the SFTP host, then retry once the cause is known."
            code = "command_timed_out"
        else:
            message = "Artifact SFTP command could not be started."
            recovery = "Verify the local shell and the trusted plugin checkout."
            code = "command_unavailable"
        return self._error(operation, command.returncode, code, message, recovery, retryable=True)

    def _error(
        self,
        operation: str,
        exit_code: int | None,
        code: str,
        message: str,
        recovery: str,
        *,
        url_withheld: bool = False,
        retryable: bool = False,
    ) -> ServiceResponse:
        return ServiceResponse(
            ToolOutput(
                ok=False,
                operation=operation,
                exit_code=exit_code,
                error=ErrorDetail(
                    code=code,
                    message=message,
                    retryable=retryable,
                    recovery=recovery,
                    url_withheld=url_withheld,
                ),
            ),
            is_error=True,
        )

    def _verify_connection(
        self, default_tool: str | None, config_profile: str | None = None
    ) -> dict[str, object]:
        """Run a bounded, no-write authenticated SFTP preflight.

        The publisher owns authentication, host-key verification, and transport
        selection for every supported auth mode. Passing only a fixed list
        operation and the already validated default tool keeps secrets and
        connection details inside the owner-managed config boundary.
        """

        probe: dict[str, object] = {
            "requested": True,
            "attempted": False,
            "status": "not_run",
            "operation": "authenticated_storage_preflight",
        }
        if default_tool not in TOOLS:
            probe.update(
                {
                    "status": "invalid_local_configuration",
                    "code": "default_tool_missing",
                    "diagnostic": "default tool is unavailable for remote preflight",
                }
            )
            return probe

        script = self._script("skills/artifact-sftp/scripts/publish.sh")
        if isinstance(script, ServiceResponse):
            error = script.output.error
            probe.update(
                {
                    "status": "local_script_unavailable",
                    "code": error.code if error else "plugin_script_unavailable",
                    "diagnostic": "trusted publisher is unavailable for remote preflight",
                }
            )
            return probe

        command = self._run_script(
            ("bash", str(script), "--ping", "--tool", default_tool),
            cwd=self.start_cwd,
            timeout=100,
            profile=config_profile,
        )
        probe["attempted"] = True
        if command.timed_out:
            probe.update(
                {
                    "status": "timed_out",
                    "code": "remote_connection_timed_out",
                    "diagnostic": "no-write remote connection preflight timed out",
                }
            )
            return probe
        if command.spawn_error:
            probe.update(
                {
                    "status": "unavailable",
                    "code": "remote_connection_unavailable",
                    "diagnostic": "no-write remote connection preflight could not start",
                }
            )
            return probe
        if command.returncode == 0:
            probe.update(
                {
                    "status": "verified",
                    "code": "remote_connection_verified",
                    "diagnostic": "no-write remote connection preflight succeeded",
                    "exit_code": 0,
                }
            )
            return probe

        code = "remote_connection_config_or_auth_failed" if command.returncode == 3 else "remote_connection_failed"
        probe.update(
            {
                "status": "failed",
                "code": code,
                "diagnostic": "no-write remote connection preflight failed",
                "exit_code": command.returncode,
            }
        )
        return probe

    @classmethod
    def _setup_prerequisites(
        cls,
        lines: Sequence[str],
        *,
        overall_ready: bool,
    ) -> tuple[dict[str, dict[str, object]], list[dict[str, str]]]:
        """Turn the setup script's stable status lines into safe structured checks.

        ``setup.sh --status`` intentionally does not print configuration values,
        but keeping this translation here makes the MCP contract useful on a
        fresh machine without asking an agent to interpret shell output. The
        status script only checks local prerequisites; this method must never
        turn a local ``READY`` into a claim that the remote host was contacted.
        """

        grouped: dict[str, dict[str, object]] = {
            category: {
                "ready": False,
                "status": "not_checked",
                "diagnostics": [],
            }
            for category in _SETUP_CATEGORIES
        }
        missing: list[dict[str, str]] = []
        checked: dict[str, bool] = {category: False for category in _SETUP_CATEGORIES}

        for line in lines:
            category = cls._setup_category(line)
            if category is None:
                continue
            checked[category] = True
            diagnostics = grouped[category]["diagnostics"]
            assert isinstance(diagnostics, list)
            diagnostics.append(line)
            if not cls._setup_line_is_issue(line):
                continue

            reason = cls._setup_issue_reason(line)
            code = cls._setup_issue_code(line, reason)
            grouped[category]["ready"] = False
            grouped[category]["status"] = reason
            missing.append(
                {
                    "category": category,
                    "code": code,
                    "diagnostic": line,
                }
            )

        for category in _SETUP_CATEGORIES:
            if not checked[category]:
                # A dependency branch is only evaluated after a valid config
                # selects an auth mode. Keep that distinction visible on a
                # fresh machine instead of claiming that it passed.
                if overall_ready:
                    grouped[category]["ready"] = True
                    grouped[category]["status"] = "ready"
                continue
            if not any(item["category"] == category for item in missing):
                grouped[category]["ready"] = True
                grouped[category]["status"] = "ready"

        return grouped, missing

    @staticmethod
    def _setup_category(line: str) -> str | None:
        """Map stable setup status prefixes to an agent-facing category."""

        prefix = line.split(":", 1)[0].strip().lower()
        if prefix == "dependency":
            return "runtime"
        if prefix in {"config directory", "config", "config key", "default tool", "storage driver"}:
            return "config"
        if prefix in {"auth", "config port", "known_hosts", "ssh key"}:
            return "connection"
        return None

    @staticmethod
    def _setup_line_is_issue(line: str) -> bool:
        lower = line.lower()
        return lower.startswith("not ready") or any(
            marker in lower for marker in _SETUP_ISSUE_MARKERS
        )

    @staticmethod
    def _setup_issue_reason(line: str) -> str:
        lower = line.lower()
        if "missing" in lower or "unreadable" in lower:
            return "missing"
        return "invalid"

    @staticmethod
    def _setup_issue_code(line: str, reason: str) -> str:
        prefix = line.split(":", 1)[0].strip().lower()
        prefix = re.sub(r"[^a-z0-9]+", "_", prefix).strip("_") or "setup"
        return f"{prefix}_{reason}"

    @staticmethod
    def _safe_lines(value: str) -> list[str]:
        lines: list[str] = []
        for raw in value.splitlines():
            line = raw.strip()
            if not line:
                continue
            line = _SETUP_SECRET_RE.sub(r"\1=<redacted>", line)
            line = _SETUP_PEM_RE.sub("-----BEGIN PRIVATE KEY-----=<redacted>", line)
            line = re.sub(r"op://\S+", "op://<redacted>", line)
            line = re.sub(r"https?://\S+", "<url-redacted>", line)
            lines.append(line[:300])
        return lines[:30]

    @staticmethod
    def _first_match(lines: Sequence[str], pattern: re.Pattern[str]) -> str | None:
        for line in lines:
            if match := pattern.fullmatch(line):
                return match.group(1)
        return None
