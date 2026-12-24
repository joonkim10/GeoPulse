import {
  AdminAuthError,
  getBearerToken,
  publicAuthConfig,
  verifyAdminToken,
} from "./auth.js";
import {
  getRunPodConnectionConfig,
  getRunPodControlStatus,
  performRunPodAction,
  RunPodError,
} from "./runpod.js";

const MAX_REQUEST_BYTES = 50 * 1024 * 1024;
const MAX_RUNPOD_ACTION_BYTES = 4096;
const PROXY_TIMEOUT_MS = 15_000;
const FORWARDED_RESPONSE_HEADERS = [
  "cache-control",
  "content-disposition",
  "content-type",
  "www-authenticate",
  "x-content-type-options",
  "accept-ranges",
  "content-range",
];
const ALLOWED_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE"]);

function sendJson(res, status, payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  res.setHeader("Cache-Control", "no-store");
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("Content-Length", String(body.length));
  res.end(body);
}

async function readRequestBody(req, limit) {
  if (Object.hasOwn(req, "body") && req.body !== undefined) {
    let parsedBody;
    if (Buffer.isBuffer(req.body) || req.body instanceof Uint8Array) {
      parsedBody = Buffer.from(req.body);
    } else if (typeof req.body === "string") {
      parsedBody = Buffer.from(req.body, "utf8");
    } else {
      parsedBody = Buffer.from(JSON.stringify(req.body), "utf8");
    }
    if (parsedBody.length > limit) {
      const error = new Error("Request body is too large.");
      error.status = 413;
      throw error;
    }
    return parsedBody;
  }
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    const buffer = Buffer.from(chunk);
    total += buffer.length;
    if (total > limit) {
      const error = new Error("Request body is too large.");
      error.status = 413;
      throw error;
    }
    chunks.push(buffer);
  }
  return Buffer.concat(chunks);
}

function parseRequestUrl(req) {
  const rawUrl = typeof req.url === "string" ? req.url : "";
  const rawPath = rawUrl.split("?", 1)[0];
  if (
    !rawPath.startsWith("/api/admin/")
    || rawPath.includes("\\")
    || /%2f|%5c/i.test(rawPath)
  ) {
    return null;
  }
  const segments = rawPath.split("/");
  try {
    if (segments.some((segment) => {
      const decoded = decodeURIComponent(segment);
      return decoded === "." || decoded === ".." || decoded.includes("\\");
    })) {
      return null;
    }
    return new URL(rawUrl, "https://vercel.invalid");
  } catch {
    return null;
  }
}

function requestIsSameOrigin(req) {
  const origin = req.headers?.origin;
  const host = req.headers?.host;
  if (typeof origin !== "string" || typeof host !== "string") return false;
  try {
    const parsed = new URL(origin);
    const requestHost = host.split(",")[0].trim();
    const forwardedProto = String(req.headers?.["x-forwarded-proto"] || "")
      .split(",")[0]
      .trim()
      .toLowerCase();
    return (
      ["http:", "https:"].includes(parsed.protocol)
      && parsed.host.toLowerCase() === requestHost.toLowerCase()
      && (forwardedProto !== "https" || parsed.protocol === "https:")
      && !parsed.username
      && !parsed.password
      && !parsed.search
      && !parsed.hash
    );
  } catch {
    return false;
  }
}

function getBackendBase(env) {
  const value = (env.GEOPULSE_BACKEND_URL || "").trim();
  if (!value) return null;
  let base;
  try {
    base = new URL(value);
  } catch {
    return null;
  }
  const localHttp = ["localhost", "127.0.0.1", "[::1]"].includes(base.hostname);
  if (
    !["https:", ...(localHttp ? ["http:"] : [])].includes(base.protocol)
    || !base.hostname
    || base.username
    || base.password
    || base.search
    || base.hash
  ) {
    return null;
  }
  return base;
}

function backendTarget(base, requestUrl) {
  const prefix = base.pathname.replace(/\/+$/, "");
  const pathAndQuery = requestUrl.pathname + requestUrl.search;
  return new URL(`${prefix}${pathAndQuery}`, base.origin);
}

async function streamResponse(res, upstream) {
  res.statusCode = upstream.status;
  for (const name of FORWARDED_RESPONSE_HEADERS) {
    const value = upstream.headers.get(name);
    if (value) res.setHeader(name, value);
  }
  res.setHeader("Cache-Control", upstream.headers.get("cache-control") || "no-store");
  res.setHeader("X-Content-Type-Options", "nosniff");
  if (!upstream.body) {
    res.end();
    return;
  }
  try {
    for await (const chunk of upstream.body) {
      if (res.destroyed) return;
      if (!res.write(Buffer.from(chunk))) {
        await new Promise((resolve, reject) => {
          res.once("drain", resolve);
          res.once("error", reject);
        });
      }
    }
    res.end();
  } catch {
    if (!res.destroyed && !res.headersSent) {
      sendJson(res, 502, { error: "GeoPulse backend response could not be transferred." });
    } else if (!res.destroyed) {
      res.destroy();
    }
  }
}

