import assert from "node:assert/strict";
import test from "node:test";

import { handleAdminRequest } from "../lib/handler.js";
import { getRunPodControlStatus } from "../lib/runpod.js";

const authEnv = {
  AUTH0_ISSUER_URL: "https://geopulse-test.auth0.com/",
  GEOPULSE_ADMIN_AUDIENCE: "https://api.example.test/admin",
  GEOPULSE_ADMIN_CLIENT_ID: "admin-client",
  GEOPULSE_ADMIN_SUBJECTS: "auth0|admin",
};
const claims = { sub: "auth0|admin" };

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

const tokenVerifier = async (token) => {
  if (token !== "signed-admin-token") {
    const error = new Error("Sign in to access the administrator.");
    error.status = 401;
    throw error;
  }
  return claims;
};

test("Auth0 config works with the backend offline and omits secrets", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/auth/config"),
    res,
    { env: authEnv, fetchImpl: async () => { throw new Error("must not call network"); } },
  );
  assert.equal(res.statusCode, 200);
  assert.equal(jsonBody(res).required, true);
  assert.equal(JSON.stringify(jsonBody(res)).includes("RUNPOD_API_KEY"), false);
});

test("protected admin routes reject missing tokens", async () => {
  const res = response();
  await handleAdminRequest(request("/api/admin/runpod/config"), res, {
    env: { ...authEnv, RUNPOD_API_KEY: "private-test-key" },
    tokenVerifier,
  });
  assert.equal(res.statusCode, 401);
});

test("RunPod config returns only presence flags after authentication", async () => {
  const res = response();
  await handleAdminRequest(
    request("/api/admin/runpod/config", {
      headers: { authorization: "Bearer signed-admin-token" },
    }),
    res,
    {
      env: { ...authEnv, RUNPOD_API_KEY: "private-test-key", RUNPOD_POD_ID: "pod-test-123" },
      tokenVerifier,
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
      ...authEnv,
      RUNPOD_API_KEY: "private-test-key",
      RUNPOD_POD_ID: "pod-test-123",
      GEOPULSE_BACKEND_URL: "https://backend.example.test",
    },
    token: "signed-admin-token",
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
        assert.equal(options.headers.Authorization, "Bearer signed-admin-token");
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
      headers: { authorization: "Bearer signed-admin-token" },
    }),
    res,
    {
      env: { ...authEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test/base" },
      tokenVerifier,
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
  assert.equal(seenOptions.headers.get("authorization"), "Bearer signed-admin-token");
  assert.deepEqual(jsonBody(res), { run: { status: "idle" } });
});

test("write proxy requires same-origin and sends backend-matching Origin", async () => {
  const headers = {
    authorization: "Bearer signed-admin-token",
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
      env: { ...authEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test" },
      tokenVerifier,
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
      env: { ...authEnv, GEOPULSE_BACKEND_URL: "https://backend.example.test" },
      tokenVerifier,
      fetchImpl: async () => { throw new Error("must not call backend"); },
    },
  );
  assert.equal(blocked.statusCode, 403);
});

test("RunPod stop requires exact STOP and calls only the Pod stop route", async () => {
  const env = {
    ...authEnv,
    RUNPOD_API_KEY: "private-test-key",
    RUNPOD_POD_ID: "pod-test-123",
  };
  const headers = {
    authorization: "Bearer signed-admin-token",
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
    { env, tokenVerifier, fetchImpl },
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
    { env, tokenVerifier, fetchImpl },
  );
  assert.equal(accepted.statusCode, 202);
  assert.equal(jsonBody(accepted).action, "stop");
  assert.equal(callCount, 1);
  assert.equal(accepted.body.toString("utf8").includes("private-test-key"), false);
});
