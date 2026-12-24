# ADR 0003: Remote read-only MCP server behind Cloudflare Access

- **Status:** Proposed
- **Date:** 2026-12-24

## Context

The MCP server is local stdio, so only an agent on a machine with the owner's configuration can
read a private artifact. Claude in the cloud cannot: a private viewer URL answers with the
Access login, and the storage key must not travel through a chat. A custom connector needs a
public HTTPS endpoint that speaks Streamable HTTP and OAuth.

## Decision

1. **A second entry point, not a mode flag.** `artifact-sftp-remote` registers two new tools,
   `artifact_remote_list` and `artifact_remote_read`. The write tools are never registered in
   that process, and the distinct names keep the skills' `artifact_sftp_*` routing unambiguous
   when one person has both servers.
2. **GET only, with a read-only key.** Reads reuse the publisher's SigV4 client. The process
   needs an R2 "Object Read only" token, so a bug here still cannot write.
3. **Only current pages.** Keys must match `<namespace>/<private|public>/<slug>/index.html`.
   Version bundles and unrelated objects in a shared bucket cannot be named.
4. **Sign-in: Cloudflare Access Managed OAuth.** Access is the authorization server; this process
   verifies `Cf-Access-Jwt-Assertion` (RS256, team keys, issuer, audience, expiry) on every
   request and has no way to disable that.
5. **Hosting: a container on an existing server, behind Cloudflare Tunnel.**

## Alternatives

| Sign-in | Why not the default |
|---|---|
| OAuth server inside this process (the SDK supports it) | we would store clients, codes, and refresh tokens, and own their security, for a team that already has an identity provider |
| Access for SaaS (OIDC) plus our own token exchange | same storage problem with an extra hop |
| Hosted provider (Auth0, WorkOS, Stytch) | a second user list and vendor next to Access |
| Static bearer header | one shared secret for everyone, and only some Claude organizations can enter one |

| Hosting | Why not the default |
|---|---|
| Cloudflare Worker with an R2 binding | no key at all, which is attractive, but it means a second implementation in another toolchain, and the binding itself can write |
| Cloudflare Containers | the same image, with a paid plan; a reasonable later move |
| Public VM port with its own TLS | opens an inbound port that the tunnel makes unnecessary |

## Consequences

- One access list: removing a person from the Access policy also removes the connector.
- Access admits a person to all namespaces. Per-project access would need separate buckets and
  deployments, or a claim-based filter, neither of which is built.
- Pages on the legacy SFTP host stay unreadable remotely until migrated.
- **Not proven here:** the sign-in between claude.ai and Managed OAuth on a live tenant. Users
  reported failures in June 2026 (anthropics/claude-ai-mcp#410, closed without a recorded fix); a
  vendor guide updated in December 2026 documents this same combination (self-hosted
  application, Managed OAuth, tunnel). It is the first thing to check after deployment. If it
  fails, the storage and tool layers stay, and only `AccessGate` is replaced by an OAuth
  resource-server check.

## Sources

- MCP authorization, 2026-07-28: https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization
- Claude connector authentication: https://claude.com/docs/connectors/building/authentication
- Managed OAuth: https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/
- Validating Access JWTs: https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/
- R2 token permissions: https://developers.cloudflare.com/r2/api/tokens/
- The vendor guide: https://www.screamingfrog.co.uk/seo-spider/tutorials/how-to-connect-the-seo-spider-mcp-to-claude-ai-chatgpt-using-cloudflare-tunnel/
