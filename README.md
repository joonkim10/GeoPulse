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
other existing pipeline secrets in RunPod's secret store. Do not place secret
values in the dashboard service.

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

Check out the repository or deploy `admin_dashboard/server.py` together with
the existing `web/` dashboard assets. Set:

| Variable | Required value |
| --- | --- |
| `PORT` | Public dashboard HTTP port, for example `8080` |
| `GEOPULSE_BACKEND_URL` | Backend HTTPS origin, such as `https://api.example.net` |
| `GEOPULSE_ADMIN_ASSETS_DIR` | Optional absolute path to the existing `web/` directory |

The default asset path is `web/` in the repository checkout. The dashboard
server only accepts a secure HTTPS backend URL, except for localhost development
targets. It forwards the browser's Auth0 bearer token to that configured backend
and does not store the token. Browser API requests remain same-origin, so the
backend does not need to enable cross-origin access.

Start the dashboard:

```bash
PORT=8080 GEOPULSE_BACKEND_URL=https://api.example.net \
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

## REST API

The dashboard preserves the existing `/api/admin/*` contract. Important
authenticated endpoints include:

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/admin/state` | Current run, analysis stages, API usage, estimated cost, and latest published run |
| `GET` | `/api/admin/usage` | Current run's stage-aggregated calls, tokens, cost estimate, and retries |
| `GET` | `/api/admin/runs/history?limit=50` | Recent terminal runs and their available per-run usage metrics |
| `GET` | `/api/admin/logs?limit=500` | Redacted live/current run log tail |
| `GET` | `/api/admin/feeds` | Available RSS feed selection |
| `POST` | `/api/admin/runs` | Start a run or checkpoint using the existing validated options |
| `POST` | `/api/admin/runs/stop` | Stop only the requested active run after exact `STOP` confirmation |
| `GET` | `/api/admin/files...`, `/api/admin/log-files...`, `/api/admin/code...` | Existing JSON, log, and allowlisted source browsing/download features |
| `GET` | `/healthz` | Backend process health, without exposing runtime configuration |

All `/api/admin/*` endpoints except the public OAuth configuration endpoint
require a valid administrator bearer token. Protected APIs also fail closed if
Auth0 is not fully configured.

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

Run the regression tests from the repository root:

```bash
python -m unittest discover -s test -p 'test_admin*.py'
python -m unittest discover -s test -p 'test_admin_dashboard*.py'
```
