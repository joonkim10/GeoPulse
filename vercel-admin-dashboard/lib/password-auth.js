import {
  createHmac,
  randomBytes,
  scrypt as scryptCallback,
  timingSafeEqual,
} from "node:crypto";
import { promisify } from "node:util";

const scrypt = promisify(scryptCallback);
export const PASSWORD_SESSION_COOKIE = "geopulse_admin_session";
export const PASSWORD_SESSION_SECONDS = 8 * 60 * 60;
export const PASSWORD_BACKEND_ASSERTION_SECONDS = 60;
const SCRYPT_N = 32_768;
const SCRYPT_R = 8;
const SCRYPT_P = 1;
const SCRYPT_KEY_BYTES = 64;
const SCRYPT_MAX_MEMORY = 64 * 1024 * 1024;
const MAX_TOKEN_LENGTH = 4096;
const BASE64URL_PATTERN = /^[A-Za-z0-9_-]+$/;

export class PasswordAuthError extends Error {
  constructor(message, status = 401) {
    super(message);
    this.name = "PasswordAuthError";
    this.status = status;
  }
}

function decodeBase64Url(value) {
  if (typeof value !== "string" || !BASE64URL_PATTERN.test(value)) return null;
  try {
    return Buffer.from(value, "base64url");
  } catch {
    return null;
  }
}

function sessionSecret(env) {
  const secret = (env.GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET || "").trim();
  if (Buffer.byteLength(secret, "utf8") < 32) {
    throw new PasswordAuthError("Password authentication is not configured.", 503);
  }
  return secret;
}

export function getPasswordAuthConfig(env = process.env) {
  const passwordHash = (env.GEOPULSE_ADMIN_PASSWORD_HASH || "").trim();
  const secret = (env.GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET || "").trim();
  if (!passwordHash && !secret) return null;
  if (!passwordHash || Buffer.byteLength(secret, "utf8") < 32) {
    throw new PasswordAuthError("Password authentication is not configured.", 503);
  }

  const parts = passwordHash.split("$");
  if (
    parts.length !== 7
    || parts[0] !== "scrypt"
    || parts[1] !== String(SCRYPT_N)
    || parts[2] !== String(SCRYPT_R)
    || parts[3] !== String(SCRYPT_P)
  ) {
    throw new PasswordAuthError("Password authentication is not configured.", 503);
  }
  const salt = decodeBase64Url(parts[4]);
  const expected = decodeBase64Url(parts[5]);
  if (
    !salt
    || salt.length !== 16
    || !expected
    || expected.length !== SCRYPT_KEY_BYTES
    || parts[6] !== "v1"
  ) {
    throw new PasswordAuthError("Password authentication is not configured.", 503);
  }
  return { passwordHash, secret, salt, expected };
}

function mac(secret, purpose, encodedPayload) {
  return createHmac("sha256", secret)
    .update(`${purpose}\n${encodedPayload}`, "utf8")
    .digest();
}

function signPayload(payload, purpose, secret) {
  const encodedPayload = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  const signature = mac(secret, purpose, encodedPayload).toString("base64url");
  return `${encodedPayload}.${signature}`;
}

