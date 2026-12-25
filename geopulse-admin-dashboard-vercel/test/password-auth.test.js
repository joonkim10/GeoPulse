import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import {
  createHmac,
  scryptSync,
} from "node:crypto";
import test from "node:test";

import {
  createBackendAdminAssertion,
  createPasswordSessionCookie,
  getPasswordAuthConfig,
  PASSWORD_BACKEND_ASSERTION_SECONDS,
  PASSWORD_SESSION_SECONDS,
  verifyAdminPassword,
  verifyPasswordSessionCookie,
} from "../lib/password-auth.js";

const PASSWORD = "test-only-shared-admin-password";
const SECRET = "test-only-session-secret-at-least-32-characters";
const NOW = 1_800_000_000;
const SALT = Buffer.from("test-salt-16byte");
const hash = scryptSync(PASSWORD, SALT, 64, {
  N: 32_768,
  r: 8,
  p: 1,
  maxmem: 64 * 1024 * 1024,
}).toString("base64url");
const env = {
  GEOPULSE_ADMIN_PASSWORD_HASH: `scrypt$32768$8$1$${SALT.toString("base64url")}$${hash}$v1`,
  GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET: SECRET,
};

test("password config is strict and does not expose secrets", () => {
  const config = getPasswordAuthConfig(env);
  assert.equal(config.secret, SECRET);
  assert.equal(config.passwordHash, env.GEOPULSE_ADMIN_PASSWORD_HASH);
  assert.equal(getPasswordAuthConfig({}), null);
  assert.throws(
    () => getPasswordAuthConfig({ GEOPULSE_ADMIN_PASSWORD_HASH: env.GEOPULSE_ADMIN_PASSWORD_HASH }),
    (error) => error.status === 503,
  );
});

test("shared password uses scrypt verification and rejects wrong input", async () => {
  assert.equal(await verifyAdminPassword(PASSWORD, env), true);
  assert.equal(await verifyAdminPassword("incorrect password", env), false);
  assert.equal(await verifyAdminPassword("x".repeat(513), env), false);
});

test("local hash helper produces a hash accepted by the Vercel verifier", async () => {
  const generatedHash = execFileSync(
    process.execPath,
    [fileURLToPath(new URL("../scripts/hash-admin-password.mjs", import.meta.url))],
    { input: PASSWORD, encoding: "utf8" },
  ).trim();
  assert.match(generatedHash, /^scrypt\$32768\$8\$1\$[A-Za-z0-9_-]+\$[A-Za-z0-9_-]+\$v1$/);
  assert.equal(await verifyAdminPassword(PASSWORD, {
    ...env,
    GEOPULSE_ADMIN_PASSWORD_HASH: generatedHash,
  }), true);
});

test("password dashboard cookie is signed, audience-bound, and expires", () => {
  const cookie = createPasswordSessionCookie(env, NOW);
  const claims = verifyPasswordSessionCookie(cookie, env, NOW + 10);
  assert.equal(claims.sub, "shared-password-admin");
  assert.equal(claims.aud, "geopulse-dashboard");
  assert.equal(claims.exp - claims.iat, PASSWORD_SESSION_SECONDS);
  assert.throws(() => verifyPasswordSessionCookie(`${cookie}x`, env, NOW + 10));
  assert.throws(() => verifyPasswordSessionCookie(cookie, env, NOW + PASSWORD_SESSION_SECONDS));
});

test("backend assertion has a short expiry and a distinct HMAC purpose", () => {
  const assertion = createBackendAdminAssertion(env, NOW);
  const [encodedPayload, encodedSignature] = assertion.split(".");
  const payload = JSON.parse(Buffer.from(encodedPayload, "base64url").toString("utf8"));
  assert.equal(payload.aud, "geopulse-admin-backend");
  assert.equal(payload.exp - payload.iat, PASSWORD_BACKEND_ASSERTION_SECONDS);
  const expectedSignature = createHmac("sha256", SECRET)
    .update(`geopulse-backend-assertion-v1\n${encodedPayload}`)
    .digest("base64url");
  assert.equal(encodedSignature, expectedSignature);
});
