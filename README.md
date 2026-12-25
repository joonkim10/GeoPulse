# GeoPulse deployment

GeoPulse's operations dashboard and analysis backend can run as separate
services. The user-facing demo remains a separate frontend; the standalone
dashboard serves only the existing operations pages and proxies their REST
requests to the backend.

## Services

| Service | Entry point | Responsibility |
| --- | --- | --- |
| Analysis backend | `python admin_server.py` | Authenticated admin REST API, pipeline process control, local artifacts, logs, run history, and usage metrics |
| Admin dashboard | `python admin_dashboard/server.py` | Existing admin HTML/CSS/JS pages and a same-origin proxy to the backend |
| Pipeline CLI | `python main.py` | Existing analysis pipeline, also launched by the backend when requested |

The dashboard server does not import the pipeline or read its files. It continues
to serve the UI when the backend is missing or unreachable and returns a
structured `503` or `502` only for API requests. The UI can therefore load while
RunPod is stopped.

## Run the backend on RunPod

Use a persistent volume for the GeoPulse checkout's `data/` directory so run
artifacts, caches, logs, and execution history survive pod restarts. Install
the project's Python requirements, then configure the following environment
variables in the RunPod secret/environment settings:

| Variable | Required value |
| --- | --- |
| `PORT` | Backend HTTP port exposed through HTTPS, for example `8000` |
| `GEOPULSE_BACKEND_API_ONLY` | `1`; hides user and admin pages from the backend service |
| `GEOPULSE_ADMIN_AUTH_REQUIRED` | `1`; administrator APIs require Auth0 |
| `AUTH0_ISSUER_URL` | Auth0 tenant issuer URL, ending in `/` |
| `GEOPULSE_ADMIN_AUDIENCE` | Identifier of the Auth0 API used by the dashboard |
| `GEOPULSE_ADMIN_CLIENT_ID` | Auth0 single-page application client ID |
| `GEOPULSE_ADMIN_SUBJECTS` | Comma-separated allowlist of administrator `sub` claims |
| `OPENAI_API_KEY` | Required by the existing analysis pipeline |

Add `XAI_API_KEY` when using Grok-backed collection or analysis. Configure any
other existing pipeline secrets in RunPod's secret store. These analysis
credentials stay on RunPod and are not copied to the dashboard host.

Start the backend:

```bash
PORT=8000 GEOPULSE_BACKEND_API_ONLY=1 GEOPULSE_ADMIN_AUTH_REQUIRED=1 \
  python admin_server.py
```

Expose this service through a stable HTTPS endpoint. Restrict network access to
the dashboard service where the hosting setup supports private networking.
Backend access tokens are validated by the backend against the Auth0 signature,
issuer, audience, SPA client, `geopulse:admin` permission, and subject allowlist.

## Run the dashboard on a separate host

Check out the repository or deploy `admin_dashboard/server.py`,
`admin_dashboard/runpod_control.py`, `geopulse_mcp/admin_auth.py`, and the
existing `web/` dashboard assets. Set:

| Variable | Required value |
| --- | --- |
| `PORT` | Public dashboard HTTP port, for example `8080` |
| `RUNPOD_API_KEY` | Secret RunPod REST API key; only stored on the dashboard server |
| `RUNPOD_POD_ID` | ID of the existing Pod to manage |
| `RUNPOD_BACKEND_PORT` | Optional Pod HTTP port; defaults to `8000` |
| `RUNPOD_BACKEND_URL` | Optional HTTPS backend URL override |
| `GEOPULSE_BACKEND_URL` | Optional fixed backend HTTPS origin; takes precedence over the derived Pod proxy URL |
| `GEOPULSE_ADMIN_ASSETS_DIR` | Optional absolute path to the existing `web/` directory |
| `AUTH0_ISSUER_URL` | Auth0 tenant issuer URL, ending in `/` |
| `GEOPULSE_ADMIN_AUDIENCE` | Identifier of the Auth0 administrator API |
| `GEOPULSE_ADMIN_CLIENT_ID` | Auth0 SPA application client ID |
| `GEOPULSE_ADMIN_SUBJECTS` | Comma-separated allowlist of administrator `sub` claims |

