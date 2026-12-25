# Changelog
 
## [Unreleased]

- **Added — per-project configuration profiles:** an owner can bind a project directory to its own config, `published.list`, and read cache through `~/.config/artifact-sftp/projects`; unbound projects behave exactly as before, and a broken binding is an error rather than a fallback (`docs/setup.md` §2.2).

## [1.1.0] - 2026-12-23

- **BREAKING CHANGE — MCP tool rename (`c3ec076`):** Renamed tools from dotted `artifact_sftp.*` to underscore `artifact_sftp_*` across the MCP server, skills, references, docs, and tests. Update any direct caller referencing old dotted names; `tests/test_agent_plugins.py` now guards against retired dotted tool names across `skills/*/references/*.md`.
- **Added — Git bundle history (`f2822d2`):** Replaced duplicate remote `--<v>--<ts>.html` snapshots with latest-only `index.html` plus delta-compressed Git `history.bundle` stored at non-web-served `_history/<ns>/<vis>/<slug>.bundle`. Includes conditional ETag 2-object CAS (`publish_bundle_and_index` / `publish_pair` with `HEAD` exempt from the 5 MiB HTML limit), cross-machine Tier 2 sync on read, retained local history preservation on republish after `unpublish`, dual removal on `unpublish`, and streaming temp-file extraction in `history_bundle.py` (with `cmp -s` fast-path in `publish.sh`) to bound RAM usage.
- **Added — legacy snapshot compaction (`artifact_sftp_migrate`, `d554a81`):** New MCP tool (`skills/artifact-sftp/scripts/migrate_history.py`) supporting `dry_run` preview, multi-seed merging, strict SHA-256 `version_conflict` checks, remote discovery after `--local-only` compaction, and `nothing_to_migrate` aggregate status when zero items migrate and zero fail.
- **Added — owner-side SFTP → Cloudflare R2 migration CLI (`tools/migrate_sftp_to_r2.py`, `7fc00fc`):** Config-validated, dry-run/verified migration CLI (`PROFILE_VERSION=2` aware) with strict private-target + `/_history/*` preflight before uploads, `--overwrite` target-bundle merging, SHA-256 read-back verification before optional `--delete-source`, and symlink/containment validation on local mirrors.
- **Security & concurrency hardening:**
  - Unified race-free per-slug SFTP locking (`owner.<token>` + atomic stage-`rename`, no `.reclaim` directory, `renew_lock` lease heartbeat with `LOCK_STALE_SECS=300` / `LOCK_RENEW_MARGIN_SECS=30` / 270s fence, POSIX empty-only `rmdir` release) across Paramiko and OpenSSH in `sftp_helper.py`, `publish.sh` (publish and `--delete`), `migrate_history.py`, and `tools/migrate_sftp_to_r2.py` (authoritative `list_slug_files` under lock and in-loop renewal during `--delete-source`).
  - Strict `urllib.parse.urlsplit` Cloudflare Access `Location:` redirect validator (with port parsing inside `try:`) across all 5 probe sites in `publish.sh`, `migrate_history.py`, and `tools/migrate_sftp_to_r2.py`.
  - Safe SFTP backup-and-swap bundle replacement and fail-closed OpenSSH `get_file` error when parent history dir listing fails.
- **Added — agent discoverability (`9a85f20`):** Bilingual `SKILL.md` triggers, `MCPServer.instructions`, and runtime `capabilities` / `legacy_migration_candidates_count` / `next_action_hint` signals. Aligned `skills/artifact-sftp-setup/SKILL.md` frontmatter and body strictly with owner-only provisioning / MCP-only policy.
- **Review & verification record:** Reviewed across six adversarial read-only `codex-advisor[luna]` (`gpt-6-luna[max]`) rounds on PR #46 (Round-6 closure receipts `01a29eef-11d0-7a22-a867-71f6d43be6ee` and `01a29eef-1815-72f0-aede-57b422843753`, both `READY WITH CONDITIONS`, 0 must-fixes). Full suite: 219 passed, plus `test_publish.sh`, `test_setup.sh`, `test_read_artifact.sh`, `test_agent_plugins.py`, and `detect-secrets==1.5.0` CLEAN.
  - **Verification boundary:** Live MCP stdio E2E ran against real SFTP (`artifacts.ngs.bz`, isolated temp `PLUGIN_DATA`, cleaned via `artifact_sftp_unpublish`). Cloudflare R2/S3 conditional-write CAS interleavings and SFTP → R2 migration remain **offline-mock verified only** (live R2 runtime qualification pending).
  - **CI note:** On PR #46 head `29a40e9`, `ubuntu-latest` Python 3.11 & 3.14 passed (~1m40s) and local macOS Python 3.14 passed all 219 tests + 3 shell suites; GitHub `macos-latest` jobs hit a 15m runner queue timeout (initial run + 1 rerun), while earlier commits on the same PR passed `macos-latest` Python 3.14 (`b87f660`) and `macos-latest` Python 3.11 (`b51acf5`).

## [1.0.5] - 2026-11-10

- **Added: negative regressions for the v1 identity guard** (from the three-lane audit of the R2 onboarding). `publish` and `delete` on a v1 profile must fail with `project is required` **before any upload or deletion**, a malformed project name and a path-traversal project are rejected in those modes, while `--ping`/`--list` keep working without a project. This closes the audit's "the guard was narrowed but only positive cases were tested" gap.

## [1.0.4] - 2026-11-10

- **Fixed: a v1 profile could not be reported or probed at all — two defects found while bringing this machine onto R2.**
  - `PROFILE_V1_RE` had no capture group while `_first_match()` reads `group(1)`, so **every** `artifact_sftp.setup`/`status` call on a `PROFILE_VERSION=2` profile raised `IndexError`; the MCP surface then reported the config as invalid/missing. The regex now captures the line it matches.
  - The publisher's v1 project guard ran for **every** mode, so `publish.sh --ping` and `--list` demanded `--project` even though they resolve no artifact identity — which is exactly what `setup_status(verify_connection=true)` calls right after a profile is written. The guard now applies only to `publish`/`delete`.
  - Regressions: `ProfileStatusRegressionTests` (v1 status lines parse; legacy status does not match) and two shell cases proving a v1 profile runs `--ping` and `--list` without a project.
- **Verified end to end on Cloudflare R2:** this machine now runs a v1 profile (`STORAGE_DRIVER=s3`, `PROFILE_VERSION=2`, `PUBLIC_BASE_URL=https://r2-artifacts.ngs.bz`). A canary published to `artifact-sftp/private/r2-canary` — pre-flight saw `302` from the Access gate before upload, the object landed in bucket `pundai`, and an anonymous GET is still gated (`302`). Access app `Artifacts R2 private (v1)` (`r2-artifacts.ngs.bz/*/private/*`, mirrored policy) and the R2 custom domain were provisioned for it; the legacy `artifacts.ngs.bz` SFTP origin was left untouched.

Full suite: 167 passed.

## [1.0.3] - 2026-10-31

