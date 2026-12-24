import { randomBytes, scrypt as scryptCallback } from "node:crypto";
import { promisify } from "node:util";

const scrypt = promisify(scryptCallback);
const SCRYPT_N = 32_768;
const SCRYPT_R = 8;
const SCRYPT_P = 1;
const KEY_BYTES = 64;

async function readPassword() {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  return input.replace(/\r?\n$/, "");
}

const password = await readPassword();
if (Array.from(password).length < 20 || Buffer.byteLength(password, "utf8") > 512) {
  console.error("Use a password of at least 20 characters and no more than 512 bytes.");
  process.exitCode = 1;
} else {
  const salt = randomBytes(16);
  const derived = await scrypt(password, salt, KEY_BYTES, {
    N: SCRYPT_N,
    r: SCRYPT_R,
    p: SCRYPT_P,
    maxmem: 64 * 1024 * 1024,
  });
  console.log([
    "scrypt",
    SCRYPT_N,
    SCRYPT_R,
    SCRYPT_P,
    salt.toString("base64url"),
    Buffer.from(derived).toString("base64url"),
    "v1",
  ].join("$"));
}