The default asset path is `web/` in the repository checkout. The dashboard
server serves the Auth0 configuration and validates admin bearer tokens locally,
so login and Pod controls remain available when RunPod is stopped. It also
forwards the same token to the analysis backend and does not store it. The
dashboard server makes RunPod REST calls itself; `RUNPOD_API_KEY` never reaches
the browser, backend, or logs. Pod status and actions use
`GET /v1/pods/{podId}` and `POST /v1/pods/{podId}/{start|stop|restart}` on
`https://rest.runpod.io`. The backend URL defaults to
`https://{RUNPOD_POD_ID}-{RUNPOD_BACKEND_PORT}.proxy.runpod.net`; set
`RUNPOD_BACKEND_URL` or `GEOPULSE_BACKEND_URL` if the Pod uses a custom HTTPS
route. Browser API requests remain same-origin, so the backend does not need to
enable cross-origin access.

Open `/runpod-setup` in the admin dashboard to see whether the server-side
RunPod settings and Auth0 configuration are present. The page does not accept
credentials; set them in the dashboard host's secret/environment manager, then
restart the dashboard service. Its connection test only performs a Pod status
GET and backend health check.

Start the dashboard:

```bash
PORT=8080 RUNPOD_BACKEND_PORT=8000 \
  python admin_dashboard/server.py
```

Place the dashboard server behind the hosting provider's HTTPS reverse proxy or
TLS endpoint. Configure Auth0 with the dashboard's public origin:

- Allowed callback URL: `https://<dashboard-host>/admin-auth/callback`
- Allowed logout URL and web origin: `https://<dashboard-host>/`
- API audience: the value of `GEOPULSE_ADMIN_AUDIENCE`
- Required API permission: `geopulse:admin`

The backend should not be configured with the dashboard host as an implicit
trust rule. It continues to validate the token itself on every protected API
request.

### Pod startup and safe controls

Configure the RunPod container's start command to run the checked-in startup
script from the mounted project directory, for example:

```bash
bash /workspace/GeoPulse/deploy/runpod/start_backend.sh
```

Expose the matching HTTP port (default `8000`) and keep the project's `data/`
directory on a persistent volume. The script starts `admin_server.py` in
API-only mode and keeps it in the foreground. After the Pod starts, the admin
page waits for `/healthz` to return the GeoPulse backend identity before it
enables pipeline execution.

The dashboard can start, stop, and restart the configured Pod; it never calls
the Pod deletion/termination API. Stop and restart require typing `STOP`. The
dialog warns when a pipeline is active or its status cannot be checked. Start
or restart may fail when RunPod cannot allocate the configured GPU; the page
shows a safe error and never prints the API key or provider response body.

## REST API

