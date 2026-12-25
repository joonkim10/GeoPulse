import assert from "node:assert/strict";
import { readFile, stat } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";

const publicDir = new URL("../public/", import.meta.url);
const publicFile = (name) => new URL(name, publicDir);

test("all admin pages and their direct CSS/JS assets are included in public", async () => {
  const pages = [
    ["index.html", ["admin.css", "admin-auth.js", "admin-runpod.js", "admin.js"]],
    ["files.html", ["admin.css", "files.css", "admin-auth.js", "files.js"]],
    ["logs.html", ["admin.css", "logs.css", "admin-auth.js", "logs.js"]],
    ["code.html", ["admin.css", "code.css", "admin-auth.js", "code.js"]],
    ["runpod-setup.html", ["admin.css", "runpod-setup.css", "admin-auth.js", "runpod-setup.js"]],
  ];
  for (const [pageName, assets] of pages) {
    const html = await readFile(publicFile(pageName), "utf8");
    for (const asset of assets) {
      assert.match(html, new RegExp(`(?:src|href)="/${asset.replaceAll(".", "\\.")}"`));
      await stat(publicFile(asset));
    }
  }
});

test("public files contain no server-side RunPod secret or secret entry form", async () => {
  const html = await readFile(publicFile("runpod-setup.html"), "utf8");
  const script = await readFile(publicFile("runpod-setup.js"), "utf8");
  assert.doesNotMatch(html, /<input[^>]+type=["']password["']/i);
  assert.doesNotMatch(html, /name=["']api_key["']/i);
  assert.doesNotMatch(script, /RUNPOD_API_KEY\s*=/);
});

test("Vercel dashboard login has no Auth0 script or callback route", async () => {
  const authScript = await readFile(publicFile("admin-auth.js"), "utf8");
  const config = JSON.parse(await readFile(new URL("../vercel.json", import.meta.url), "utf8"));
  assert.doesNotMatch(authScript, /auth0|callback/i);
  assert.doesNotMatch(JSON.stringify(config), /auth0|admin-auth\/callback/i);
  await assert.rejects(stat(publicFile("admin-auth-callback.html")));
});

test("server-only function code and tests stay outside the Vercel static directory", async () => {
  const root = new URL("../", import.meta.url);
  await stat(join(root.pathname, "api/admin-entry.js"));
  await stat(join(root.pathname, "lib/password-auth.js"));
  await stat(join(root.pathname, "test/handler.test.js"));
  await assert.rejects(stat(join(publicDir.pathname, "lib/password-auth.js")));
  await assert.rejects(stat(join(publicDir.pathname, "test/handler.test.js")));
});

test("admin API requests route to the root function", async () => {
  const config = JSON.parse(await readFile(new URL("../vercel.json", import.meta.url), "utf8"));
  assert.ok(config.rewrites.some((rule) =>
    rule.source === "/api/admin/:path*" && rule.destination === "/api/admin-entry"));
});