- **Corrected + hardened (from the `gpt-6-luna[max]` review of v1.0.2, receipt `cce22a9e`): the artifact-audit third-party rule now matches its own implementation and drops the unsafe origin exception.**
  - **No automatic first-party/`PUBLIC_BASE_URL` exemption.** The v1.0.2 prose allowed same-origin absolute URLs, but on a shared origin another project's path is still same-origin and can execute with the embedding document's privileges — origin is not publisher identity. The rule now blocks absolute/protocol-relative sources **including this deployment's own origin**; the artifact must rewrite them to inline or relative sources. The published regex never implemented the old exception, so rule text and detector now agree by being maximally conservative.
  - **Entity-encoding bypass closed:** a second pattern flags HTML-entity-encoded colon/slash (`&#x3a;`/`&#58;`, `&#x2f;`/`&#47;`) inside an active element's `src`/`data` — browsers decode them into an external scheme the raw `https://` regex never sees.
  - **`srcdoc` reclassified, then token-checked:** an `<iframe srcdoc>` is blocked unless its sandbox genuinely isolates it — no `sandbox` attribute, or a sandbox granting BOTH `allow-scripts` and `allow-same-origin` (which can run same-origin script against the embedding document) are blocked; `sandbox=""`, boolean `sandbox`, scripts-only, and same-origin-only all pass. The gate evaluates tokens, not attribute presence.
  - **Attribute-boundary false positive fixed:** patterns now guard `src`/`data` with `(?<![-\w])…(?![-\w])`, so hyphenated attributes like `data-src` no longer match; the optional-quote form still catches unquoted `src=https://…`.
  - **Enforced, not just instructed: `publish.sh` now runs the rule as an executable gate** (`skills/artifact-sftp/scripts/external_content_gate.py`) before any upload — exit 4, no `--allow-sensitive` bypass. The gate parses the artifact with `html.parser` (real element/attribute structure, entity-decoded values, comments ignored), so attribute-value text like `title="prefix sandbox "` can neither bypass nor false-flag it, comment examples stay publishable, and only genuine active elements trip it. `service.py` splits exit 4 into `external_content_blocked` vs `secret_scan_blocked` for MCP callers.
  - The regex patterns remain the auditor's manual guidance for serialized HTML (where a match is a candidate pending element-context confirmation); the audit-gate semantics are unit-tested directly against the parser (26+ new cases), including every adversarial spelling from the review rounds. MCP exit-code mapping and the publisher contract line (`4 secret/external-content scan blocked`) updated.
- **Reviewed to release by `gpt-6-luna[max]` across five adversarial readiness rounds** (receipts verified, read-only): rounds 1–4 held the line with concrete bypasses (origin exemption, entity encoding, `data-src` boundary, `title="prefix sandbox "`, permissive sandbox tokens); round 5 returned READY with no findings. One standing condition honored here: the release states plainly that the Cloudflare Access probe evidence covers exactly the three observed GETs (not universal coverage), and that the wider audit dimensions (Thai prose, diagrams, tables) remain human-reviewed instruction-skill work — the executable gate enforces only the external-content rule.
Full suite: 165 passed.
- **Corrected: v1.0.2's "Access wildcard proven" claim is scoped down to its evidence.** Three anonymous GETs (existing private artifact, invented-prefix private canary, invented-prefix public control) proved the edge challenge for exactly those requests — including with the object absent — not universal coverage across every first segment, method, slash/query variant, snapshot route, host alias, or future policy revision. The spec record and this entry state the proven/not-proven boundary; the per-publish pre-flight/post-publish gates remain the real enforcement, and repeat re-verification is a checklist (status/headers only, never a private body).

All notable changes to this project are documented here.
 
## [Unreleased]

- **Added: a remote, read-only MCP server (`artifact-sftp-remote`, ADR 0003).** Claude in the cloud can list and read current artifacts in R2 through a custom connector. It exposes only `artifact_remote_list` and `artifact_remote_read`, issues only S3 `GET`, and refuses every request without a Cloudflare Access assertion it can verify. Setup is in `docs/remote-mcp.md`. The local stdio server is unchanged. The sign-in on a live Cloudflare tenant is not yet verified.
- **Fixed: S3 reads no longer accept a body cut short by the connection.** `s3_helper.py` compared nothing after a sized read, so an early close passed a truncated object as complete. It now fails when the body is shorter than `Content-Length`.

## [Unreleased]

- **Provisioned (owner-side): the trailing-slash Transform Rule for `r2-artifacts.ngs.bz` is live.** Request path `/{project}/{visibility}/{slug}/` is rewritten to append `index.html`, so artifact URLs render on the R2 custom domain. Anonymous requests are still challenged by Cloudflare Access (`302` to the Access login) — the rule runs only for authenticated viewers. This was the final item flagged by the three-vendor audit of the v1 onboarding.
## [1.0.2] - 2026-10-30

