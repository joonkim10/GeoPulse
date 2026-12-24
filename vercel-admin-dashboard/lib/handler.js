import {
  AdminAuthError,
  getBearerToken,
  publicAuthConfig,
  verifyAdminToken,
} from "./auth.js";
import {
  PasswordAuthError,
  createBackendAdminAssertion,
  createPasswordSessionCookie,
  getPasswordAuthConfig,
  passwordCookieHeader,
  verifyAdminPassword,
  verifyDashboardCookie,
} from "./password-auth.js";
import {
  getRunPodConnectionConfig,
  getRunPodControlStatus,
  performRunPodAction,
  RunPodError,
} from "./runpod.js";

const MAX_REQUEST_BYTES = 50 * 1024 * 1024;
const MAX_RUNPOD_ACTION_BYTES = 4096;
const MAX_PASSWORD_LOGIN_BYTES = 4096;
const PROXY_TIMEOUT_MS = 15_000;
const PASSWORD_LOGIN_WINDOW_MS = 15 * 60 * 1000;
const PASSWORD_LOGIN_ATTEMPT_LIMIT = 5;
const passwordLoginAttempts = new Map();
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

async function proxyBackend(req, res, requestUrl, { env, fetchImpl, body, session }) {
  const base = getBackendBase(env);
  if (!base) {
    sendJson(res, 503, { error: "GeoPulse backend is not configured." });
    return;
  }
  const headers = new Headers({
    Accept: req.headers?.accept || "application/json",
  });
  if (session.method === "auth0") {
    headers.set("Authorization", `Bearer ${session.token}`);
  } else {
    headers.set("X-GeoPulse-Admin-Session", createBackendAdminAssertion(env));
  }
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
  if (token) {
    const claims = await tokenVerifier(token, { env, fetchImpl });
    return { method: "auth0", token, claims };
  }
  try {
    const claims = verifyDashboardCookie(req, env);
    if (claims) return { method: "password", claims };
  } catch (error) {
    if (error instanceof PasswordAuthError) {
      throw new AdminAuthError(error.message, error.status);
    }
    throw error;
  }
  throw new AdminAuthError("Sign in to access the administrator.");
}

function hasAuth0Config(env) {
  return [
    "AUTH0_ISSUER_URL",
    "GEOPULSE_ADMIN_AUDIENCE",
    "GEOPULSE_ADMIN_CLIENT_ID",
    "GEOPULSE_ADMIN_SUBJECTS",
  ].some((key) => (env[key] || "").trim());
}

function publicLoginConfig(env) {
  let auth0 = null;
  let auth0Error = null;
  if (hasAuth0Config(env)) {
    try {
      auth0 = publicAuthConfig(env);
    } catch (error) {
      auth0Error = error;
    }
  }
  let password = null;
  let passwordError = null;
  try {
    password = getPasswordAuthConfig(env);
  } catch (error) {
    passwordError = error;
  }
  if (!password && !auth0) {
    throw passwordError || auth0Error
      || new AdminAuthError("Admin authentication is not configured.", 503);
  }
  return {
    required: true,
    auth0_enabled: Boolean(auth0),
    password_enabled: Boolean(password),
    ...(auth0 || {}),
  };
}

function passwordLoginKey(req) {
  const forwarded = req.headers?.["x-forwarded-for"];
  const candidate = typeof forwarded === "string"
    ? forwarded.split(",")[0].trim()
    : req.socket?.remoteAddress || "unknown";
  return candidate.slice(0, 96) || "unknown";
}

function checkPasswordLoginLimit(req, now = Date.now()) {
  for (const [key, state] of passwordLoginAttempts) {
    if (state.resetAt <= now) passwordLoginAttempts.delete(key);
  }
  const state = passwordLoginAttempts.get(passwordLoginKey(req));
  if (state && state.resetAt > now && state.count >= PASSWORD_LOGIN_ATTEMPT_LIMIT) {
    return Math.max(1, Math.ceil((state.resetAt - now) / 1000));
  }
  return 0;
}

