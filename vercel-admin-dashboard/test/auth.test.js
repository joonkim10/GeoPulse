import assert from "node:assert/strict";
import { generateKeyPairSync, sign } from "node:crypto";
import test from "node:test";

import {
  AdminAuthError,
  getAuthConfig,
  publicAuthConfig,
  verifyAdminToken,
} from "../lib/auth.js";

const env = {
  AUTH0_ISSUER_URL: "https://geopulse-test.auth0.com/",
  GEOPULSE_ADMIN_AUDIENCE: "https://api.example.test/admin",
  GEOPULSE_ADMIN_CLIENT_ID: "test-spa-client",
  GEOPULSE_ADMIN_SUBJECTS: "auth0|admin-test",
};
const nowSeconds = 1_800_000_000;
const { privateKey, publicKey } = generateKeyPairSync("rsa", {
  modulusLength: 2048,
});
const publicJwk = {
  ...publicKey.export({ format: "jwk" }),
  kid: "test-key-1",
  use: "sig",
  alg: "RS256",
};

function signedToken(claimOverrides = {}) {
  const header = { alg: "RS256", typ: "JWT", kid: "test-key-1" };
  const claims = {
    iss: env.AUTH0_ISSUER_URL,
    aud: env.GEOPULSE_ADMIN_AUDIENCE,
    sub: "auth0|admin-test",
    azp: env.GEOPULSE_ADMIN_CLIENT_ID,
    scope: "openid profile geopulse:admin",
    iat: nowSeconds - 5,
    exp: nowSeconds + 300,
    ...claimOverrides,
  };
  const encodedHeader = Buffer.from(JSON.stringify(header)).toString("base64url");
  const encodedClaims = Buffer.from(JSON.stringify(claims)).toString("base64url");
  const input = `${encodedHeader}.${encodedClaims}`;
  const signature = sign("RSA-SHA256", Buffer.from(input), privateKey).toString("base64url");
  return `${input}.${signature}`;
}

const fetchJwks = async () => new Response(JSON.stringify({ keys: [publicJwk] }), {
  status: 200,
  headers: { "content-type": "application/json" },
});

test("Auth0 config exposes only browser-safe values", () => {
  const config = publicAuthConfig(env);
  assert.deepEqual(config, {
    required: true,
    domain: "geopulse-test.auth0.com",
    client_id: "test-spa-client",
    audience: "https://api.example.test/admin",
    scope: "openid profile email geopulse:admin",
    redirect_uri: "/admin-auth/callback",
  });
  assert.equal("GEOPULSE_ADMIN_SUBJECTS" in config, false);
});

test("Auth0 configuration fails closed when the subject allowlist is absent", () => {
  assert.throws(
    () => getAuthConfig({ ...env, GEOPULSE_ADMIN_SUBJECTS: "" }),
    (error) => error instanceof AdminAuthError && error.status === 503,
  );
});

test("admin token requires a trusted signature, audience, client, permission, and subject", async () => {
  const claims = await verifyAdminToken(signedToken(), {
    env,
    fetchImpl: fetchJwks,
    nowSeconds,
  });
  assert.equal(claims.sub, "auth0|admin-test");

  await assert.rejects(
    verifyAdminToken(signedToken({ sub: "auth0|other" }), {
      env,
      fetchImpl: fetchJwks,
      nowSeconds,
    }),
    (error) => error instanceof AdminAuthError && error.status === 403,
  );
  await assert.rejects(
    verifyAdminToken(signedToken({ scope: "openid profile" }), {
      env,
      fetchImpl: fetchJwks,
      nowSeconds,
    }),
    (error) => error instanceof AdminAuthError && error.status === 403,
  );
  await assert.rejects(
    verifyAdminToken(`${signedToken().slice(0, -2)}aa`, {
      env,
      fetchImpl: fetchJwks,
      nowSeconds,
    }),
    (error) => error instanceof AdminAuthError && error.status === 401,
  );
});