- **Added: the artifact-audit "Third-Party Active Content on a Shared Origin" blocker (v1.0 spec §6, same-origin trust ruling).** All artifacts on one custom domain share a single browser trust domain, so external `<script>/<iframe>/<object>/<embed>` sources (absolute `http(s)://` or protocol-relative `//host` URLs that are not the deployment's own `PUBLIC_BASE_URL`) are untrusted third-party HTML and now **HALT PUBLISH** under Dimension 5. Inline scripts and same-document relative URLs remain allowed. The exact detection pattern is pinned by a new regression suite (`tests/test_audit_third_party_html.py`: 14 cases — positives for every external form including protocol-relative/uppercase/multiline, negatives for inline scripts, relative paths, plain links/images, plus a drift lock asserting SKILL.md publishes this exact pattern).
- **Verified: the Cloudflare Access wildcard `/*/private/*` covers arbitrary project namespaces on the live tenant** (v1.0 spec Phase C, the last spec precondition). Anonymous probes against the production domain answered `302 → cloudflareaccess.com/cdn-cgi/access/login/…` identically for an existing private artifact (`/openclaw/private/diagram-demo/`) and an arbitrary never-published first segment (`/zz-wildcard-probe-x7/private/canary/`), while the control path `/zz-wildcard-probe-x7/public/canary/` answered `404` (public namespace ungated by design; no content served during probing). The shipped per-publish pre-flight/post-publish gates remain as the standing guard against policy drift. Spec Phase C record updated.

Full suite: 123 passed.

## [1.0.1] - 2026-10-30

- **Changed: the setup wizard now preselects Cloudflare R2 for a new profile** — pressing Return at the Storage Driver prompt chooses `s3` (the R2 recipe per the v1.0 spec/ADR 0002); SFTP remains one keystroke away, and the R2 branch states the provisioning checklist (private bucket with `r2.dev` off, bucket-scoped token, Access before binding the domain). Regression-tested offline: a fully scripted pty session (mini-expect over python `pty`, CI-safe, EIO-as-EOF for Linux masters) asserts the preselect lands `STORAGE_DRIVER=s3` with the secret never echoed, and a fresh unprovisioned machine stays fail-closed — `publish` refuses with `config not found` and `--status` reports `NOT READY`/`config: missing` rather than silently behaving as any working backend.

Full suite: 109 passed.

## [1.0.0] - 2026-10-30

## [1.0.0] - 2026-10-30

- **Added: v1 project profiles — the canonical artifact identity becomes `/{project}/{visibility}/{slug}/` with Cloudflare R2 as the preselected new-profile recipe (ADR 0002, the v1.0 spec).**
  - A config marker `PROFILE_VERSION=2` (owner-set via `setup.sh --profile-version 2` or the wizard's v1 question) selects the project namespace: URL and object keys `{project}/{visibility}/{slug}/…`, local archive `docs/artifacts/{project}/{visibility}/{slug}/…`. Profiles without the marker keep the legacy `/{tool}/{visibility}/{slug}/` layout and their entire contract — upgrades never migrate a profile implicitly.
  - The MCP `publish`/`unpublish` tools accept an optional `project`; it resolves against a `.artifact-sftp.json` workspace binding (`{"project": "<id>"}`) at the project root, and any mismatch is a hard `project_conflict`. Grammar follows the slug rule; missing in a v1 profile is `project_required`; `codex`, `openclaw`, and `claude` are `reserved_project_id` while legacy artifacts coexist (they would make `/codex/private/…` ambiguous between layouts). `list` and `read` accept both layouts unambiguously and report the namespace as `project` (with `tool` kept for genuine legacy roots).
  - `tool` remains an accepted argument as provenance metadata only — it never grants custody, and identity in a v1 profile is `(profile, project, visibility, slug)`.
  - **Private pre-flight gate:** in a v1 profile, the first anonymous probe of `/{project}/private/…` must answer with an Access-style response (301/302/307/308/401/403) before anything is uploaded; HTTP 200 aborts as `CRITICAL_SECURITY_FAILURE` (exit 7, nothing uploaded), and anything inconclusive (a bare 404 from an unprotected origin, DNS failure) refuses the publish (exit 8). The post-publish probes remain.
  - **Cloudflare R2 is the preselected recipe for new v1 profiles** (recommended driver in the wizard, R2 provisioning checklist surfaced, public base URL now required with **no default** — the wizard no longer offers any third-party default domain, for SFTP hosts either). Readiness stays honest: `status` reports `profile version: v1 project namespace` (or `legacy`), and nothing claims Cloudflare readiness before the owner provisions bucket, scoped token, custom domain, and Access.

Full suite: 109 passed.

## [0.22.5] - 2026-10-30

- **Fixed: the SFTP overwrite guard could fail open — the same hole v0.22.2 closed for S3 (gap G17).** On the password path, `sftp_helper.py exists` exited 1 for *every* failure — a missing local config, a missing pinned known_hosts, DNS, connection, auth, a host-key mismatch, a server refusal, even an uncaught exception — and exit 1 is what `publish.sh` reads as *"the slug is genuinely absent, safe to create"*. Any transport error could therefore let a publish overwrite a remote slug with no custody check at all. The helper now carries the same contract as `s3_helper.py`: exit 1 means a confirmed remote ENOENT only; every other failure exits 4, usage exits 2, and the `__main__` guard maps anything unexpected to 4 so an interpreter status 1 can no longer appear by accident. `get` keeps its tri-state for the read path (confirmed absence still reports not-found; transport and credential failures report a failed read), and `list` no longer reports a host that died mid-listing as an empty success, which the `--ping` preflight depends on.
  - The OpenSSH (key-auth) path failed open in more places, all fixed: the existence check treated every non-zero exit as "absent"; version discovery swallowed failures with `|| true` behind a hyphen-prefixed `-ls` (which tolerates command failure by design); and the delete pre-check used an `ls -d` flag that sftp(1) does not have, so a delete on a dead connection skipped removal yet still printed `deleted:` as success. Classification never branches on undocumented abort codes and never parses server stderr: 255 (the connection-level failure) is a hard refusal, and a path-level failure is only accepted as "absent" when **creating the directory succeeds** — `mkdir` completing is positive proof the slug directory did not exist (and is what a first publish needs anyway), while mkdir failing on a live transport means the directory exists or was refused, which dies with exit 5. `deleted:` is now printed only when the removal batch itself ran to completion; an unconfirmable deletion refuses instead.
  - A failed version listing no longer falls back to version 1 — which silently overwrote the existing immutable snapshot in place — and an adversarial listing cannot wrap the version arithmetic into a negative number. A slug directory that exists but cannot be listed (denied, or a first-command timeout) is refused rather than read as "no versions". The absence probe creates missing ancestor directories tolerantly (a cold tree — a brand-new tool/visibility — publishes the same as before) and is strict only on the final level, which is the proof itself.
  - Residuals, documented in the gap report: the TOCTOU window between the existence check and the upload (unchanged, both drivers), two concurrent publishes in the same second racing the version stamp, the SFTP upload order still writing the live index before the versioned snapshot (unlike the S3 line; deferred), a failed stderr redirection surfacing as shell status 1 (same boundary the S3 branch documents at its exists probe), and delete of an absent slug on the OpenSSH path now refusing with exit 5 instead of reporting idempotent success (the paramiko path stays idempotent — an honest-refusal asymmetry, recorded deliberately).
- **Fixed (root cause): password-auth publishing no longer depends on whichever `python3` the host puts first on PATH.** The bundled scripts ran their Python helpers with bare `python3`, so paramiko had to be installed into the system interpreter by hand — and on a Homebrew host every minor upgrade (e.g. 3.14 to 3.15) starts with empty user site-packages, so `setup_status` reported `python3-paramiko missing` and publish refused again, each time "fixed" by reinstalling paramiko.
  - `paramiko==5.0.0` is now a declared dependency (same pin CI verifies), so the adapter's own `uv` runtime carries it by construction; `uv.lock` is refreshed.
  - The adapter exports that runtime to every script as `ARTIFACT_SFTP_PYTHON` (`sys.executable`), and `setup.sh`, `publish.sh`, `read-artifact.sh`, and `setup-wizard.sh` invoke `"${ARTIFACT_SFTP_PYTHON:-python3}"`. Status and publish read the same variable, so status always reports on the interpreter publish will use. A manual shell run keeps the bare `python3` fallback; on Git Bash the Windows drive path is converted with `cygpath -u` before use.
  - The variable is only exported when the runtime can actually import paramiko. The existing PATH stripping of the adapter's own venv is kept for that fallback, so a script is still never handed the adapter's interpreter when it lacks paramiko.
  - Regressions: status is READY when `python3` on PATH lacks paramiko but `ARTIFACT_SFTP_PYTHON` has it (and NOT READY without the variable); the adapter's child environment carries an interpreter that imports paramiko; a paramiko-less runtime is never pinned.
- **Documentation correction for v0.22.0 [Errata, corrected in this release]:** the v0.22.0 entry below claimed `artifact_sftp.setup` "writes and validates S3 profiles". It does not — the MCP tool is read-only and reports the pre-provisioning boundary. Profiles are provisioned by the environment owner out of band (the bundled setup skill may scaffold a placeholder template whose values the owner completes); agent operations remain MCP-only. The incorrect sentence in the v0.22.0 entry has also been corrected in place, marked with this errata.

Full suite: 103 passed.

## [0.22.4] - 2026-10-21

- **Added: the Ondine AOT Mermaid-to-SVG compiler path** (ADR-level addition to `visual-illustrator` and `show-me`). Declarative Mermaid compiles to small inline SVG through the Ondine stdio pipe, with the invariants the delivery path needs stated where they apply:
  - **Source goes through a file, never through the shell.** The documented command writes the Mermaid to a `.mmd` file and pipes it to the compiler. There is deliberately no inline-heredoc form: a quoted heredoc stops expansion inside its body but still ends at a line equal to its own delimiter, and everything after that line would be executed as shell — a warning does not make that command safe, so it is not offered. The recipe also branches on the same test the readiness check uses, so a host with a global `ondine` never reaches for a registry it cannot reach.
  - **The compiler's output is normalized before embedding.** The raw output does not satisfy this repo's semantic-SVG contract, so a required pre-embedding step covers the root attributes (`width="100%"`, `height="auto"`, `preserveAspectRatio="xMidYMid meet"`, `max-height: 480px`), the accessibility metadata the renderer only emits when the source carries `accTitle`/`accDescr`, and the external links and images the compiler's URL options allow by default.
  - **ID namespacing is mandatory on every render**, including the stdin CLI path, which — unlike the Vite plugin — attaches no per-file prefix.
  - **Thai typography is explicit:** the monospace stack matches the compiler's 0.6em metrics, but a monospace stack carries no Thai glyph, so Thai labels fall back to a proportional face and must be split and their rendered node verified or padded; the compiler's 1.5em tspan spacing is below this repo's 1.6em house value and must be raised before delivery.
  - **The air-gapped path is real:** the vendored Archify engine covers its typed archetypes, and everything else falls back to handcrafted inline SVG with a starter skeleton that already satisfies the container, ID, and geometry rules.
  - The line-break syntax is scoped per renderer — `\n` for the browser path, `<br/>` for the Ondine path — so the two cannot be mixed in one source.

Full suite: 69 passed.

## [0.22.3] - 2026-10-21

- **Fixed: a response body that dies mid-read is caught where it happens.** v0.22.2 already routed that failure to exit 4 through the request wrapper, so the overwrite guard could not be fooled by it. The guard now sits inside the body reader as well, so the invariant holds for any caller that reads a response outside that wrapper, and the test exercises the reader directly — it fails when the guard is removed.

Full suite: 69 passed.

## [0.22.2] - 2026-10-21

- **Fixed: the S3 overwrite guard could fail open.** A transport-level failure in the S3 transport (DNS failure, refused connection, TLS handshake error, socket timeout) exited with status 1 — the same code the helper used for a genuine HTTP 404. `publish.sh` reads exit 1 as *"the slug is genuinely absent, safe to create"*, so a network error let a publish **overwrite a remote slug with no custody check at all**. Exit 1 now means only "the object is really not there"; every other failure exits 4. The fix covers HTTP refusals, transport errors, and unexpected exceptions alike — a malformed endpoint that makes `urlparse` raise, an error body that dies mid-read, and a stderr write that fails all reach exit 4 instead of an uncaught exception's status 1.
- **Fixed: a failed S3 version listing no longer looks like "no versions".** The listing was swallowed with `|| true`, so the version number fell back to 1 and the new publish overwrote the existing immutable snapshot in place. It now fails closed.
- **Fixed: the remote read no longer reports every failure as "not found".** A timeout or a transport, credential, or config failure is now reported as a failed read with the helper's reason, instead of being indistinguishable from a missing artifact.
- **Added: the S3/R2 plan and its gap report are tracked.** `docs/plans/s3-cloudflare-r2-plan.md` moves the plan out of the gitignored `_bmad-output/` — where it was lost on every fresh clone — and records its implementation outcome. `docs/plans/s3-cloudflare-r2-gap-report.md` is the plan-vs-code audit: 1 P1 (the fail-open above), 6 P2, and 9 P3 findings, each with file:line evidence and the proposed fix.

Full suite: 68 passed.

## [0.22.1] - 2026-10-04

- **Windows: remote (Tier 2) read results now emit Windows drive paths.** The read resolver's remote-fetch branch wraps its cached-file path in the same `wpath()` (`cygpath -w`) wrapper the local-archive branch already used, so the MCP host receives an absolute drive path instead of a Git Bash `/e/...` path that Windows pathlib treats as relative. A new offline regression pins the converted output (stub `sftp` serving a fixture, stub `cygpath` turning `-w` into a deterministic drive path) and pins `--cat` to stream raw bytes without the wrapper.
- **artifact-audit: Reader-First Table Rules in Dimension 3.** 🔴 BLOCK: raw payloads (`<details>`, `<summary>`, `<pre>`, serialized fences) inside table cells, with a cell-scoped detection pattern — run case-insensitively against the serialized HTML the artifact serves — whose inner closing-tag guard avoids the shorter pattern's cross-cell false positives. 🟡 WARN: endpoint identifiers must not wrap, multi-table pages need a leading summary table, blocking findings must surface in a callout under the document's top-level heading (HTML `<h1>`, Markdown level-1 heading), and protocol vocabulary stays in English so find-in-page works across the codebase.

## [0.22.0] - 2026-09-28

- **S3-compatible storage driver: Cloudflare R2, AWS S3, and MinIO (ADR 0001, Option 1).**
  Publishing no longer requires an SSH server. `STORAGE_DRIVER=s3` profiles carry
  `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, and `PUBLIC_BASE_URL`;
  the transport is a pure-stdlib AWS SigV4 client (`skills/artifact-sftp/scripts/s3_helper.py`,
  `urllib.request`/`hmac`/`hashlib`/`xml.etree` — no boto3). Private artifacts ship with
  `Cache-Control: private, no-cache` and are expected to sit behind Cloudflare Access; public
  artifacts ship `public, max-age=300`. The ADR records the full Cloudflare recipe, including the
  trailing-slash index-rewrite Transform Rule.
  - `artifact_sftp.setup` reports the pre-provisioning boundary for S3 (profiles are provisioned by the environment owner out of band; the bundled setup skill may scaffold a placeholder template the owner completes) [Errata corrected in v0.22.5 — this line originally, wrongly, claimed the tool writes and validates profiles]; `artifact_sftp.status` reports
    `storage driver: s3` and `auth: s3-api-token`, and readiness no longer requires `known_hosts`
    for S3. Endpoints the request builder cannot preserve (no authority, or a path prefix) are
    rejected at setup time.
  - Custody and safety semantics carry over from SFTP: the overwrite guard demands the manifest or
    a byte-identical local copy (project archive or either read cache) even on S3, HEAD failures
    exit with a distinct code 4 so a refused probe is never mistaken for a missing slug, the
    immutable snapshot uploads before the live index, and every response body is read through a
    5 MiB bounded reader. `setup_status(verify_connection=True)` probes S3 with a single
    `max-keys=1` request (`publish.sh --ping`) instead of a full inventory walk.
  - Reads fall back to the S3 public base URL, and S3 downloads cache under
    `.cache/artifact-sftp/remote-s3/` so the service reports `source: remote_s3` instead of
    mislabeling provenance.
  - Offline tests include the official AWS SigV4 get-vanilla and IAM vectors; the new tests are
    plain `unittest`, so the CI matrix needs no extra dependency.
- **Windows drive and UNC paths work end to end.** Child scripts emit `cygpath -w` paths; the
  marker contract accepts `E:\...` and `\\server\share\...`, the POSIX `/e/...` normalization is
  gated to Windows hosts so genuine POSIX paths pass through untouched, and the read resolver
  accepts drive/UNC references as absolute. Covered by unit tests and an offline shell regression.
- **Docs: Claude Code on Windows.** `docs/setup.md` explains why the plugin's MCP server does not
  start under the WSL `bash.exe` that comes first on the Windows `PATH`, with a verified
  user-scope `claude mcp add-json` workaround that runs the launcher through Git Bash. The
  `.mcp.json` launch contract is unchanged.

## [0.21.3] - 2026-09-21

- **Report the packaged version on the wire.** `build_server()` carried a hand-maintained copy of the version string, which 0.21.2 shipped still reading `0.21.1`. It now reads `importlib.metadata.version("artifact-sftp-mcp")`, so `pyproject.toml` is the only place a release bump has to land.
- Added `ReportedVersionTests`, which fails when the installed distribution and `pyproject.toml` disagree.

## [0.21.2] - 2026-09-21

- **Breaking: `artifact_sftp.setup_status` is renamed to `artifact_sftp.status`.** Claude Code exposes plugin tools as `mcp__plugin_artifact-sftp_artifact-sftp__<tool>`, so the old name became 67 characters. OpenAI-style model APIs reject tool names over 64 (`name must be at most 64 characters, got 67`), which made every request of a gateway-routed session fail with HTTP 400. No alias is kept, since an alias would re-register the long name.
  - Migration: agents, skills, and permission rules that reference `setup_status` (for example `mcp__plugin_artifact-sftp_artifact-sftp__artifact_sftp_setup_status`) must use `status` (`mcp__plugin_artifact-sftp_artifact-sftp__artifact_sftp_status`). The response payload is unchanged, including `"operation": "setup_status"`.
- Added a regression test that fails when any registered tool, in Claude Code's exposed form, is longer than 64 characters.
- **Overwrite guard accepts cross-machine custody verified against live bytes.** Publishing to an
  existing remote slug no longer requires this machine's manifest entry when this project's
  `docs/artifacts` copy or the read-back cache written by `artifact_sftp.read` is byte-identical to
  the live `index.html` (one download at publish time). This lets an artifact be updated after moving
  to another machine without `--force`. An empty, forged, or stale copy never matches, so neither
  unrelated slugs nor newer remote versions are overwritten. A failed download of the live index is
  reported separately from a mismatch. The MCP recovery hint for exit 5 now says to read the artifact
  first.

- **MCP stdio connectivity fix — hosts that probe `server/discover` can connect again:**
  - `main()` now drives `serve_loop` (handshake era only) instead of `MCPServer.run(transport="stdio")`, which drives `serve_dual_era_loop`.
  - The dual-era loop lets the client's opening frame lock the connection's protocol era permanently: a `server/discover` carrying the 2026-07-28 `_meta` envelope opens a modern connection, after which any `initialize` is refused with `UNSUPPORTED_PROTOCOL_VERSION` (-32022) by design. Hosts that probe discover and then fall back to `initialize` — Claude Code does — could not connect at all.
  - Serving the handshake era only makes the discover probe miss with `METHOD_NOT_FOUND`, after which the host's `initialize` fallback succeeds and tools list normally.
  - Trade-off recorded in `main()`: the 2026-07-28 per-request-envelope era is not served on stdio until hosts stop falling back.
  - Added `ProtocolEraFallbackTests` covering the discover-then-initialize sequence; it fails against the previous `run(transport="stdio")` wiring.

## [0.21.1] - 2026-09-05

- **Mandatory HTML Artifact Publishing (`show-me`):**
  - Clarified frontmatter and Section 5 hard invariant: `show-me` must produce a standalone HTML artifact and publish via `artifact_sftp.publish` with an executive chat summary by default.
  - Added `--inline` execution mode flag for chat-only output (bypasses HTML artifact creation, auditing, and publishing).
  - Added `--no-publish` execution mode flag for local-first HTML artifact generation and audit under `docs/<slug>.html` without remote SFTP publishing.
  - Preserved `verify_connection=true` diagnostic parameter in follow-up `artifact_sftp.setup` call when remote preflight fails.
  - Synced documentation across `README.md` and `README.th.md`.

## [0.21.0] - 2026-08-29

- **Two-Tier Read Resolution Engine (`artifact-sftp-read`):**
  - **Tier 1 (Local-First):** Resolves local `$project/docs/artifacts/` archive with zero network I/O (`source: local_archive`, `network_accessed: false`).
  - **Tier 2 (Remote SFTP Fallback):** Securely fetches and caches private/cross-project artifacts under `$HOME/.cache/artifact-sftp/remote/` using owner-managed SFTP configuration in `~/.config/artifact-sftp/config` (`source: remote_sftp`, `network_accessed: true`).
  - Hard 5 MiB file size safety ceiling on remote artifact transfers and cached reads.
  - Strict publish custody gate preservation: cache paths accepted only for `read` operations, never for `publish` verification.
  - Declared `openWorldHint=True` on `artifact_sftp.read` MCP tool.
- **Editorial Aesthetics & High-Impact Business Archetypes (`visual-illustrator`):**
  - Integrated editorial diagram styling (Target Density 4/10, strict 1–2 color budget, zero drop-shadows).
  - Added 4 Tier-2 Business Archetypes: Flywheel / Loop with Central Shared Hub, 2x2 Strategy Matrix, User Journey / Story Map, and Sankey / Funnel.
  - Added Self-Improving Multi-Agent Loop artifact (`docs/artifacts/test-codex-editorial-loop.html`) with WCAG AA compliant text contrast.
- **Pre-Flight Editorial Audit Gate (`artifact-audit`):**
  - Dimension 2 checks flagging drop-shadow blur filters and rainbow color palettes (>2 saturated accents).
- **Tracked Architecture Decision Record (ADR 0001):**
  - Added `docs/adr/0001-s3-cloudflare-r2-driver.md` detailing Cloudflare R2 + Custom Domain + Cloudflare Access with fail-closed provisioning sequence and MCP boundary.
- **Agent Governance & PR Lifecycle Policy (`AGENTS.md`):**
  - Codified automated GitHub Codex bot review & CI matrix monitoring workflow.

## [0.20.0] - 2026-08-27

- **Archify Typed Diagram Engine & Autonomous Quality Assurance:**
  - Integrated full Archify diagramming engine into `tools/archify/` supporting 5 core archetypes: **Architecture**, **Workflow**, **Sequence**, **Dataflow**, and **Lifecycle**.
  - **Thai Typography Invariant Guarantee:** Integrated automatic `line-height >= 1.5` and multiline `<tspan dy >= 1.5em>` formatting across all diagram text elements to prevent vowel/tone-mark overlap.
  - **Zero-Collision Auto-Layout Engine:** Built-in orthogonal routing, node clearance validation ($\ge 40\text{px}$), edge badge masks, and strict viewBox containment validation.
  - **Standard Fullscreen Pan & Zoom Lightbox:** Integrated two-tier canvas engine (`.lightbox-viewport` + `.lightbox-canvas`), drag-to-pan, cursor-centered wheel zoom, mobile touch, and toolbar controls.
  - **Tooling & CLI Utilities:** Added `archify render`, `archify compare`, `archify deliver`, `archify preview`, `archify validate`, `archify inspect`, `archify visual-check`, `archify guide`, `archify brands`, and `archify doctor`.
  - **Robustness & Parity Fixes:**
    - Edge roles preservation and serialization in workflow diagrams.
    - Legend font-size measurement and SVG rendering parity.
    - ViewBox boundary checks preventing out-of-bounds relationship labels.
    - Theme resolution mismatch detection in `visual-check`.
    - Non-blocking layout report generation avoiding truncated stdout JSON in `inspect architecture`.
  - **Test Suite:** Added 9 new unit tests in `tests/test_archify_engine.py` covering all archetypes, visual-checks, brand catalog, and layout report completion, bringing test suite to 56 automated tests.

## [0.19.2] - 2026-08-26

- **Standardized Bulletproof Pan & Zoom Viewport Lightbox Engine:**
  - Codified the 5 Enterprise Invariants for interactive diagram lightboxes in `visual-illustrator`: Two-tier architecture (`.lightbox-viewport` + `.lightbox-canvas`), full transform matrix engine (`canvas.style.transform = translate(X, Y) scale(S)`), triple-mode navigation (mouse drag-to-pan, cursor-centered wheel zoom, mobile touch), integrated controls toolbar (➕, ➖, ↺, scale badge, ✕ close Esc), and single-node SVG transfer to avoid ID collision.
  - Added strict Dimension 2 audit gates in `artifact-audit` to 🔴 **BLOCK** any diagram lightbox missing two-tier containers, `translate()` matrix transform, or mouse drag-to-pan handling.
  - Verified autonomous diagram generation across both Claude Subagent (`test-subagent-panzoom.html`) and Codex (`gpt-5.6-luna[max]` via ACP, `test-codex-panzoom.html`) with 100% compliance.
  - Expanded test suite in `tests/test_diagram_audit_collision.py` to 47 passing tests.

## [0.19.1] - 2026-08-25

- **Thai Typography & Line-Height Standards (`line-height >= 1.5`):**
  - Mandated `line-height >= 1.5` (recommended `1.6`–`1.7`) for all Thai prose, paragraphs, list items, tables, and callouts in `thai-prose-craft` and `artifact-curator` to prevent vertical collisions between lower vowels (สระล่าง `ุ, ู`) of line $N$ and upper vowels/tone marks (สระบน/วรรณยุกต์ `ิ, ี, ่, ้`) of line $N+1$.
  - Mandated multiline SVG `<text>` vertical step $\text{dy} \ge 1.5\text{em}$ (or $\ge 1.5 \times \text{font-size}$) and node bounding box height clearance in `visual-illustrator`.
  - Added strict audit gates in `artifact-audit`: Dimension 1 (🔴 **BLOCK** for `line-height < 1.3`, 🟡 **WARN** for $< 1.5$) and Dimension 2 (🔴 **BLOCK** for SVG `<tspan dy>` step $< 1.3 \times \text{font-size}$).
  - Added unit test suite in `tests/test_diagram_audit_collision.py` (`test_thai_line_height_gates`, `test_thai_svg_multiline_step_gate`) with full suite passing 100%.

## [0.19.0] - 2026-08-24

- **Mandatory Agent Plugins 1.0.0 Pre-Publish Hard Gate:** Added Dimension 4 check in `artifact-audit` to 🔴 **BLOCK** any manifest schema, MCP configuration, skill frontmatter, or leaked internal script violation. Integrated all 5 conformance checks into first-class pytest test cases (`test_manifest_conformance`, `test_mcp_conformance`, `test_claude_mcp_compatibility_conformance`, `test_skills_conformance`, `test_mcp_only_agent_routing_conformance`).
- **Dynamic Plugin Version Footer Stamping:** Upgraded `publish.sh` to dynamically resolve the plugin version from `plugin.json` and stamp `artifact-sftp vX.Y.Z` into the metadata footer (`<footer data-artifact-meta...>` -> `artifact: <slug> · v<ver> · artifact-sftp v<plugin_ver> · created <timestamp>`). Added publisher test assertion.
- **`show-me` Skill Overhaul (3 Pillars & 4 Depths based on ELI5.cc):**
  - **The 3 Mandatory Pillars (The Triad of Trust):** Every explanation must feature a **Visual Diagram** (SVG/Mermaid/Tree), **Plain Language** (anti-slop prose with analogies beside real names), and **Checkable Sources** (clickable `file:///...#Lxx` source links, configuration keys, or specs).
  - **One Idea, Four Depths (Official ELI5.cc Tiers):** Supports 4 adjustable depth levels: `ELI5` (Level 1, Default — intuition and everyday comparisons), `ELI10` (Level 2 — structured cause-and-effect flow), `ELI15` (Level 3 — system mechanisms, sequence flows, API contracts), and `Expert` (Level 4 — full architecture, invariants, concurrency, failure modes).
  - **Depth Controls:** Added CLI flags `--depth eli5|eli10|eli15|expert` (and `--depth 1..4`), natural language routing, and progressive deepening on follow-up questions.

## [0.18.1] - 2026-08-24

- **100% Borderless Fullscreen Viewport Lightbox:** Upgraded the diagram `<dialog>` lightbox component to a true `100vw × 100vh` borderless Zen canvas, eliminating floating card borders and removing footer waste for maximum vertical viewing space.
- **Interactive Canvas Pan & Zoom Engine:** Implemented CSS transform-based pan-and-zoom (`translate(x, y) scale(s)`) with smooth mouse dragging, mouse wheel zooming centered at the cursor, touch support for mobile, and integrated zoom toolbar (`➕ / ➖ / ↺` + scale indicator badge).
- **Zero-Collision Geometry & Orthogonal Channel Routing:** Established strict layout rules in `visual-illustrator`:
  - Mandatory background `<rect>` pill badges behind all connection label texts to prevent path slicing through text glyphs.
  - Manhattan orthogonal channel routing with dedicated Y-offsets and minimum 20px clearance between parallel lines.
  - Bounding box safety clearances ($\ge 60\text{px}$ horizontal, $\ge 40\text{px}$ vertical).
- **artifact-audit Zero-Collision Gate:** Added Dimension 2 checks that 🔴 **BLOCK** unbadged connection labels, overlapping node bounding boxes, or collinear path collisions.
- **Collision Test Suite:** Added `tests/test_diagram_audit_collision.py` covering clean diagrams, unbadged label blocking, and raw Mermaid blocking.
- **Antigravity Global MCP Registration:** Configured `artifact-sftp` MCP server across Antigravity configuration paths (`~/.gemini/config/mcp_config.json`, `~/.gemini/antigravity/mcp_config.json`, `~/.gemini/antigravity-ide/mcp_config.json`).

## [0.18.0] - 2026-08-24

- Adopt **Option 4 (Static Sanitized Inline SVG Delivery)** for published HTML artifacts, resolving the Mermaid renderer paradox (Issue #21). Mermaid remains the lightweight authoring format for inline chat and pure Markdown documents, while published HTML requires self-contained, sanitized inline SVG.
- Enforce **100% Fit-First Responsive Diagram Layout** (`max-width: 100%`, `overflow: hidden`, strictly no horizontal scrolling on primary diagram cards) to preserve the big-picture overview in published artifacts (Issue #23).
- Introduce **Viewport Lightbox / Expand Detail** (`<dialog>` + `showModal()`) with accessible Zoom In/Out/Reset controls, keyboard navigation (`Esc`), backdrop click, focus trapping, and focus restoration for detail inspection.
- Update `artifact-audit` pre-flight gate with 🔴 **BLOCK** for raw unrendered Mermaid in published HTML, horizontal scrolling on primary diagram overviews, and unsafe SVG content (`<script>`, inline `on*` handlers, external URLs, or colliding IDs); 🟡 **WARN** for complex diagrams (>12 nodes) lacking an Expand Detail trigger.
- Update `skills/visual-illustrator/SKILL.md`, `skills/show-me/SKILL.md`, and `skills/artifact-audit/SKILL.md` to reflect the new diagram ergonomics and audit standards.
- Add formal Technical Specification at `docs/rfcs/rfc-diagram-ergonomics-and-renderer.md`.

## [0.17.3] - 2026-08-22

- Rework `show-me` around comprehension: the skill now aims to make a reader who knows nothing about the topic understand it, with depth treated as a follow-up the reader asks for rather than a default. The posture is adapted from the `eli5` skill (anthropics/claude-plugins-community, MIT), bounded by a rule that an analogy sits beside a real name and never replaces it, so a reader who greps for a term still finds it.
- Make the `artifact-audit` pre-flight gate mandatory in `show-me`. The skill previously published HTML artifacts without mentioning the gate at all, so a diagram could reach SFTP without the quality, link, and secret checks every other publish path enforces.
- Grant standing publish authorization for the `private` + 🟢 PASS case in `show-me` and `artifact-sftp`. That case now calls `artifact_sftp.publish` with `confirm: true` without asking again; 🟡 WARN still requires explicit acknowledgement, 🔴 BLOCK still halts, and `public` is never automatic and always needs `confirm_public: true`.
- Stop `show-me` from naming internal implementation scripts in its call-tree example, matching the MCP-only routing policy the other skills are tested against.
- Reframe the README around the whole document loop — write, tighten, structure, draw, audit, publish, keep — with a table naming the skill that owns each step. The previous opening described a file uploader, which is the last step only.
- List all ten shipped skills in the README, grouped as publishing, document craft, and quality gate. `artifact-audit`, `thai-prose-craft`, `artifact-curator`, `visual-illustrator` and `doc-synchronizer` were absent from it entirely, so half the plugin was undocumented at its front door.
- Move the Skills section above the installer and MCP configuration sections. It sat at line 166, 145 lines below the promise that each step is a skill you can invoke on its own.
- Add `README.th.md`, a Thai companion carrying the concepts, the publish journey, the URL anatomy and the skill roster. It deliberately omits setup, MCP configuration, the security model and maintainer commands, pointing at `README.md` for those, so the two files cannot drift on volatile facts.
- Add a language switcher as the first line of both READMEs.
- Bump the version the MCP server advertises at initialization. `build_server()` hard-coded `0.17.2`, so every client diagnostic identified a 0.17.3 server as 0.17.2.
- Stop `show-me` claiming the published bytes were SHA-256 matched. A private publish with no Cloudflare service token skips authenticated HTTP verification and returns `content: not_independently_byte_verified`; the skill now reports that field as it comes back instead of upgrading it.
- Correct the documented publish order. The secret scan runs before any local archive is written, so a secret-blocked publish leaves nothing under `docs/artifacts/` — the README and the explainer artifact previously showed archival first, sending readers to look for files that were never created.
- Reconcile the MCP server's own publish instruction with the standing-approval policy. It read "needs user approval" while `show-me` and `artifact-sftp` grant that approval in advance for the `private` + PASS case, so an agent received two contradictory rules. The instruction now states what is actually invariant: `confirm=true` is always required, the calling skill may hold standing approval for the private path, and public publishing is never automatic.

## [0.17.2] - 2026-08-18

- Parse the Artifact SFTP config instead of sourcing it. `publish.sh` walked the file through `. "$CONFIG"`, which executed every value as shell: a password containing `$(...)` or a backtick ran as the publishing user, and a stray line such as `PATH=/tmp/evil` silently redirected the helpers the publisher invokes. Values are now split on the first `=` and assigned only for allowlisted keys, and an unrecognized key is rejected.
- Allow any character except CR/LF in `SFTP_PASS`. The shell-safe allowlist was a consequence of sourcing the config, and it locked out passwords containing common metacharacters. Keys that still reach a shell word, a `curl -K` directive, or interpolated HTML keep the original restriction.
- Stop stripping whitespace from config values in `sftp_helper.py`, so a password that begins or ends with a space no longer authenticates with a silently different secret.
- Enforce `artifact-audit` as a mandatory, un-bypassable Pre-Flight Quality & Security Hard Gate in `artifact-sftp` and `artifact-groom`, halting publication whenever critical blockers (secrets, broken Mermaid syntax, dead links) are detected.

## [0.17.1] - 2026-08-18

- Fix author font-family override bug by injecting the default Sarabun typography declaration immediately after opening `<head>` instead of before closing `</head>`.
- Fix latent awk parameter syntax error (`close` keyword renamed to `close_at`) in `stamp_open_head`.
- Prevent version footer stacking on republished read-back copies by removing stale `<footer data-artifact-meta...>` tags before applying the updated metadata footer.
- Allow proactive scaffolding of template configuration with secure permissions (0700/0600) and placeholder keys in `artifact-sftp-setup`, avoiding interactive terminal wizards and protecting credential privacy.

## [0.17.0] - 2026-08-17

- Add `artifact-audit` skill as a pre-flight quality, security, and integrity gatekeeper evaluating Thai prose (anti-slop), Mermaid syntax safety, 3-tier layout, broken links, and secret leakage prevention.
- Upgrade `artifact-groom` skill into an end-to-end 6-stage modernization and publishing suite that diagnoses quality with `artifact-audit`, refactors sources with the specialized DocCraft suite (`thai-prose-craft`, `visual-illustrator`, `artifact-curator`, `doc-synchronizer`), and automatically publishes upgraded versioned snapshots via `artifact_sftp.publish`.
- Integrate pre-flight quality checks with `artifact-audit` into `artifact-sftp` before executing publications.

## [0.16.0] - 2026-08-17

- Add `thai-prose-craft` skill for executive and natural Thai prose editing, anti-AI slop filtering, and authentic bilingual technical terminology.
- Add `artifact-curator` skill for high-impact Markdown artifacts, 3-tier progressive disclosure, scannable callouts/alerts, and comparison tables.
- Add `visual-illustrator` skill for syntax-safe Mermaid diagrams with double-quoting enforcement, microservice/cloud topologies, ERDs, state machines, and enterprise color palettes.
- Add `doc-synchronizer` skill for automated auditing of code-to-docs parity, broken links and anchors, and multi-manifest version synchronization across plugin registries.

## [0.15.0] - 2026-08-17

- Add explicit anti-pattern rules across skills to eliminate redundant post-publish verification calls (no automated read/fetch after publish), optimizing tokens and context window.
- Expose complete draft metadata (`path`, `mtime`, `size`, `sha256`) in `artifact_sftp.list` to power offline artifact grooming within the MCP boundary.
- Bound and paginate `artifact_sftp.list` with `limit: int = 100` parameter, early exit in filesystem walk, directory pruning for build/test/cache trees (`dist`, `build`, `coverage`, `.next`, etc.), and truncation reporting.
- Preserve real deletion permission and transport errors in OpenSSH mode by probing remote directory existence before running deletion batches instead of suppressive flags.
- Break snapshot version tie-breaks deterministically by timestamp `(version, timestamp)` on retried uploads.
- Scope draft discovery directory exclusions strictly to recognized artifact archive directories.
- Detail all publisher-injected mutations (Google Fonts Sarabun link & style, charset, lang attribute, footer) in `artifact-groom` normalization guidance.

## [0.14.0] - 2026-08-15

- Add `artifact_sftp.list` MCP tool to list local artifact archives and discovered workspace HTML drafts in a project (Local-First).
- Add `artifact-groom` skill for project-wide artifact health auditing, categorization (Fresh, Stale, Unlinked, Orphaned, Local Draft), and safe curation.
- Improve `sftp_helper.py` delete operation to properly propagate real permission/IO errors while idempotently handling `ENOENT`.
- Make OpenSSH unpublish/delete truly idempotent using `-rmdir` in batch scripts.
- Scope `PUBLIC_BASE_URL` validation to publish operations, allowing unpublish/delete on unconfigured or legacy viewer URLs.
- Improve `setup.sh` diagnostic classification for invalid `PUBLIC_BASE_URL` in `setup_status`.
- Update `show-me` skill to require explicit user approval before publishing.

## [0.13.0] - 2026-08-15

- Add `artifact_sftp.unpublish` MCP tool to safely remove published HTML artifacts from the remote SFTP host by slug while strictly preserving local archives in `docs/artifacts/`. Supports `confirm=true` (and `confirm_public=true` for public visibility) and `--dry-run` preflight (closes #9).
- Make first-machine Artifact SFTP setup diagnosable through MCP: the packaged launcher now
  fails closed with distinct portable-host errors, `setup_status` returns redacted structured
  local prerequisites, and `verify_connection: true` adds a bounded no-write authenticated SFTP
  preflight without exposing a direct shell fallback.
- Add a complete environment-owner setup guide, clean-home MCP regressions, and clear separation
  between plugin startup, local configuration, and remote SFTP failures.
- Reject malformed `PUBLIC_BASE_URL` values before publish and make 1Password `op.exe` resolution
  consistent with setup status for WSL/Git Bash environments.

## [0.12.0] - 2026-08-15

- Add root `.mcp.json` so Claude Code can start the MCP server. That installer reads a root
  `.mcp.json` or an `mcpServers` field in `.claude-plugin/plugin.json`, and reads neither
  the portable `mcp.json` nor `.codex-plugin/`. Since MCP-only routing landed in 0.11.0 the
  plugin installed and its skills loaded there, but the host reported
  `0 plugin MCP servers` and every `artifact_sftp.*` tool was missing — which agents
  correctly read as a stop condition, so publishing was unreachable on that host.
- The new entry is not a copy of `mcp.json`: Claude Code expands `${CLAUDE_PLUGIN_ROOT}`
  rather than `${PLUGIN_ROOT}`, and does not supply `PLUGIN_DATA`, which the launcher
  requires — without it `bin/artifact-sftp-mcp` exits 78 and the host registers a server
  it never starts. `PLUGIN_DATA` now points outside the plugin directory so the `uv`
  environment survives plugin updates.
- Keep the MCP adapter's own virtualenv out of a child script's `PATH`. Launched by `uv run`,
  the adapter prepends its own virtualenv to `PATH`, which carries only `mcp[cli]`. Subprocess
  scripts resolving `python3` from `PATH` (such as `setup.sh` and `publish.sh`) now correctly
  reach the system or environment interpreter carrying `paramiko`.
- Add the `show-me` skill (adapted from humanlayer's show-me under MIT) to create and publish
  the smallest diagram, table, or visual artifact that makes a point, published directly through
  `artifact_sftp` with a strict "never draw a secret" invariant.

## [0.11.1] - 2026-08-12

- Fix HTML stamping for case-insensitive HTML tag names, including uppercase `HTML`, `HEAD`,
  and `BODY` documents.

## [0.11.0] - 2026-08-12

- Add portable root `mcp.json` discovery and a plugin-relative stdio launcher. AI-agent skills
  and the root policy now require `artifact_sftp.*` MCP routing; unavailable MCP is a stop
  condition rather than a shell, SFTP, or HTTP fallback.
- Make bundled implementation scripts reject ordinary direct invocation, and replace the
  agent-facing setup flow with a pre-provisioned MCP boundary that never requests or relays
  credentials.
- Make [Sarabun](https://fonts.google.com/specimen/Sarabun) the default Thai font in every
  published artifact, using the official Google Fonts stylesheet with `font-display=swap` and
  a Thai-safe fallback stack.

## [0.10.0] - 2026-08-10

- Add a local stdio MCP server (`artifact-sftp-mcp`) with typed `setup_status`, safe
  terminal-only setup instructions, confirmation-gated publishing, and bounded local
  artifact read-back. It delegates to the existing hardened scripts rather than
  reimplementing SFTP, and adds in-memory plus real-child-process stdio tests.

## [0.9.0] - 2026-08-10

- Add the dedicated `artifact-sftp-read` skill and an offline resolver that maps a canonical
  or versioned artifact URL (or the publisher's `read-back:` line) to the local archived bytes.
  Agents can now inspect an artifact they just published without WebFetching a private
  Cloudflare Access viewer URL.
- Add a portable root `plugin.json` targeting Agent Plugins 1.0.0, make all bundled skill
  frontmatter conform to Agent Skills, and validate the portable manifest/skills in CI. The
  existing Codex and Claude packaging files remain compatibility metadata for their installers.
- Fix footer stamping to target the final `</body>` rather than a matching string inside an
  inline script, with a regression test covering a single-line bundled document.

## [0.8.0] - 2026-08-08

- Guarantee the stamped page declares UTF-8 (`<meta charset="utf-8">`) and sets
  `<html lang="...">` when the source HTML lacks them, so non-ASCII text (Thai etc.)
  renders correctly instead of mojibake.
- Enlarge the artifact footer from 12px to 14px and darken it for readability.
- Add `DEFAULT_LANG` (default `th`) and `DEFAULT_TIMEZONE` (default `Asia/Bangkok`) config
  keys: the stamped page language and footer time now follow these instead of a hardcoded
  zone. Set them at setup time with `--lang`/`--timezone` (the wizard prompts for both) or
  by editing the config directly. The footer label now uses the system zone abbreviation
  (`Asia/Bangkok` → `+07`/`ICT` depending on tzdata) via `date '%Z'`.

## [0.7.0] - 2026-08-06

- Replace HTTP basic auth with **Cloudflare Zero Trust** as private-artifact protection.
  Removed the `BASIC_AUTH` config key, the `--basic-auth` setup flag, the wizard prompt,
  and the basic-auth curl verify path — private reads and verification now rely solely on
  a Cloudflare Access service token (`CF_ACCESS_CLIENT_ID`/`CF_ACCESS_CLIENT_SECRET`).
  Migration: remove `BASIC_AUTH` from existing configs (a config that still carries it is
  rejected by `setup.sh --status`) and add the service token to enable HTTP verification.
- Update all docs and marketplace descriptions (SKILL, README, setup guide, archive README)
  to state that private artifacts are protected by Cloudflare Zero Trust.

## [0.6.0] - 2026-08-05

- Document the read-back protocol in SKILL.md: a private artifact's URL cannot be
  fetched over HTTP — basic auth plus the Cloudflare Access gate block even the
  publishing account — so read it back from `docs/artifacts/<tool>/<visibility>/<slug>/`
  or the SFTP path in the config. Proven empirically with A/B tests using real agents:
  with no archive in reach and no documented protocol, agents give up ("cannot read")
  and may even try the wrong SFTP host; with the protocol documented, they identify the
  correct read path immediately.
- Publish output now prints a parseable `read-back: <path>` line on stderr (renamed
  from `local copy:`), so the agent that just published gets the exact local path of
  the upload in hand. The last stdout line remains the artifact URL.

## [0.5.0] - 2026-08-05

- Require every real publish to create a stamped local copy under
  `docs/artifacts/<tool>/<visibility>/<slug>/` before SFTP upload. The publisher exits
  `9` and skips the upload when the local archive path cannot be created or is a symlink.
- Prove `private` instead of asserting it. After a private publish the script now
  re-fetches both `index.html` and the immutable snapshot carrying no credentials;
  if either artifact comes back it exits `7` with take-down instructions, without
  printing the URL. Inconclusive anonymous probes fail closed with exit `8`, and
  the probe disables ambient `curlrc` credentials. Found in the field: a
  `claude/private/` path served the full document to anonymous requests while the
  script reported "readable only with the configured credentials" — the authenticated
  verify had passed, and nothing had ever checked the other half.

## [0.4.1] - 2026-07-31

- Stamp the page footer in Thai local time (`Asia/Bangkok`, labeled ICT) instead
  of UTC. Snapshot filenames stay UTC for machine sorting.

## [0.4.0] - 2026-07-30

- Add Claude Code packaging: `.claude-plugin/plugin.json` and
  `.claude-plugin/marketplace.json`, so the plugin installs with
  `/plugin marketplace add iicmaster/artifact-sftp` and
  `/plugin install artifact-sftp@artifact-sftp`.
- Document Claude Code in the README install section, including the
  personal-skills-directory alternative for setups that do not use the plugin
  system, and note when to prefer it over the native Artifact tool.
- Route Claude Code first-run configuration to the setup skill in `SKILL.md`.
- Bring `.codex-plugin/plugin.json` up to the released version, which had stayed
  at `0.3.0` through the `0.3.1` release.

## [0.3.1] - 2026-07-28

- Accept `claude` as a `--tool` value across publish/setup scripts and docs, so
  artifacts published from Claude Code land under `/claude/` in the URL path.

## [0.3.0] - 2026-07-23

- Add a standalone Codex marketplace manifest and public installation instructions.
- Add the first-run setup skill with guarded credential handling and readiness checks.
- Add cross-platform CI, release-tree secret scanning, security reporting
  guidance, and an MIT license.
- Verify public dry-run, password-auth SFTP connectivity, and offline
  regression suites.

## [0.2.0] - 2026-07-23

- Add the interactive first-run setup command and non-mutating `--status` check.

## [0.1.0] - 2026-07-18

- Initial Codex/OpenClaw plugin with private-by-default SFTP artifact publishing.