function recordPasswordLoginFailure(req, now = Date.now()) {
  const key = passwordLoginKey(req);
  let state = passwordLoginAttempts.get(key);
  if (!state || state.resetAt <= now) {
    if (passwordLoginAttempts.size >= 2048) {
      const oldestKey = passwordLoginAttempts.keys().next().value;
      if (oldestKey !== undefined) passwordLoginAttempts.delete(oldestKey);
    }
    state = { count: 0, resetAt: now + PASSWORD_LOGIN_WINDOW_MS };
  }
  state.count += 1;
  passwordLoginAttempts.set(key, state);
  return state.count >= PASSWORD_LOGIN_ATTEMPT_LIMIT
    ? Math.max(1, Math.ceil((state.resetAt - now) / 1000))
    : 0;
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
      sendJson(res, 200, publicLoginConfig(env));
    } catch (error) {
      sendJson(
        res,
        error instanceof AdminAuthError || error instanceof PasswordAuthError
          ? error.status
          : 503,
        {
          error: error instanceof AdminAuthError || error instanceof PasswordAuthError
            ? error.message
            : "Admin authentication is not configured.",
        },
      );
    }
    return;
  }

  const passwordLoginRoute = "/api/admin/auth/password/login";
  const passwordLogoutRoute = "/api/admin/auth/password/logout";
  if (route === passwordLoginRoute || route === passwordLogoutRoute) {
    if (method !== "POST") {
      res.setHeader("Allow", "POST");
      sendJson(res, 405, { error: "Method not allowed." });
      return;
    }
    if (!requestIsSameOrigin(req)) {
      sendJson(res, 403, { error: "Request must come from this dashboard." });
      return;
    }
    if (!String(req.headers?.["content-type"] || "").toLowerCase().startsWith("application/json")) {
      sendJson(res, 415, { error: "Expected application/json." });
      return;
    }
    if (route === passwordLogoutRoute) {
      const forwardedProto = String(req.headers?.["x-forwarded-proto"] || "")
        .split(",")[0]
        .trim()
        .toLowerCase();
      res.setHeader("Set-Cookie", passwordCookieHeader("", {
        secure: env.NODE_ENV === "production" || forwardedProto === "https",
        clear: true,
      }));
      sendJson(res, 200, { authenticated: false });
      return;
    }
    const retryAfter = checkPasswordLoginLimit(req);
    if (retryAfter) {
      res.setHeader("Retry-After", String(retryAfter));
      sendJson(res, 429, { error: "Too many password attempts. Try again later." });
      return;
    }
    let body;
    try {
      body = await readRequestBody(req, MAX_PASSWORD_LOGIN_BYTES);
    } catch (error) {
      sendJson(res, error.status || 400, { error: error.message || "Invalid login request." });
      return;
    }
    let payload;
    try {
      payload = JSON.parse(body.toString("utf8"));
    } catch {
      sendJson(res, 400, { error: "Invalid login request." });
      return;
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      sendJson(res, 400, { error: "Invalid login request." });
      return;
    }
    try {
      if (!await verifyAdminPassword(payload.password, env)) {
        const blockedFor = recordPasswordLoginFailure(req);
        if (blockedFor) {
          res.setHeader("Retry-After", String(blockedFor));
          sendJson(res, 429, { error: "Too many password attempts. Try again later." });
        } else {
          sendJson(res, 401, { error: "Incorrect administrator password." });
        }
        return;
      }
      passwordLoginAttempts.delete(passwordLoginKey(req));
      const forwardedProto = String(req.headers?.["x-forwarded-proto"] || "")
        .split(",")[0]
        .trim()
        .toLowerCase();
      res.setHeader("Set-Cookie", passwordCookieHeader(
        createPasswordSessionCookie(env),
        { secure: env.NODE_ENV === "production" || forwardedProto === "https" },
      ));
      sendJson(res, 200, { authenticated: true, auth_method: "password" });
    } catch (error) {
      sendJson(
        res,
        error instanceof PasswordAuthError ? error.status : 503,
        {
          error: error instanceof PasswordAuthError
            ? error.message
            : "Password authentication is not configured.",
        },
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
    sendJson(res, 200, { authenticated: true, auth_method: session.method });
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
      backendAssertion: session.method === "password"
        ? createBackendAdminAssertion(env)
        : null,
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
  await proxyBackend(req, res, requestUrl, { env, fetchImpl, body, session });
}
