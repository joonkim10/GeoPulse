import assert from "node:assert/strict";
import { createHmac, scryptSync } from "node:crypto";
import test from "node:test";

import { handleAdminRequest } from "../lib/handler.js";
import adminApi from "../api/admin-entry.js";
import { getRunPodControlStatus } from "../lib/runpod.js";
import {
  createBackendAdminAssertion,
  createPasswordSessionCookie,
} from "../lib/password-auth.js";

const sharedPassword = "test-only-shared-admin-password";
const passwordSecret = "test-only-session-secret-that-is-32-bytes-minimum";
const passwordSalt = Buffer.from("admin-test-salt!");
const passwordHash = scryptSync(sharedPassword, passwordSalt, 64, {
  N: 32_768,
  r: 8,
  p: 1,
  maxmem: 64 * 1024 * 1024,
}).toString("base64url");
const passwordEnv = {
  GEOPULSE_ADMIN_PASSWORD_HASH: `scrypt$32768$8$1$${passwordSalt.toString("base64url")}$${passwordHash}$v1`,
  GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET: passwordSecret,
};

function request(url, {
  method = "GET",
  headers = {},
  body = "",
} = {}) {
  return {
    url,
    method,
    headers,
    async *[Symbol.asyncIterator]() {
      if (body) yield Buffer.from(body);
    },
  };
}

function response() {
  return {
    headers: {},
    statusCode: 200,
    body: Buffer.alloc(0),
    setHeader(name, value) { this.headers[name.toLowerCase()] = value; },
    write(chunk) { this.body = Buffer.concat([this.body, Buffer.from(chunk)]); return true; },
    end(chunk = Buffer.alloc(0)) { this.body = Buffer.concat([this.body, Buffer.from(chunk)]); this.ended = true; },
    get headersSent() { return this.ended === true; },
    once() { return this; },
    get destroyed() { return false; },
  };
}

function jsonBody(res) {
  return JSON.parse(res.body.toString("utf8"));
}

const sessionCookie = () => `geopulse_admin_session=${createPasswordSessionCookie(passwordEnv)}`;

test("Vercel entry point forwards original URL and keeps admin routes protected", async () => {
  const previous = Object.fromEntries(Object.keys(passwordEnv).map((key) => [key, process.env[key]]));
  Object.assign(process.env, passwordEnv);
  try {
    const configReq = request("/api/admin/auth/config?from=test");
    const configRes = response();
    await adminApi(configReq, configRes);
    assert.equal(configReq.url, "/api/admin/auth/config?from=test");
    assert.equal(configRes.statusCode, 200);
    assert.deepEqual(jsonBody(configRes), { required: true, password_enabled: true });

    const protectedRes = response();
    await adminApi(request("/api/admin/runpod/config"), protectedRes);
    assert.equal(protectedRes.statusCode, 401);

    const badPathRes = response();
    await adminApi(request("/api/admin/%2e%2e/auth/config"), badPathRes);
    assert.equal(badPathRes.statusCode, 404);
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
});

test("password-only config works with the backend offline and omits secrets", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/auth/config"),
    res,
    { env: passwordEnv, fetchImpl: async () => { throw new Error("must not call network"); } },
  );
  assert.equal(res.statusCode, 200);
  assert.equal(jsonBody(res).required, true);
  assert.deepEqual(jsonBody(res), { required: true, password_enabled: true });
  assert.equal(JSON.stringify(jsonBody(res)).includes("RUNPOD_API_KEY"), false);
});

test("Auth0 settings alone cannot enable Vercel dashboard access", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/auth/config"),
    res,
    {
      env: {
        AUTH0_ISSUER_URL: "https://unused.example/",
        GEOPULSE_ADMIN_AUDIENCE: "https://unused.example/admin",
        GEOPULSE_ADMIN_CLIENT_ID: "unused-client",
        GEOPULSE_ADMIN_SUBJECTS: "auth0|unused",
      },
    },
  );
  assert.equal(res.statusCode, 503);
  assert.equal(jsonBody(res).password_enabled, undefined);
});

test("protected routes reject missing cookies and Auth0 bearer tokens", async () => {
  const res = response();
  await handleAdminRequest(request("/api/admin/runpod/config", {
    headers: { authorization: "Bearer legacy-auth0-token" },
  }), res, {
    env: { ...passwordEnv, RUNPOD_API_KEY: "private-test-key" },
  });
  assert.equal(res.statusCode, 401);
});

test("RunPod config returns only presence flags after authentication", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/runpod/config", {
      headers: { cookie: sessionCookie() },
    }),
    res,
    {
      env: { ...passwordEnv, RUNPOD_API_KEY: "private-test-key", RUNPOD_POD_ID: "pod-test-123" },
    },
  );
  const payload = jsonBody(res);
  assert.equal(payload.configured, true);
  assert.equal(payload.api_key_configured, true);
  assert.equal(payload.pod_id_configured, true);
  assert.equal(payload.auth_configured, true);
  assert.equal(JSON.stringify(payload).includes("private-test-key"), false);
  assert.equal(JSON.stringify(payload).includes("pod-test-123"), false);
});

