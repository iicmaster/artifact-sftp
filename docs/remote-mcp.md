# Remote read-only MCP server (environment owner)

`artifact-sftp-remote` lets Claude in the cloud (claude.ai, mobile, Cowork) list and read
artifacts that are already in Cloudflare R2, through a custom connector. It is a separate
entry point: the local stdio server, its tools, and its configuration are unchanged.

This is an owner checklist. An AI agent must not run it, and no value below belongs in a
chat, an MCP argument, or Git.

```text
Claude ──HTTPS──> Cloudflare Access ──tunnel──> artifact-sftp-remote ──GET──> R2
                  signs the person in            verifies the Access
                  (Managed OAuth)                assertion, holds the key
```

## What it can and cannot do

| | |
|---|---|
| `artifact_remote_list` | current pages, newest first, optionally by namespace or visibility |
| `artifact_remote_read` | one page as readable text (default) or HTML source, in bounded chunks |
| Not exposed | publish, unpublish, migrate, setup, version history (`_history/`), any other object in the bucket |
| Not readable | pages still on the legacy SFTP host. They appear here once migrated to R2 |

Everyone whom the Access policy admits can list the name, date, and size of every private
artifact in the bucket and read all of them. On the viewer site a person needs the URL first;
here the list hands it over. The policy is the only per-person control, so keep it as narrow
as the one on the viewer site.

One list call makes at most 100 storage requests, and at most four calls run at a time. In a
bucket too large for that, the answer says `listing_complete: false`; filter by namespace.

Text that a page's scripts draw at view time (some charts) is not in the text output.

## 1. Create a read-only R2 key

R2 → Manage API tokens → create a token with **Object Read only**, applied to the artifact
bucket alone. Do not reuse the publisher's key: that one can write.

## 2. Create the Access application first

Order matters. The application must exist before the hostname routes anywhere.

1. Zero Trust → Access controls → Applications → Add → **Self-hosted**.
2. Destination: a new hostname, for example `artifacts-mcp.example.com`, with the **path left
   empty** so that the OAuth discovery paths are covered too.
3. Policy: Allow, for the same people as the private viewer application.
4. Edit → Additional or Advanced settings → turn on **Managed OAuth**, and set **Allowed redirect URIs** to
   `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`.
   Leave localhost and loopback clients off unless Claude Code will use this URL too.
5. Copy the **Application Audience (AUD) tag** and note the team domain
   (`<team>.cloudflareaccess.com`).

## 3. Run the server

On a host you already run, with the environment from
[deploy/remote/remote.env.example](../deploy/remote/remote.env.example) in a mode `0600` file
outside the checkout:

```bash
docker build -f deploy/remote/Dockerfile -t artifact-sftp-remote .
docker run -d --name artifact-sftp-remote --restart unless-stopped \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --env-file /etc/artifact-sftp-remote.env \
  -p 127.0.0.1:8787:8787 artifact-sftp-remote
```

Keep the `127.0.0.1:` prefix: nothing but the tunnel should reach the port. Without Docker,
run `uv run --locked artifact-sftp-remote` from the checkout as a service with the same
environment; it binds to `127.0.0.1:8787` by itself.

The server refuses to start, with exit 78 and the name of the setting, if anything is missing
or malformed. There is no setting that turns sign-in checks off.

## 4. Connect the tunnel

Zero Trust → Networks → Tunnels → a `cloudflared` tunnel on that host → add a public hostname
`artifacts-mcp.example.com` → `http://localhost:8787`. Do not override the HTTP Host header:
the server only answers for `ARTIFACT_REMOTE_PUBLIC_HOST`.

If the zone uses **Block AI bots** or an AI bot policy, allow agent traffic to this hostname.
Otherwise sign-in works and every later call is blocked. Claude connects from
`160.79.104.0/21`.

## 5. Check, then add the connector

```bash
# On the server: the process itself refuses a request that did not come through Access.
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8787/mcp   # 401

# From anywhere: Access answers, not the server.
curl -si -X POST https://artifacts-mcp.example.com/mcp | head -20            # 401 from Cloudflare
```

Then in Claude: Settings → Plugins (or Connectors) → Add custom connector →
`https://artifacts-mcp.example.com/mcp`, and sign in on the Cloudflare page. Ask Claude to
list the latest artifacts.

| Symptom | Likely cause |
|---|---|
| "Couldn't register with sign-in service" | Claude's callback URLs are missing from step 2.4 |
| Sign-in works, no tools appear | an AI bot rule on the zone, or the tunnel is not healthy |
| Every call answers 401 after sign-in | wrong AUD tag or team domain in the server environment |
| 421 | `ARTIFACT_REMOTE_PUBLIC_HOST` differs from the hostname, or the tunnel rewrites Host |
| 503 `sign_in_keys_unavailable` | the server cannot reach the team domain over HTTPS, or a token names a key it fetched for less than a minute ago (rotation, or a forged token): retry after a minute |
| `storage_unavailable` | wrong endpoint, bucket, or key, or the key is not allowed on this bucket |

## Turn it off

Changes at Cloudflare stop new sign-ins, but not tokens already issued: the server accepts
any correctly signed Access token until it expires (the application's session duration,
24 hours by default). So:

- **Stop now:** stop the container, or remove the public hostname from the tunnel. Nothing
  reaches the server after that.
- **Cut off storage:** revoke the R2 token. Every read and list fails at once, whatever
  token the caller holds.
- **Stop new sign-ins:** disable or delete the Access application. Sessions already open
  keep working until their tokens expire, so pair it with one of the two above.

None of these affects publishing or the viewer site.
