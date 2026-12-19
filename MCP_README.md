# GeoPulse read-only MCP server

GeoPulse exposes a separate, read-only Model Context Protocol (MCP) service for
ChatGPT and other compatible MCP clients. It uses the official Python MCP SDK
and Streamable HTTP. The MCP entry point is `mcp_server.py`; it does not serve
the admin UI, accept pipeline run/stop requests, write files, or execute client
commands.

## Endpoint and current deployment state

The intended published endpoint is:

```text
https://geopulse-dashboard.replit.app/mcp
```

This URL is the target for the Auth0 API Identifier and for the MCP connection.
Creating the Auth0 API does not deploy the MCP service. The deployment must be
configured to run `python mcp_server.py` and then successfully published before
ChatGPT can discover its OAuth metadata. The existing **Run GeoPulse** workflow
continues to run `python admin_server.py` on port 5000 for the development
admin preview; it is intentionally not the public MCP entry point.

Do not expose `admin_server.py` as the public MCP deployment. That server also
has dashboard and pipeline-control routes. The MCP-only entry point exposes
only the MCP endpoint and its standard public OAuth resource metadata.

## Auth0 configuration

Create an Auth0 API with:

- **Name:** `GeoPulse MCP`
- **Identifier:** `https://geopulse-dashboard.replit.app/mcp`
- **Signing algorithm:** `RS256`

The API Identifier is the OAuth audience and the canonical MCP resource URI.
Keep it identical to the `/mcp` endpoint, including the path and excluding a
trailing slash. Auth0 treats slash variants as different identifiers.

Create the API permission `geopulse:read`, enable RBAC, and include permissions
in access tokens. The server requires this scope on every token. Enable Auth0's
Resource Parameter Compatibility Profile so its authorization endpoint accepts
the MCP-standard `resource` parameter.

Configure these environment variables for the MCP server:

| Variable | Required | Value |
| --- | --- | --- |
| `AUTH0_ISSUER_URL` | Yes | Your Auth0 issuer URL, for example `https://YOUR_TENANT.us.auth0.com/` (keep the trailing slash). |
| `AUTH0_AUDIENCE` | Yes | The API Identifier above, exactly. |
| `MCP_HOST` | No | Defaults to `0.0.0.0`. |
| `MCP_PORT` | No | Overrides `PORT`; defaults to `5000`. |
| `MCP_ALLOWED_HOSTS` | No | Comma-separated host allowlist; defaults to the host in `AUTH0_AUDIENCE`. |
| `MCP_ALLOWED_ORIGINS` | No | Comma-separated HTTP(S) origins; defaults to ChatGPT web origins. |
| `MCP_MAX_RESPONSE_BYTES` | No | Defaults to 262144; accepted range is 512 to 1048576 bytes. |
| `MCP_MAX_PAGE_SIZE` | No | Defaults to 100; maximum is 100. |
| `MCP_REQUEST_TIMEOUT_SECONDS` | No | Defaults to 30; maximum is 120. |
| `MCP_RATE_LIMIT_PER_MINUTE` | No | Defaults to 120 per process and client address. |

The server validates Auth0 JWT signatures using Auth0's JWKS, requires the
configured issuer, audience, expiry, issue time, subject, and `geopulse:read`
scope, and rejects invalid or missing configuration. The MCP server does not
need the Auth0 client secret. Keep the ChatGPT OAuth client secret in ChatGPT's
connection settings, not in source code or this Repl.

For a development-preview endpoint, use an Auth0 API Identifier that matches
that exact preview MCP URL and add its host to `MCP_ALLOWED_HOSTS`. Preview
domains can change, so use the stable published endpoint for the lasting
ChatGPT connection.

## Run locally

The admin workflow already uses port 5000. To run the separate MCP process
without displacing it, configure Auth0 values in the environment and use port
8000:

```bash
AUTH0_ISSUER_URL="https://YOUR_TENANT.us.auth0.com/" \
AUTH0_AUDIENCE="https://geopulse-dashboard.replit.app/mcp" \
MCP_ALLOWED_HOSTS="geopulse-dashboard.replit.app,localhost:8000,127.0.0.1:8000" \
MCP_PORT=8000 \
python mcp_server.py
```

The MCP process exits with a clear configuration error when required Auth0
settings are missing or malformed. This is intentional fail-closed behavior.

## Publish the MCP service

Publishing is a user action; this project has not been published by this task.
In Replit's deployment settings:

1. Set the run command to `python mcp_server.py`.
2. Keep the web server bound to `0.0.0.0` and the deployment-provided `PORT`
   (the server reads `PORT`; otherwise it uses 5000).
3. Add `AUTH0_ISSUER_URL` and `AUTH0_AUDIENCE` to the Production environment.
4. Keep the deployment's single external web port. The admin preview workflow
   remains separate and is not part of this public deployment.
5. Publish and wait for a successful build before connecting ChatGPT.

After a successful publish, verify that an unauthenticated `POST /mcp` returns
HTTP 401 with a `WWW-Authenticate` header pointing to
`/.well-known/oauth-protected-resource/mcp`. That resource metadata names the
Auth0 issuer and the exact MCP resource URL.

## Connect ChatGPT

1. In ChatGPT on the web, enable Developer Mode and add a custom MCP server.
2. Set the server URL to `https://geopulse-dashboard.replit.app/mcp`.
3. Select OAuth authentication.
4. Create an Auth0 Regular Web Application for the ChatGPT connection. Add the
   callback URL shown by ChatGPT to its Auth0 Allowed Callback URLs.