test("RunPod status checks the Pod and backend without returning credentials", async () => {
  const status = await getRunPodControlStatus({
    env: {
      ...passwordEnv,
      RUNPOD_API_KEY: "private-test-key",
      RUNPOD_POD_ID: "pod-test-123",
      GEOPULSE_BACKEND_URL: "https://backend.example.test",
    },
    backendAssertion: createBackendAdminAssertion(passwordEnv),
    fetchImpl: async (url, options) => {
      if (String(url) === "https://rest.runpod.io/v1/pods/pod-test-123") {
        assert.equal(options.headers.Authorization, "Bearer private-test-key");
        return new Response(JSON.stringify({
          id: "pod-test-123",
          name: "GeoPulse",
          desiredStatus: "RUNNING",
          gpuCount: 1,
          runtime: {
            uptimeInSeconds: 731,
            gpus: [{ gpuType: "NVIDIA A100" }],
          },
        }), { status: 200 });
      }
      if (String(url) === "https://backend.example.test/healthz") {
        return new Response(JSON.stringify({ status: "ok", service: "geopulse-backend" }), {
          status: 200,
        });
      }
      if (String(url) === "https://backend.example.test/api/admin/state") {
        assert.ok(options.headers["X-GeoPulse-Admin-Session"]);
        return new Response(JSON.stringify({ run: { status: "idle" } }), { status: 200 });
      }
      throw new Error("unexpected mock request");
    },
  });
  assert.equal(status.api_status, "connected");
  assert.equal(status.pod.gpu_names[0], "NVIDIA A100");
  assert.equal(status.pod.uptime_seconds, 731);
  assert.equal(status.backend.healthy, true);
  assert.equal(status.pipeline_active, false);
  assert.equal(JSON.stringify(status).includes("private-test-key"), false);
});

