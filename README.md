**English** · [ภาษาไทย](README.th.md)

# Artifact SFTP

Artifact SFTP carries a document from draft to a stable URL on your own SFTP-backed web
host or Cloudflare R2 / S3-compatible object storage — and ships the editorial skills that
make the document worth publishing. It is a plugin for Codex, Claude, and OpenClaw.

It returns a stable URL, serves latest-only `index.html`, keeps version history in a
delta-compressed Git bundle (`history.bundle`), defaults to private visibility, and
applies [Sarabun](https://fonts.google.com/specimen/Sarabun) as the default Thai font.

The repository contains no hosting credentials and does not grant access to the
maintainer's deployment. You need either an SFTP account with a web server serving its
upload directory ([docs/setup.md](docs/setup.md)) or an S3/R2 bucket behind a custom domain
([docs/plans/r2-provisioning-runbook.md](docs/plans/r2-provisioning-runbook.md)).

## The loop

Most publishers do the last two rows. This plugin covers every row, and each one is a
skill you can invoke on its own.

| Step | What happens | Who does it |
|---|---|---|
| **Write** | you draft one self-contained HTML or Markdown file | you, or an agent |
| **Tighten** | robotic translation clichés and passive bloat come out; tone is matched to the reader | `thai-prose-craft` |
| **Structure** | summary first, architecture next, deep detail last; alerts and comparison tables where they earn their place | `artifact-curator` |
| **Draw** | one diagram that survives a syntax check, or the smallest picture that makes the point | `visual-illustrator`, `show-me` |
| **Audit** | five dimensions — prose, diagram syntax, structure, links, secrets. A leaked key or a dead link halts the publish | `artifact-audit` |
| **Publish** | archived locally first, then uploaded, then byte-verified and probed for accidental exposure | `artifact_sftp_publish` |
| **Keep** | every version stays under `docs/artifacts/`, and stale slugs get found later | `artifact_sftp_list`, `artifact-groom` |

## What it does

- Publishes a single HTML file to a stable URL. HTML, JavaScript, and application assets stay
  inline; the publisher adds the official Sarabun Google Fonts stylesheet as the one default
  external runtime dependency.
- Keeps version history in a single delta-compressed Git bundle (`history.bundle` built with
  `git bundle create`, never zipping `.git`), uploaded to a non-web-served
  `_history/<namespace>/<visibility>/<slug>.bundle` path instead of duplicate timestamped HTML
  snapshots. Existing legacy `<slug>--<version>--<timestamp>.html` snapshots remain readable
  and listable.
- Keeps the stamped `index.html` and `history.bundle` in
  `docs/artifacts/<namespace>/<visibility>/<slug>/` before any upload, and removes both the
  served slug directory and remote `_history/<namespace>/<visibility>/<slug>.bundle` on
  unpublish (while retaining the local archive).
- Exposes publishing and local read-back to AI agents through a local stdio MCP server.
- Separates runtimes (`codex`, `openclaw`, `claude`), and `private` and `public`, in the URL path.
- Pins and verifies the SFTP host key.
- Supports SSH keys, 1Password SSH-key references, or password authentication through
  Paramiko.
- Blocks common secret patterns before upload and verifies public content by SHA-256.
- Keeps provisioning outside the AI-agent workflow; agents only inspect readiness through MCP.

## Skills

Ten skills ship with the plugin. Three move bytes; five shape the document; two guard it.

### Publishing

- `artifact-sftp` — Publish HTML artifacts through the local stdio MCP adapter.
- `artifact-sftp-read` — Resolve and read local artifact excerpts offline.
- `artifact-sftp-setup` — Inspect readiness and report the MCP configuration boundary.

### Document craft

- `thai-prose-craft` — Natural Thai prose editor. Strips robotic translation clichés and
  passive bloat, and aligns register with the intended reader.
- `artifact-curator` — Layout architect. Three-tier progressive disclosure, GitHub alert
  callouts, and comparison tables instead of unstructured lists.
- `visual-illustrator` — Syntax-safe Mermaid. Enforced label quoting, validated chart
  archetypes, and a consistent palette instead of default neon.
- `doc-synchronizer` — Code-to-docs parity auditor. Checks README, SKILL.md, manifests,
  links, anchors, and documented CLI flags against the actual codebase.
- `show-me` — Explain a topic visually with instant clarity;
  comprehension first, deeper detail on request. Produces an audited standalone HTML
  artifact published through `artifact_sftp` with an executive chat summary (or local-only
  via `--no-publish`, or inline in chat via `--inline`).

### Quality gate and lifecycle

- `artifact-audit` — The pre-publish gate. Scores five dimensions and returns PASS, WARN,
  or BLOCK; a BLOCK halts the publish and routes the document to the skill that can repair
  it. `artifact-sftp` and `artifact-groom` are required to run it first.
- `artifact-groom` — Audit and curate all project artifacts (Local-First), classifying
  fresh, stale, and orphaned slugs for safe update or unpublish.

## Agent Plugins compatibility

The portable package root is [plugin.json](plugin.json), which targets the Agent Plugins
1.0.0 schema. [mcp.json](mcp.json) is the portable MCP discovery entry; the immediate
`skills/` children are MCP-routing instructions for AI agents. The existing `.codex-plugin/`
and `.claude-plugin/` files are compatibility metadata for their current installers.

[.mcp.json](.mcp.json) is the Claude Code compatibility entry. That installer discovers a
plugin's MCP servers from a root `.mcp.json` or an `mcpServers` field in
`.claude-plugin/plugin.json`, and reads neither the portable `mcp.json` nor
`.codex-plugin/`. Without it the plugin installs and its skills load, but the host reports
`0 plugin MCP servers` and every `artifact_sftp_*` tool is missing.

It is **not** a copy of `mcp.json`, because Claude Code is not an Agent Plugins host and
supplies a different environment. Three differences are load-bearing:

| | `mcp.json` (Agent Plugins) | `.mcp.json` (Claude Code) |
|---|---|---|
| plugin root variable | `${PLUGIN_ROOT}` | `${CLAUDE_PLUGIN_ROOT}` — the only one this host expands |
| `command` | `./bin/...`, relative to `cwd` | absolute via `${CLAUDE_PLUGIN_ROOT}` |
| `PLUGIN_DATA` | supplied by the host | **not supplied** — must be set here |

`PLUGIN_DATA` is the sharpest one: [bin/artifact-sftp-mcp](bin/artifact-sftp-mcp) exits 78
immediately when it is unset, so the host registers the server, starts nothing, and exposes
no tools. It points outside the plugin directory so the `uv` environment survives plugin
updates. `PLUGIN_ROOT` is also exported for the launcher's own fallback chain.

When the server definition changes, update both files — they are deliberately not identical,
so a plain `diff` should show exactly the rows above and nothing else.

## Fresh-machine onboarding

The environment owner should follow [docs/setup.md](docs/setup.md) before handing this
plugin to an agent. It covers the host prerequisites, the owner-only configuration location,
the stdio launch contract, an MCP-only setup/connection smoke test, and the distinction between
an MCP startup failure and a remote SFTP failure. The checkout is not a credential store: do not put
the configuration, private keys, host-key material, passwords, or Cloudflare secrets in Git,
an MCP argument, an agent prompt, or a log.

The packaged runtime is verified for a Unix-like MCP child on macOS or Linux. Native Windows
processes are not supported; a Windows owner must use a host that launches the child inside WSL
or Git Bash with the same Unix-like `HOME` and required tools. See the setup checklist before
assuming a desktop plugin installation also provisions SFTP access.

Plugin discoverability is a host-registration concern, separate from configuration readiness.
The package includes a Claude Code compatibility [`.mcp.json`](.mcp.json) in addition to the
portable [mcp.json](mcp.json); the two have different host-variable contracts. The Claude entry
uses its official persistent `${CLAUDE_PLUGIN_DATA}` location for the locked runtime, so a plugin
update does not discard it. If the plugin looks installed but the host lists zero Artifact SFTP
tools, reload/approve the host registration first; `artifact_sftp_status` cannot run until the MCP server
is discoverable. A conformant Agent Plugins host supplies the portable `PLUGIN_ROOT` and
`PLUGIN_DATA` variables automatically; a host that omits either one has a plugin-launch problem,
not an SFTP credential problem.

For the current Claude Code CLI, the environment owner installs the marketplace with
`claude plugin marketplace add iicmaster/artifact-sftp`, then runs
`claude plugin install artifact-sftp@artifact-sftp`. Reload Claude Code and run `claude mcp list`
outside the plugin checkout; the expected plugin server state is `Connected`. The full
copy-paste flow and failure triage are in [docs/setup.md](docs/setup.md).

## MCP (local stdio)

`artifact-sftp-mcp` is a **local stdio** MCP server. It wraps the existing publisher,
local read resolver, and setup-status contract; it does not expose an HTTP endpoint or
reimplement SFTP. The server keeps stdout exclusively for MCP frames.

This package is **MCP-only for AI agents**. A compatible Agent Plugins host discovers the
plugin-relative launcher in [mcp.json](mcp.json), supplies `PLUGIN_ROOT` and a writable
persisted `PLUGIN_DATA` directory, and starts the server. Those two variables are part of the
portable host contract rather than values an installer needs to guess. The manifest starts
`./bin/artifact-sftp-mcp` with `${PLUGIN_ROOT}` as its working directory and passes
`ARTIFACT_SFTP_PLUGIN_ROOT=${PLUGIN_ROOT}`. `PLUGIN_DATA` is a host-owned runtime/cache
directory, separate from the SFTP configuration. The launcher uses the lockfile with `uv` and
does not store credentials in package metadata or MCP arguments.

The pre-provisioned SFTP configuration is read from the MCP process's home directory at
`$HOME/.config/artifact-sftp/config`, with the pinned host keys in the sibling
`known_hosts` file. The MCP host must launch the child with the same owner home directory that
contains those files; an isolated or different `HOME` will correctly appear unconfigured.

The environment owner must pre-provision a compatible `uv` executable on `PATH` (CI verifies
the packaged launcher with `uv 0.12.3`). If it is absent, the launcher fails closed with exit
78; an AI agent must report that boundary rather than installing a runtime or using a fallback.

Tool calls must pass an absolute `project_path`; this is the project where
`docs/artifacts/` will be kept. If the MCP server is not available or reports a configuration
boundary, the agent must stop rather than execute a bundled script, direct SFTP, or HTTP
fallback.

If a host reports that it cannot connect before any tools are listed, diagnose the launcher
environment (plugin root, writable plugin data, `uv`, and the host's MCP process scope) using
[docs/setup.md](docs/setup.md). If `artifact_sftp_status` is available but returns
`ready: false`, the MCP server is connected. Use `verify_connection: true` on a fresh machine:
it adds a bounded, no-write SFTP preflight using only the stored owner configuration. A result
with `local_ready: true` and a failed `remote_connection` points to the SFTP boundary rather
than MCP discovery or local configuration.

The MCP-only policy and internal direct-invocation guards prevent ordinary routing mistakes.
They are not a privilege boundary against a process that already has unrestricted shell and
filesystem access; enforce that stronger boundary in the AI host's tool or sandbox policy.

The agent tool surface is deliberately small (**breaking change in v1.1.0:** tool names changed from dotted `artifact_sftp.*` to underscore `artifact_sftp_*`; update any direct caller configurations accordingly):

- `artifact_sftp_status` checks readiness without writing configuration.
- `artifact_sftp_setup` reports the pre-provisioning boundary. It never exposes a terminal
  command or collects a password, Cloudflare token, or private key.
- `artifact_sftp_publish` accepts a regular project-local `.html`/`.htm` file. It is
  private by default and requires `confirm=true`; public publishing also requires
  `confirm_public=true`. It deliberately has no `--force` or `--allow-sensitive` escape
  hatch.
- `artifact_sftp_unpublish` removes a published HTML artifact and its remote
  `_history/<namespace>/<visibility>/<slug>.bundle` history bundle from the remote host by slug.
  Requires `confirm=true` (and `confirm_public=true` for public artifacts). Local archives
  under `docs/artifacts/` are strictly retained.
- `artifact_sftp_read` resolves a canonical URL, `read-back:` line, or local archive path
  and returns a bounded local excerpt. It never WebFetches a private viewer URL; returned
  HTML is marked untrusted and is not a rendering verdict.
- `artifact_sftp_list` lists local artifact archives and discovered workspace HTML drafts in a project
  (Local-First) for auditing and grooming.
- `artifact_sftp_migrate` compacts legacy `<slug>--<version>--<timestamp>.html` snapshot files into
  a SHA-256-verified `history.bundle` (and uploads `_history/<namespace>/<visibility>/<slug>.bundle`
  before removing duplicate legacy snapshots while keeping `index.html`). Supports `dry_run=true`,
  `include_remote=false` (local-only), requires `confirm=true`, and requires `confirm_public=true`
  when migrating public artifacts remotely.

### Remote, read-only (optional)

Claude in the cloud cannot start a local stdio server. An owner can run the separate
`artifact-sftp-remote` entry point behind Cloudflare Access and add it as a custom connector.
It lists and reads current artifacts in R2 and can do nothing else. See
[docs/remote-mcp.md](docs/remote-mcp.md).

## Agent workflow

Call `artifact_sftp_status` with `verify_connection: true` before a first real publish.
A ready result has `agent_action: "continue"`; a not-ready result has `agent_action: "stop"`.
`local_ready: false` means the owner-side configuration/dependency boundary needs repair;
`local_ready: true` plus a failed remote preflight means the SFTP boundary needs repair. When
ready, call
`artifact_sftp_publish` only after the required confirmation. The default is private; public
visibility needs a separate confirmation. The MCP server refuses to publish unless it first
writes the stamped bytes to `docs/artifacts/<namespace>/<visibility>/<slug>/` (legacy tool names
remain valid namespaces).

When setup is not ready, call `artifact_sftp_setup` only to receive its structured boundary,
then stop. Do not ask an agent to inspect or paste the config, run a bundled setup script,
install a dependency, or try direct SFTP/HTTP. The environment owner repairs the boundary and
the agent re-runs `artifact_sftp_status` through MCP.

The local layout mirrors the artifact identity:

```text
docs/artifacts/codex/private/my-report/index.html
docs/artifacts/codex/private/my-report/history.bundle
```

Remotely, only `index.html` is placed under `<namespace>/<visibility>/<slug>/`. Version
history is synced to the non-web-served `_history/<namespace>/<visibility>/<slug>.bundle`
object/file using conditional ETag writes (`If-None-Match: *` / `If-Match`) on S3/R2 and
atomic temp-file rename on SFTP. Block `/_history/*` on any public custom domain (for example
via a Cloudflare WAF rule or web-server deny rule) as defense in depth.

Legacy archives containing `<slug>--<version>--<timestamp>.html` snapshots remain readable
via `artifact_sftp_read` and continue to appear in `artifact_sftp_list`.

`dry_run: true` reports the destination or unpublish target without modifying files. The current
agent MCP policy does not expose force, sensitive-content override, or direct remote list operations.

Every published page is stamped with a creation-time footer and gets a UTF-8 declaration
plus `<html lang="...">` when the source HTML lacks them, so non-ASCII text renders
correctly. It also receives the official Sarabun Google Fonts stylesheet with `font-display=swap`
and a Thai-safe fallback stack; this is the only default external runtime request. Optional config
keys `DEFAULT_LANG` (default `th`) and `DEFAULT_TIMEZONE` (default `Asia/Bangkok`) control the
page language and the footer time.

## Reading artifacts back

A private artifact's URL is a *viewer* link, not a fetchable resource: the Cloudflare
Zero Trust gate blocks even the publishing account from reading it over HTTP.
Use `artifact_sftp_read` whenever an agent is asked to open, inspect, verify, or summarize an
artifact URL. It resolves the local archive before reading it, so an agent that just published
the file must not stop at an HTTP access error. Read an artifact from the local archive instead:

```text
docs/artifacts/<namespace>/<visibility>/<slug>/index.html
docs/artifacts/<namespace>/<visibility>/<slug>/history.bundle
```

Legacy `<slug>--<version>--<timestamp>.html` snapshots also remain readable when present.

The URL path encodes the archive path: `https://.../<namespace>/<visibility>/<slug>/` maps to
`docs/artifacts/<namespace>/<visibility>/<slug>/` (legacy tool names such as `codex`, `openclaw`,
and `claude` remain valid namespaces). Pass the URL or exact `read-back:` value to the
MCP tool. Never WebFetch the artifact URL or use direct/manual SFTP as a read fallback
(the `artifact_sftp_read` MCP tool handles authenticated Tier 2 remote SFTP/S3 fallback internally).

## Security model

- Treat publishing as data exfiltration: inspect every artifact before upload.
- Treat `docs/artifacts/` as a local custody copy, not as release or public-delivery proof.
- Never put credentials, tokens, private keys, customer data, or unapproved
  file contents in an artifact.
- Never disable strict host-key checking to work around a mismatch.
- The local config is rejected if it is a symlink, not a regular file, or
  readable by other users.
- HTML executes on the artifact origin. Use a dedicated static-only origin
  with no application cookies or sessions.
- The agent-facing MCP surface has no sensitive-content override.

For vulnerability reports, follow [SECURITY.md](SECURITY.md).

## Maintainer development

Owner-side SFTP → Cloudflare R2 migration (never invoked by AI agents; compacts legacy snapshots
into SHA-256-verified `_history/<dst>/<vis>/<slug>.bundle` and verifies R2 read-back before any
optional `--delete-source`):

```bash
uv run python tools/migrate_sftp_to_r2.py \
  --source-config ~/.config/artifact-sftp/config.bak-<stamp> \
  --target-config ~/.config/artifact-sftp/config \
  --target-project <project-id> \
  --dry-run
```

The following are maintainer-only implementation regressions, not AI-agent operational
fallbacks. The test suites are offline: they replace SFTP and HTTP clients with throwaway mocks
and never read the real local configuration.

```bash
python3 tests/test_agent_plugins.py
uv run python -m unittest discover -s tests -p 'test_mcp*.py'
bash skills/artifact-sftp/scripts/test_publish.sh
bash skills/artifact-sftp/scripts/test_setup.sh
bash skills/artifact-sftp-read/scripts/test_read_artifact.sh

for script in skills/artifact-sftp/scripts/*.sh \
  skills/artifact-sftp-setup/scripts/*.sh \
  skills/artifact-sftp-read/scripts/*.sh; do
  bash -n "$script"
done
python3 -m py_compile skills/artifact-sftp/scripts/history_bundle.py \
  skills/artifact-sftp/scripts/s3_helper.py \
  skills/artifact-sftp/scripts/sftp_helper.py \
  src/artifact_sftp_mcp/*.py
```

## License

[MIT](LICENSE)
