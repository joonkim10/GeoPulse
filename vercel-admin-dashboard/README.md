# GeoPulse Admin Dashboard for Vercel

This folder is a standalone Vercel project. Its `public/` directory contains a
copy of the administrator HTML, CSS, and JavaScript; Node.js Functions and their
shared server-only code stay outside that public directory. It does
not import the GeoPulse pipeline, read the source project's files or data, or
require Python on Vercel.

The browser talks only to same-origin `/api/admin/*` endpoints. Vercel Functions
validate Auth0 administrator tokens, proxy analysis requests to the backend,
and perform RunPod controls server-side. RunPod credentials are never sent to
the browser or GeoPulse backend. The backend still validates forwarded tokens
for its own data and pipeline endpoints.

## Deploy

1. Unzip this package and open the extracted `vercel-admin-dashboard` folder.
2. Create a Vercel project from this folder, or run `npx vercel` from this
   directory to link and deploy it.
3. Add the environment variables below in Vercel Project Settings → Environment
   Variables. Add the same Auth0 issuer, audience, client ID, and subject
   allowlist to the GeoPulse backend. Add the backend's public HTTPS base URL to
   `GEOPULSE_BACKEND_URL`.
4. In Auth0, add `https://<your-vercel-domain>/admin-auth/callback` to Allowed
   Callback URLs, `https://<your-vercel-domain>/` to Allowed Logout URLs and Web
   Origins, and grant the `geopulse:admin` permission to authorized admins.
5. Deploy with `npx vercel --prod` from this folder.

Preview deployments use their own Vercel hostname. Add that hostname to the
Auth0 callback, logout, and web-origin lists if you intend to sign in there.
Do not place any secret in a `NEXT_PUBLIC_*` or other browser-exposed variable.

## Environment variables

Required on Vercel:

| Variable | Purpose |
| --- | --- |
| `GEOPULSE_BACKEND_URL` | HTTPS base URL of the GeoPulse analysis backend |
| `AUTH0_ISSUER_URL` | Auth0 issuer URL, including the final `/` |
| `GEOPULSE_ADMIN_AUDIENCE` | HTTPS audience configured for the admin API |
| `GEOPULSE_ADMIN_CLIENT_ID` | Auth0 single-page application client ID |
| `GEOPULSE_ADMIN_SUBJECTS` | Comma-separated allowlist of admin `sub` claims |

Required only for RunPod controls:

| Variable | Purpose |
| --- | --- |
| `RUNPOD_API_KEY` | RunPod REST API key; only read by Vercel Functions |
| `RUNPOD_POD_ID` | ID of the existing Pod to manage |
| `RUNPOD_BACKEND_PORT` | Optional Pod proxy port; defaults to `8000` |
| `RUNPOD_BACKEND_URL` | Optional HTTPS health-check URL override |

The dashboard can display while the backend is offline. JSON, logs, source
downloads, pipeline controls, and run history need the backend to be online.
RunPod Start/Stop/Restart are handled by Vercel Functions and do not require the
backend to be online; Stop and Restart require typing `STOP`.

## API and security behavior

- `GET /api/admin/auth/config` exposes only the public Auth0 SPA configuration.
- `GET /api/admin/auth/session` verifies signature, issuer, audience, client,
  `geopulse:admin` permission, expiry, and the configured subject allowlist.
- Other admin requests require the same Auth0 validation. Data and pipeline
  requests are forwarded to `GEOPULSE_BACKEND_URL`; the backend validates the
  bearer token again.
- RunPod status calls the RunPod Pod GET endpoint and checks the backend
  `/healthz`; Pod actions use only Start, Stop, and Restart. No Terminate route
  exists. Provider response bodies and secret values are not returned.
- Mutating requests require a same-origin browser request. The API does not
  enable cross-origin access.

## Local checks

Node.js 20 or newer is required. The project has no npm dependencies.

```bash
npm test
```

Tests use generated local signing keys and mocked HTTP responses. They do not
call Auth0, RunPod, or the GeoPulse backend.

For local preview with the Vercel CLI, copy `.env.example` to `.env.local`,
replace each example with real values using a local secret manager, and run:

```bash
npx vercel dev
```

Never commit `.env.local`.
