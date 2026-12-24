import { createPublicKey, verify as verifySignature } from "node:crypto";

const ADMIN_SCOPE = "geopulse:admin";
const MAX_TOKEN_LENGTH = 16_384;
const JWKS_MAX_BYTES = 256 * 1024;
const JWKS_TTL_MS = 5 * 60 * 1000;
const jwksCache = new Map();

export class AdminAuthError extends Error {
  constructor(message, status = 401) {
    super(message);
    this.name = "AdminAuthError";
    this.status = status;
  }
}

function validateHttpsUrl(value, { root = false } = {}) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    throw new AdminAuthError("Admin authentication is not configured.", 503);
  }
  if (
    parsed.protocol !== "https:"
    || !parsed.hostname
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
    || (root && !["", "/"].includes(parsed.pathname))
  ) {
    throw new AdminAuthError("Admin authentication is not configured.", 503);
  }
  return parsed;
}

export function getAuthConfig(env = process.env) {
  const issuer = (env.AUTH0_ISSUER_URL || "").trim();
  const audience = (env.GEOPULSE_ADMIN_AUDIENCE || "").trim();
  const clientId = (env.GEOPULSE_ADMIN_CLIENT_ID || "").trim();
  const subjects = (env.GEOPULSE_ADMIN_SUBJECTS || "")
    .split(",")
    .map((entry) => entry.trim())
    .filter(Boolean);

  if (!issuer.endsWith("/") || !clientId || clientId.length > 512) {
    throw new AdminAuthError("Admin authentication is not configured.", 503);
  }
  const issuerUrl = validateHttpsUrl(issuer, { root: true });
  validateHttpsUrl(audience);
  if (
    subjects.length === 0
    || subjects.some((subject) => subject.length > 512)
    || new Set(subjects).size !== subjects.length
  ) {
    throw new AdminAuthError("Admin authorization is not configured.", 503);
  }
  return {
    issuer,
    domain: issuerUrl.hostname,
    audience,
    clientId,
    subjects,
  };
}

export function publicAuthConfig(env = process.env) {
  const config = getAuthConfig(env);
  return {
    required: true,
    domain: config.domain,
    client_id: config.clientId,
    audience: config.audience,
    scope: `openid profile email ${ADMIN_SCOPE}`,
    redirect_uri: "/admin-auth/callback",
  };
}

export function getBearerToken(header) {
  if (typeof header !== "string") return null;
  const match = header.trim().match(/^Bearer\s+(\S+)$/i);
  return match ? match[1] : null;
}

function decodeSegment(segment) {
  if (!/^[A-Za-z0-9_-]+$/.test(segment)) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  try {
    return Buffer.from(segment, "base64url");
  } catch {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
}

function parseJsonSegment(segment) {
  try {
    const value = JSON.parse(decodeSegment(segment).toString("utf8"));
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error();
    return value;
  } catch {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
}

async function fetchJwks(issuer, fetchImpl, { forceRefresh = false } = {}) {
  const cached = jwksCache.get(issuer);
  if (!forceRefresh && cached && cached.expiresAt > Date.now()) return cached.keys;

  let response;
  try {
    response = await fetchImpl(new URL(".well-known/jwks.json", issuer), {
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(5000),
      redirect: "error",
    });
  } catch {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  if (!response.ok) throw new AdminAuthError("Sign in to access the administrator.");
  const length = Number(response.headers.get("content-length") || 0);
  if (length > JWKS_MAX_BYTES) throw new AdminAuthError("Sign in to access the administrator.");

  let text;
  try {
    text = await response.text();
  } catch {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  if (Buffer.byteLength(text, "utf8") > JWKS_MAX_BYTES) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  if (!Array.isArray(payload.keys) || payload.keys.length > 200) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  const keys = payload.keys.filter((key) =>
    key
    && key.kty === "RSA"
    && typeof key.kid === "string"
    && (!key.use || key.use === "sig")
    && (!key.alg || key.alg === "RS256")
  );
  jwksCache.set(issuer, { keys, expiresAt: Date.now() + JWKS_TTL_MS });
  return keys;
}

function includesAudience(claim, audience) {
  return claim === audience
    || (Array.isArray(claim) && claim.some((value) => value === audience));
}

export async function verifyAdminToken(
  token,
  { env = process.env, fetchImpl = fetch, nowSeconds = Date.now() / 1000 } = {},
) {
  const config = getAuthConfig(env);
  if (typeof token !== "string" || !token || token.length > MAX_TOKEN_LENGTH) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  const parts = token.split(".");
  if (parts.length !== 3) throw new AdminAuthError("Sign in to access the administrator.");

  const header = parseJsonSegment(parts[0]);
  const claims = parseJsonSegment(parts[1]);
  if (header.alg !== "RS256" || typeof header.kid !== "string" || !header.kid) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  let keys = await fetchJwks(config.issuer, fetchImpl);
  let jwk = keys.find((key) => key.kid === header.kid);
  if (!jwk) {
    keys = await fetchJwks(config.issuer, fetchImpl, { forceRefresh: true });
    jwk = keys.find((key) => key.kid === header.kid);
  }
  if (!jwk) throw new AdminAuthError("Sign in to access the administrator.");

  let validSignature = false;
  try {
    const publicKey = createPublicKey({ key: jwk, format: "jwk" });
    validSignature = verifySignature(
      "RSA-SHA256",
      Buffer.from(`${parts[0]}.${parts[1]}`),
      publicKey,
      decodeSegment(parts[2]),
    );
  } catch {
    validSignature = false;
  }
  if (!validSignature) throw new AdminAuthError("Sign in to access the administrator.");

  const requiredClaims = ["exp", "iat", "iss", "sub", "aud"];
  if (requiredClaims.some((name) => !(name in claims))) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }
  if (
    claims.iss !== config.issuer
    || !includesAudience(claims.aud, config.audience)
    || !Number.isFinite(claims.exp)
    || claims.exp <= nowSeconds - 30
    || !Number.isFinite(claims.iat)
    || claims.iat > nowSeconds + 30
    || (claims.nbf !== undefined
      && (!Number.isFinite(claims.nbf) || claims.nbf > nowSeconds + 30))
    || typeof claims.sub !== "string"
  ) {
    throw new AdminAuthError("Sign in to access the administrator.");
  }

  const clientClaims = ["azp", "client_id"]
    .map((name) => claims[name])
    .filter((value) => typeof value === "string" && value);
  if (
    !clientClaims.includes(config.clientId)
    || clientClaims.some((clientId) => clientId !== config.clientId)
  ) {
    throw new AdminAuthError(
      "This account is not authorized to use the administrator.",
      403,
    );
  }

  const scopes = typeof claims.scope === "string"
    ? claims.scope.split(/\s+/)
    : Array.isArray(claims.scope)
      ? claims.scope.filter((scope) => typeof scope === "string")
      : [];
  const permissions = Array.isArray(claims.permissions) ? claims.permissions : [];
  if (
    !scopes.includes(ADMIN_SCOPE)
    && !permissions.includes(ADMIN_SCOPE)
  ) {
    throw new AdminAuthError(
      "This account is not authorized to use the administrator.",
      403,
    );
  }
  if (!config.subjects.includes(claims.sub)) {
    throw new AdminAuthError(
      "This account is not authorized to use the administrator.",
      403,
    );
  }
  return claims;
}