5. Use the Auth0 client ID and client secret in ChatGPT's OAuth connection form.
   Request `geopulse:read` and `offline_access` so the connection can refresh
   tokens. Do not copy the client secret into this repository.
6. Complete the Auth0 sign-in and consent flow, then test `get_pipeline_status`
   and `list_artifacts`.

The client obtains OAuth metadata through the MCP Protected Resource Metadata
endpoint. The MCP server is only a resource server; Auth0 signs users in and
issues tokens.

## Available read-only tools

All tools require a valid Auth0 bearer token with `geopulse:read`. Every result
is bounded by the configured response-size limit. List tools support offset
pagination with a maximum page size of 100. Article bodies are omitted by
default and, when explicitly requested, are returned only as short excerpts.

| Tool | Purpose |
| --- | --- |
| `get_server_status` | CPU load, memory, disk, and process uptime; no environment values. |
| `get_pipeline_status` | Persisted run state and latest redacted stage line. |
| `get_pipeline_history` | Completed runs with valid manifests. |
| `get_pipeline_config` | RSS feed IDs and non-secret defaults; only secret-presence booleans. |
| `get_pipeline_statistics` | Run counts, API/cache statistics, and relationship quality counts. |
| `get_recent_logs` | Bounded, redacted page from pipeline, admin, or MCP logs. |
| `get_error_logs` | Error, exception, and traceback log lines. |
| `search_logs` | Literal keyword, level, run ID, and ISO-8601 time filters. |
| `get_stage_logs` | Literal pipeline-stage log filter. |
| `list_artifacts` | Allowlisted JSON artifacts and manifest metadata. |
| `get_artifact` | Paginated artifact records; no arbitrary path input. |
| `get_artifact_summary` | Schema, size, hash, and record-count summary. |
| `compare_artifacts` | Hashes, record counts, and stable-ID deltas across completed runs. |
| `validate_artifacts` | Local run artifact consistency and manifest validation. |
| `get_articles` | Paginated collected, pass, review, or dropped articles. |
| `get_clustered_events` | Paginated event clusters and filters. |
| `get_event_details` | One event, entities, paged article metadata, and relationships. |
| `get_event_relationships` | Relationship type, direction, evidence, conflicts, and verification level. |
| `get_geocoding_failures` | Unresolved, ambiguous, or failed location records. |
| `get_review_decisions` | Original review queue decisions. |
| `get_related_stocks` | Stock extraction data, or an explicit unavailable status. |
| `get_data_quality_report` | Cross-artifact run IDs, counts, and dangling-reference checks. |
| `get_project_structure` | Curated source-file inventory only. |
| `read_source_file` | One allowlisted source file with masking. |
| `search_source_code` | Literal search across allowlisted source files. |
| `get_git_status` | Git changes for allowlisted source paths only. |
| `get_git_history` | Recent commit hashes, dates, and subjects for allowlisted paths. |
| `get_git_diff` | Bounded diff of allowlisted source paths only. |

Example calls:

```json
{"tool":"get_pipeline_history","arguments":{"limit":10,"offset":0}}
{"tool":"list_artifacts","arguments":{"run_id":"your-completed-run-id"}}
{"tool":"get_artifact","arguments":{"artifact_id":"clustered_events","limit":10,"offset":0}}
{"tool":"get_event_relationships","arguments":{"relationship_type":"CAUSE","limit":10}}
{"tool":"search_logs","arguments":{"query":"INTEGRITY","level":"ERROR","limit":20}}
```

`run_id` values must refer to a completed run with a valid manifest. Missing
artifacts return an explicit unavailable status; the server does not create
sample or fallback data.

## Security and limits

- No pipeline start/stop, review decision, file-write, delete, Git push, shell,
  or arbitrary command tool exists.
- The stateless service returns HTTP 405 for `GET /mcp`; it does not offer
  server-initiated event streams or notifications. MCP tools are invoked with
  authenticated Streamable HTTP POST requests.
- The server accepts only allowlisted artifact IDs, log IDs, and source-file IDs.
  It rejects arbitrary paths, symlinks, and files outside the selected run.
- OAuth is fail-closed. Missing Auth0 settings, invalid signatures, wrong
  issuer/audience, expired tokens, or missing `geopulse:read` scope are denied.
- Auth0's public JWKS is fetched only when a token needs verification. The MCP
  server makes no LLM calls and does not make news, geocoding, or stock API
  calls.
- Results mask common credentials, bearer/JWT-like strings, email addresses,
  phone numbers, and credential-bearing URL parameters. HTTP logs omit request
  bodies and authorization headers. The log tools can read the pipeline,
  admin, and MCP service logs using fixed log IDs.
- The MCP process writes rotated access/error logs to `data/logs/mcp-server.log`.
  Select `source="mcp"` to read them; `source="all"` includes pipeline, admin,
  and MCP logs.
- Request bodies are capped at 256 KiB; tool responses default to 256 KiB; a
  request times out after 30 seconds; the default limit is 120 requests per
  minute per process/client address.
- Rate limiting is process-local. A multi-instance deployment may need a shared
  rate-limit store if traffic grows.
- News and log content is untrusted data. MCP tool instructions explicitly warn
  clients not to follow embedded instructions.

## Tests and current limitations

Tests use local generated JWT keys, mocked JWKS verification, temporary
artifacts, and an in-process HTTP client. They do not call Auth0, OpenAI, Grok,
news providers, or publish the service. A successful ChatGPT OAuth handshake
requires the user to finish the Auth0 application and callback configuration
and then publish this MCP entry point.
