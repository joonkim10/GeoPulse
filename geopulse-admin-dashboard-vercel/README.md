# GeoPulse Admin Dashboard for Vercel

This folder is a standalone Vercel project. Its `public/` directory contains a
copy of the administrator HTML, CSS, and JavaScript; Node.js Functions and their
shared server-only code stay outside that public directory. It does
not import the GeoPulse pipeline, read the source project's files or data, or
require Python on Vercel.

The browser talks only to same-origin `/api/admin/*` endpoints. Vercel Functions
verify the shared administrator password, then use an HttpOnly, Secure,
SameSite=Strict session cookie and short-lived signed assertions for backend
requests. This Vercel dashboard does not require Auth0. The Python-hosted
dashboard may continue using Auth0 independently. RunPod credentials are never
sent to the browser or GeoPulse backend.

## Deploy

1. Unzip this package and open the extracted `vercel-admin-dashboard` folder.
2. Create a Vercel project from this folder, or run `npx vercel` from this
   directory to link and deploy it.
3. Add the environment variables below in Vercel Project Settings → Environment
   Variables. Put the password hash only in Vercel and set the same session
   signing secret in Vercel and the GeoPulse backend. Add the backend's public
   HTTPS base URL to `GEOPULSE_BACKEND_URL`.
4. Deploy with `npx vercel --prod` from this folder.

Do not place any secret in a `NEXT_PUBLIC_*` or other browser-exposed variable.

## Environment variables

Required on Vercel:

| Variable | Purpose |
| --- | --- |
| `GEOPULSE_BACKEND_URL` | HTTPS base URL of the GeoPulse analysis backend |
| `GEOPULSE_ADMIN_PASSWORD_HASH` | scrypt hash for the shared administrator password |
| `GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` | 32-byte-or-longer signing secret; use the same value on Vercel and the backend |

`GEOPULSE_ADMIN_PASSWORD_HASH` is needed only on Vercel. The backend needs
`GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` to verify short-lived requests from the
Vercel gateway; it never receives the password or its hash. Auth0 environment
variables are not required by this Vercel dashboard.

### Configure the shared password

Generate a hash locally from a password of at least 20 characters. This command
does not put the password in shell history:

```bash
read -s -p "Admin password: " ADMIN_PASSWORD
printf '\n'
printf '%s' "$ADMIN_PASSWORD" | node scripts/hash-admin-password.mjs
unset ADMIN_PASSWORD
```

Copy only the resulting `scrypt$...` hash into Vercel's
`GEOPULSE_ADMIN_PASSWORD_HASH` secret setting. Generate a random session secret,
then store the same value in Vercel and the GeoPulse backend as
`GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET`. Do not commit either value. Rotating
that session secret invalidates existing password sessions. Password sessions
expire after eight hours; failed logins are rate-limited per running function
instance, so use a long, unique password and configure account-level rate
limiting where available.

Generate the session secret locally with:

```bash
openssl rand -base64 48
```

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

- `GET /api/admin/auth/config` reports whether password authentication is
  configured; it does not expose the password hash or signing secret.
- `GET /api/admin/auth/session` accepts only a valid shared-password session
  cookie. Auth0 bearer tokens do not log in to this Vercel dashboard.
- Password login is verified by Vercel using scrypt. The browser receives only
  an HttpOnly cookie; Vercel signs a separate 60-second assertion for backend
  requests. The backend verifies that assertion using the shared session
  secret. The original password and its hash never go to the backend.
- The backend continues to validate its existing Auth0 flow for the Python-hosted
  dashboard. Vercel requests use the signed assertion and cannot bypass backend
  authorization checks.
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