test("proxy forwards same-origin authenticated API calls to the configured backend", async () => {
  let seenUrl;
  let seenOptions;
  const res = response();
  await handleAdminRequest(
    request("/api/admin/state?detail=1", {
      headers: { cookie: sessionCookie() },
    }),
    res,
    {
      env: { ...passwordEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test/base" },
      fetchImpl: async (url, options) => {
        seenUrl = String(url);
        seenOptions = options;
        return new Response(JSON.stringify({ run: { status: "idle" } }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      },
    },
  );
  assert.equal(seenUrl, "https://backend.example.test/base/api/admin/state?detail=1");
  assert.ok(seenOptions.headers.get("x-geopulse-admin-session"));
  assert.deepEqual(jsonBody(res), { run: { status: "idle" } });
});

test("write proxy requires same-origin and sends backend-matching Origin", async () => {
  const headers = {
    cookie: sessionCookie(),
    origin: "https://dashboard.example.test",
    host: "dashboard.example.test",
    "x-forwarded-proto": "https",
    "content-type": "application/json",
  };
  let seenOptions;
  const res = response();
  await handleAdminRequest(
    request("/api/admin/runs", {
      method: "POST",
      headers,
      body: JSON.stringify({ confirmed: true }),
    }),
    res,
    {
      env: { ...passwordEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test" },
      fetchImpl: async (_url, options) => {
        seenOptions = options;
        return new Response(JSON.stringify({ accepted: true }), { status: 202 });
      },
    },
  );
  assert.equal(res.statusCode, 202);
  assert.equal(seenOptions.headers.get("origin"), "https://backend.example.test");

  const blocked = response();
  await handleAdminRequest(
    request("/api/admin/runs", {
      method: "POST",
      headers: { ...headers, origin: "https://attacker.example" },
      body: "{}",
    }),
    blocked,
    {
      env: { ...passwordEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test" },
      fetchImpl: async () => { throw new Error("must not call backend"); },
    },
  );
  assert.equal(blocked.statusCode, 403);
});

test("RunPod stop requires exact STOP and calls only the Pod stop route", async () => {
  const env = {
    ...passwordEnv,
    RUNPOD_API_KEY: "private-test-key",
    RUNPOD_POD_ID: "pod-test-123",
  };
  const headers = {
    cookie: sessionCookie(),
    origin: "https://dashboard.example.test",
    host: "dashboard.example.test",
    "x-forwarded-proto": "https",
    "content-type": "application/json",
  };
  let callCount = 0;
  const fetchImpl = async (url, options) => {
    callCount += 1;
    assert.equal(String(url), "https://rest.runpod.io/v1/pods/pod-test-123/stop");
    assert.equal(options.method, "POST");
    assert.equal(options.headers.Authorization, "Bearer private-test-key");
    return new Response(JSON.stringify({ id: "pod-test-123", desiredStatus: "STOPPED" }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  const blocked = response();
  await handleAdminRequest(
    request("/api/admin/runpod/stop", {
      method: "POST",
      headers,
      body: JSON.stringify({ confirmation: "stop" }),
    }),
    blocked,
    { env, fetchImpl },
  );
  assert.equal(blocked.statusCode, 400);
  assert.equal(callCount, 0);

  const accepted = response();
  await handleAdminRequest(
    request("/api/admin/runpod/stop", {
      method: "POST",
      headers,
      body: JSON.stringify({ confirmation: "STOP" }),
    }),
    accepted,
    { env, fetchImpl },
  );
  assert.equal(accepted.statusCode, 202);
  assert.equal(jsonBody(accepted).action, "stop");
  assert.equal(callCount, 1);
  assert.equal(accepted.body.toString("utf8").includes("private-test-key"), false);
});

test("password-only configuration exposes no password hash or signing secret", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/auth/config"),
    res,
    { env: passwordEnv },
  );
  assert.equal(res.statusCode, 200);
  assert.deepEqual(jsonBody(res), {
    required: true,
    password_enabled: true,
  });
  assert.equal(res.body.toString("utf8").includes(passwordSecret), false);
  assert.equal(res.body.toString("utf8").includes(passwordHash), false);
});

test("password login issues an HttpOnly secure cookie and authenticates the session", async () => {
  const headers = {
    origin: "https://dashboard.example.test",
    host: "dashboard.example.test",
    "x-forwarded-proto": "https",
    "x-forwarded-for": "192.0.2.10",
    "content-type": "application/json",
  };
  const login = response();
  await handleAdminRequest(
    request("/api/admin/auth/password/login", {
      method: "POST",
      headers,
      body: JSON.stringify({ password: sharedPassword }),
    }),
    login,
    { env: passwordEnv },
  );
  assert.equal(login.statusCode, 200);
  assert.match(login.headers["set-cookie"], /HttpOnly/);
  assert.match(login.headers["set-cookie"], /Secure/);
  assert.match(login.headers["set-cookie"], /SameSite=Strict/);
  assert.equal(login.body.toString("utf8").includes(passwordSecret), false);
  assert.equal(login.body.toString("utf8").includes(sharedPassword), false);

  const cookie = login.headers["set-cookie"].split(";", 1)[0];
  const session = response();
  await handleAdminRequest(
    request("/api/admin/auth/session", {
      headers: { cookie },
    }),
    session,
    { env: passwordEnv },
  );
  assert.deepEqual(jsonBody(session), {
    authenticated: true,
    auth_method: "password",
  });
});

test("password login applies a per-instance failed-attempt limit", async () => {
  const headers = {
    origin: "https://dashboard.example.test",
    host: "dashboard.example.test",
    "x-forwarded-proto": "https",
    "x-forwarded-for": "192.0.2.77",
    "content-type": "application/json",
  };
  let lastResponse;
  for (let attempt = 0; attempt < 5; attempt += 1) {
    lastResponse = response();
    await handleAdminRequest(
      request("/api/admin/auth/password/login", {
        method: "POST",
        headers,
        body: JSON.stringify({ password: "incorrect test password" }),
      }),
      lastResponse,
      { env: passwordEnv },
    );
  }
  assert.equal(lastResponse.statusCode, 429);
  assert.ok(lastResponse.headers["retry-after"]);
});

test("password sessions proxy a short-lived signed assertion to the backend", async () => {
  const cookie = `geopulse_admin_session=${createPasswordSessionCookie(passwordEnv)}`;
  let upstreamHeaders;
  const res = response();
  await handleAdminRequest(
    request("/api/admin/state", { headers: { cookie } }),
    res,
    {
      env: { ...passwordEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test" },
      fetchImpl: async (_url, options) => {
        upstreamHeaders = options.headers;
        return new Response(JSON.stringify({ run: { status: "idle" } }), { status: 200 });
      },
    },
  );
  assert.equal(res.statusCode, 200);
  assert.equal(upstreamHeaders.get("authorization"), null);
  const assertion = upstreamHeaders.get("x-geopulse-admin-session");
  assert.ok(assertion);
  const [payloadPart, signature] = assertion.split(".");
  const expected = createHmac("sha256", passwordSecret)
    .update(`geopulse-backend-assertion-v1\n${payloadPart}`)
    .digest("base64url");
  assert.equal(signature, expected);
  assert.equal(JSON.parse(Buffer.from(payloadPart, "base64url").toString()).aud, "geopulse-admin-backend");
});

test("password login enforces same-origin and clears its cookie on logout", async () => {
  const blocked = response();
  await handleAdminRequest(
    request("/api/admin/auth/password/login", {
      method: "POST",
      headers: {
        origin: "https://attacker.example",
        host: "dashboard.example.test",
        "content-type": "application/json",
      },
      body: JSON.stringify({ password: sharedPassword }),
    }),
    blocked,
    { env: passwordEnv },
  );
  assert.equal(blocked.statusCode, 403);

  const logout = response();
  await handleAdminRequest(
    request("/api/admin/auth/password/logout", {
      method: "POST",
      headers: {
        origin: "https://dashboard.example.test",
        host: "dashboard.example.test",
        "x-forwarded-proto": "https",
        "content-type": "application/json",
      },
      body: "{}",
    }),
    logout,
    { env: passwordEnv },
  );
  assert.equal(logout.statusCode, 200);
  assert.match(logout.headers["set-cookie"], /Max-Age=0/);
});