function verifyPayload(token, purpose, secret, nowSeconds, maxLifetimeSeconds) {
  if (typeof token !== "string" || token.length > MAX_TOKEN_LENGTH) {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  const parts = token.split(".");
  if (parts.length !== 2) throw new PasswordAuthError("Sign in to access the administrator.");
  const [encodedPayload, encodedSignature] = parts;
  const suppliedSignature = decodeBase64Url(encodedSignature);
  if (!suppliedSignature || suppliedSignature.length !== 32) {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  const expectedSignature = mac(secret, purpose, encodedPayload);
  if (!timingSafeEqual(suppliedSignature, expectedSignature)) {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }

  const payloadBytes = decodeBase64Url(encodedPayload);
  if (!payloadBytes || payloadBytes.length > 2048) {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  let payload;
  try {
    payload = JSON.parse(payloadBytes.toString("utf8"));
  } catch {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  if (
    !payload
    || typeof payload !== "object"
    || Array.isArray(payload)
    || payload.v !== 1
    || payload.sub !== "shared-password-admin"
    || !Number.isSafeInteger(payload.iat)
    || !Number.isSafeInteger(payload.exp)
    || payload.iat > nowSeconds + 30
    || payload.exp <= nowSeconds
    || payload.exp <= payload.iat
    || payload.exp - payload.iat > maxLifetimeSeconds
  ) {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  return payload;
}

export async function verifyAdminPassword(password, env = process.env) {
  const config = getPasswordAuthConfig(env);
  if (!config) throw new PasswordAuthError("Password authentication is not configured.", 503);
  if (typeof password !== "string" || Buffer.byteLength(password, "utf8") > 512) {
    return false;
  }
  const derived = await scrypt(password, config.salt, config.expected.length, {
    N: SCRYPT_N,
    r: SCRYPT_R,
    p: SCRYPT_P,
    maxmem: SCRYPT_MAX_MEMORY,
  });
  return timingSafeEqual(Buffer.from(derived), config.expected);
}

export function createPasswordSessionCookie(env = process.env, nowSeconds = Math.floor(Date.now() / 1000)) {
  const config = getPasswordAuthConfig(env);
  if (!config) throw new PasswordAuthError("Password authentication is not configured.", 503);
  return signPayload({
    v: 1,
    sub: "shared-password-admin",
    aud: "geopulse-dashboard",
    iat: nowSeconds,
    exp: nowSeconds + PASSWORD_SESSION_SECONDS,
    nonce: randomBytes(16).toString("base64url"),
  }, "geopulse-dashboard-cookie-v1", config.secret);
}

export function verifyPasswordSessionCookie(token, env = process.env, nowSeconds = Math.floor(Date.now() / 1000)) {
  const config = getPasswordAuthConfig(env);
  if (!config) throw new PasswordAuthError("Password authentication is not configured.", 503);
  const payload = verifyPayload(
    token,
    "geopulse-dashboard-cookie-v1",
    config.secret,
    nowSeconds,
    PASSWORD_SESSION_SECONDS,
  );
  if (payload.aud !== "geopulse-dashboard" || typeof payload.nonce !== "string") {
    throw new PasswordAuthError("Sign in to access the administrator.");
  }
  return payload;
}

export function createBackendAdminAssertion(env = process.env, nowSeconds = Math.floor(Date.now() / 1000)) {
  const config = getPasswordAuthConfig(env);
  if (!config) throw new PasswordAuthError("Password authentication is not configured.", 503);
  return signPayload({
    v: 1,
    sub: "shared-password-admin",
    aud: "geopulse-admin-backend",
    iat: nowSeconds,
    exp: nowSeconds + PASSWORD_BACKEND_ASSERTION_SECONDS,
    nonce: randomBytes(16).toString("base64url"),
  }, "geopulse-backend-assertion-v1", config.secret);
}

export function verifyDashboardCookie(req, env = process.env, nowSeconds = Math.floor(Date.now() / 1000)) {
  const cookieHeader = req.headers?.cookie;
  if (typeof cookieHeader !== "string") return null;
  for (const entry of cookieHeader.split(";")) {
    const separator = entry.indexOf("=");
    if (separator < 0) continue;
    if (entry.slice(0, separator).trim() !== PASSWORD_SESSION_COOKIE) continue;
    const value = entry.slice(separator + 1).trim();
    return verifyPasswordSessionCookie(value, env, nowSeconds);
  }
  return null;
}

export function passwordCookieHeader(token, { secure = true, clear = false } = {}) {
  const parts = [
    `${PASSWORD_SESSION_COOKIE}=${clear ? "" : token}`,
    "Path=/",
    "HttpOnly",
    "SameSite=Strict",
  ];
  if (secure) parts.push("Secure");
  if (clear) {
    parts.push("Max-Age=0");
    parts.push("Expires=Thu, 01 Jan 1970 00:00:00 GMT");
  } else {
    parts.push(`Max-Age=${PASSWORD_SESSION_SECONDS}`);
  }
  return parts.join("; ");
}