async function proxyBackend(req, res, requestUrl, { env, fetchImpl, body }) {
  const base = getBackendBase(env);
  if (!base) {
    sendJson(res, 503, { error: "GeoPulse backend is not configured." });
    return;
  }
  const headers = new Headers({
    Accept: req.headers?.accept || "application/json",
  });
  const authorization = req.headers?.authorization;
  if (typeof authorization === "string") headers.set("Authorization", authorization);
  const contentType = req.headers?.["content-type"];
  if (typeof contentType === "string") headers.set("Content-Type", contentType);
  const range = req.headers?.range;
  if (typeof range === "string") headers.set("Range", range);
  if (["POST", "PUT", "PATCH", "DELETE"].includes(req.method)) {
    // Vercel verifies the browser's origin first; the backend compares this
    // same-origin marker to its own Host header.
    headers.set("Origin", base.origin);
  }

  let upstream;
  try {
    upstream = await fetchImpl(backendTarget(base, requestUrl), {
      method: req.method,
      headers,
      ...(body.length ? { body } : {}),
      signal: AbortSignal.timeout(PROXY_TIMEOUT_MS),
      redirect: "manual",
    });
  } catch {
    sendJson(res, 502, { error: "GeoPulse backend is temporarily unavailable." });
    return;
  }
  if ([301, 302, 303, 307, 308].includes(upstream.status)) {
    try { await upstream.body?.cancel(); } catch {}
    sendJson(res, 502, { error: "GeoPulse backend returned an unsupported redirect." });
    return;
  }
  await streamResponse(res, upstream);
}

async function requireAdmin(req, { env, fetchImpl, tokenVerifier }) {
  const token = getBearerToken(req.headers?.authorization);
  if (!token) throw new AdminAuthError("Sign in to access the administrator.");
  const claims = await tokenVerifier(token, { env, fetchImpl });
  return { token, claims };
}

export async function handleAdminRequest(req, res, options = {}) {
  const env = options.env || process.env;
  const fetchImpl = options.fetchImpl || fetch;
  const tokenVerifier = options.tokenVerifier || verifyAdminToken;
  const requestUrl = parseRequestUrl(req);
  if (!requestUrl) {
    sendJson(res, 404, { error: "Not found." });
    return;
  }
  const method = String(req.method || "GET").toUpperCase();
  const route = requestUrl.pathname;

  if (!ALLOWED_METHODS.has(method)) {
    res.setHeader("Allow", [...ALLOWED_METHODS].join(", "));
    sendJson(res, 405, { error: "Method not allowed." });
    return;
  }
  if (route === "/api/admin/auth/config" && method === "GET") {
    try {
      sendJson(res, 200, publicAuthConfig(env));
    } catch (error) {
      sendJson(
        res,
        error instanceof AdminAuthError ? error.status : 503,
        { error: error instanceof AdminAuthError ? error.message : "Admin authentication is not configured." },
      );
    }
    return;
  }

  let session;
  try {
    session = await requireAdmin(req, { env, fetchImpl, tokenVerifier });
  } catch (error) {
    sendJson(
      res,
      error instanceof AdminAuthError ? error.status : 401,
      { error: error instanceof AdminAuthError ? error.message : "Sign in to access the administrator." },
    );
    return;
  }

  if (route === "/api/admin/auth/session" && method === "GET") {
    sendJson(res, 200, { authenticated: true });
    return;
  }
  if (route === "/api/admin/runpod/config" && method === "GET") {
    sendJson(res, 200, getRunPodConnectionConfig(env));
    return;
  }
  if (route === "/api/admin/runpod/status" && method === "GET") {
    const status = await getRunPodControlStatus({
      env,
      fetchImpl,
      token: session.token,
    });
    sendJson(res, 200, status);
    return;
  }
  const runpodAction = route.match(/^\/api\/admin\/runpod\/(start|stop|restart)$/);
  if (runpodAction && method === "POST") {
    if (!requestIsSameOrigin(req)) {
      sendJson(res, 403, { error: "Request must come from this dashboard." });
      return;
    }
    if (!String(req.headers?.["content-type"] || "").toLowerCase().startsWith("application/json")) {
      sendJson(res, 415, { error: "Expected application/json." });
      return;
    }
    let body;
    try {
      body = await readRequestBody(req, MAX_RUNPOD_ACTION_BYTES);
    } catch (error) {
      sendJson(res, error.status || 400, { error: error.message || "Invalid RunPod action request." });
      return;
    }
    let payload;
    try {
      payload = JSON.parse(body.toString("utf8"));
    } catch {
      sendJson(res, 400, { error: "Invalid RunPod action request." });
      return;
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      sendJson(res, 400, { error: "Invalid RunPod action request." });
      return;
    }
    const action = runpodAction[1];
    if (action !== "start" && payload.confirmation !== "STOP") {
      sendJson(res, 400, {
        error: "Type STOP exactly to confirm stopping or restarting the Pod.",
      });
      return;
    }
    try {
      const result = await performRunPodAction(action, { env, fetchImpl });
      sendJson(res, 202, result);
    } catch (error) {
      sendJson(
        res,
        error instanceof RunPodError ? error.status : 502,
        { error: error instanceof RunPodError ? error.message : "RunPod request failed." },
      );
    }
    return;
  }

  let body = Buffer.alloc(0);
  if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
    if (!requestIsSameOrigin(req)) {
      sendJson(res, 403, { error: "Request must come from this dashboard." });
      return;
    }
    if (method !== "DELETE"
      && !String(req.headers?.["content-type"] || "").toLowerCase().startsWith("application/json")) {
      sendJson(res, 415, { error: "Expected application/json." });
      return;
    }
    try {
      body = await readRequestBody(req, MAX_REQUEST_BYTES);
    } catch (error) {
      sendJson(res, error.status || 400, { error: error.message || "Invalid request body." });
      return;
    }
  }
  await proxyBackend(req, res, requestUrl, { env, fetchImpl, body });
}