The dashboard preserves the existing `/api/admin/*` contract. Important
authenticated endpoints include:

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/admin/state` | Current run, analysis stages, API usage, estimated cost, and latest published run |
| `GET` | `/api/admin/usage` | Current run's stage-aggregated calls, tokens, cost estimate, and retries |
| `GET` | `/api/admin/runs/history?limit=50` | Recent runs, per-run usage, and whether verified JSON artifacts are available |
| `GET` | `/api/admin/runpod/config` | Safe configuration-presence flags and backend route mode; never returns secret values |
| `GET` | `/api/admin/runpod/status` | Pod state, GPU, uptime, backend health, and current pipeline activity |
| `POST` | `/api/admin/runpod/start` | Start the configured Pod |
| `POST` | `/api/admin/runpod/stop` | Stop the Pod; request body must include `"confirmation":"STOP"` |
| `POST` | `/api/admin/runpod/restart` | Restart the Pod; request body must include `"confirmation":"STOP"` |
| `GET` | `/api/admin/logs?limit=500` | Redacted current-run log tail |
| `GET` | `/api/admin/logs?run_id=...&limit=500` | Redacted log tail for the selected run |
| `GET` | `/api/admin/runs/{run_id}/logs` | Selected run's log lines and stage-progress snapshot |
| `GET` | `/api/admin/runs/{run_id}/logs/download` | Download the selected run's redacted log |
| `GET` | `/api/admin/runs/{run_id}/logs/download.zip` | Download the selected run's log, progress snapshot, and hash manifest |
| `GET` | `/api/admin/feeds` | Available RSS feed selection |
| `GET` | `/api/admin/auth/config` | Public auth mode and password readiness; never returns hash or key |
| `POST` | `/api/admin/auth/password/login` | Verify shared password and issue an HttpOnly session cookie |
| `POST` | `/api/admin/auth/password/logout` | Clear the password session cookie |
| `POST` | `/api/admin/runs` | Start a run or checkpoint using the existing validated options |
| `POST` | `/api/admin/runs/stop` | Stop only the requested active run after exact `STOP` confirmation |
| `GET` | `/api/admin/files?run_id=...` | JSON catalog for one integrity-verified published run; omitted `run_id` selects latest |
| `GET` | `/api/admin/files/{id}/view?run_id=...` | Read-only preview from the selected published run |
| `GET` | `/api/admin/files/{id}/download?run_id=...` | Download one allowlisted JSON file from the selected run |
| `GET` | `/api/admin/files/download.zip?run_id=...` | ZIP the selected run's allowlisted JSON files and manifest |
| `GET` | `/api/admin/log-files...`, `/api/admin/code...` | Existing global redacted log archive and allowlisted source browsing/download |
| `GET` | `/healthz` | Backend process health, without exposing runtime configuration |

Protected `/api/admin/*` endpoints require a verified administrator credential.
The Replit combined `/admin` screen uses the shared-password session cookie;
the API also retains Auth0 bearer and short-lived Vercel assertion verification
for supported deployments. The password login endpoint is same-origin only,
limits request size and failed attempts, and never returns or logs the password.
Set `GEOPULSE_ADMIN_PASSWORD_HASH` and
`GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` in Replit Secrets to use password login
in the combined dashboard. Authentication is required by default; an explicit
`GEOPULSE_ADMIN_AUTH_REQUIRED=0` disables it only for trusted local development.

Usage estimates are aggregated from artifacts belonging to one `run_id`.
`cost_status` and `cost_complete` indicate whether all call-producing stages
have a saved cost estimate; for example, map localization records token usage
but currently does not save its own cost estimate. News/Grok collection usage
also is not currently persisted as a run audit, so totals are explicitly marked
partial rather than presented as a complete invoice amount.

## Local development

Start both services in separate terminals:

```bash
GEOPULSE_BACKEND_API_ONLY=1 GEOPULSE_ADMIN_AUTH_REQUIRED=1 PORT=8000 \
  python admin_server.py
```

```bash
GEOPULSE_BACKEND_URL=http://127.0.0.1:8000 PORT=8080 \
  python admin_dashboard/server.py
```

For local Auth0 testing, set the same Auth0 variables on the backend and register
the dashboard's local callback URL and origin in Auth0.
For the combined Replit `/admin` dashboard, configure the password hash and
session secret in Replit Secrets instead. Use the hash generation instructions
in `vercel-admin-dashboard/README.md`; never paste the password itself into
project files or chat.
Do not use a real RunPod key for local mock tests.

## RunPod GPU model profile

The analysis backend can use a sequential single-RTX-4090 model profile. It
keeps vLLM and model weights on RunPod, uses an OpenAI-compatible local
inference endpoint, and preserves the existing artifact and admin API schemas.
See [`docs_gpu_optimization.md`](docs_gpu_optimization.md) for the model setup,
environment variables, calibration commands, and GPU validation checklist.
Replit tests use mocks only and do not download or run the model weights.

Run the regression tests from the repository root:

```bash
python -m unittest discover -s test -p 'test_admin*.py'
python -m unittest discover -s test -p 'test_admin_dashboard*.py'
```
