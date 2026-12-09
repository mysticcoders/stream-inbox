import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import test from "node:test";
import worker from "./index.js";

const SECRET = "swh_test_secret";
const BASE = "https://inbox.example";

/**
 * Builds an in-memory stand-in for the R2 bucket binding, with only the
 * operations the Worker calls.
 */
function fakeBucket() {
  const store = new Map();
  return {
    store,
    async head(key) {
      return store.has(key) ? { key } : null;
    },
    async put(key, value) {
      store.set(key, value);
    },
    async get(key) {
      if (!store.has(key)) return null;
      const value = store.get(key);
      return { text: async () => value, json: async () => JSON.parse(value) };
    },
    async delete(key) {
      store.delete(key);
    },
    async list({ prefix, limit }) {
      const keys = [...store.keys()].filter((key) => key.startsWith(prefix)).sort();
      return { objects: keys.slice(0, limit).map((key) => ({ key })), truncated: keys.length > limit };
    },
  };
}

/**
 * Builds the Worker environment used by every test.
 */
function makeEnv() {
  return {
    INBOX: fakeBucket(),
    HOOK_PATH: "hookpath",
    STREAM_SECRET: SECRET,
    INBOX_TOKEN: "extra-token",
    READ_TOKEN: "read-token",
  };
}

/**
 * Builds a webhook request signed the way Stream signs, at the given time.
 */
function signedHook(body, { at = Math.floor(Date.now() / 1000), secret = SECRET, token = "extra-token" } = {}) {
  const digest = createHmac("sha256", secret).update(`${at}.${body}`).digest("hex");
  return new Request(`${BASE}/hook/hookpath`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-stream-signature": `t=${at},v1=${digest}`,
      "x-inbox-token": token,
    },
    body,
  });
}

test("a signed note is stored once, pulled, and acknowledged", async () => {
  const env = makeEnv();
  const body = JSON.stringify({ interaction_id: "int_123", text: "remember the milk" });

  assert.equal((await worker.fetch(signedHook(body), env)).status, 200);
  const repeat = await (await worker.fetch(signedHook(body), env)).json();
  assert.equal(repeat.duplicate, true);
  assert.equal(env.INBOX.store.size, 1);

  const auth = { authorization: "Bearer read-token" };
  const pulled = await (await worker.fetch(new Request(`${BASE}/pull`, { headers: auth }), env)).json();
  assert.equal(pulled.records.length, 1);
  assert.equal(pulled.records[0].record.body, body);
  assert.deepEqual(Object.keys(pulled.records[0].record.headers).sort(), ["content-type", "x-stream-signature"]);

  const ack = new Request(`${BASE}/ack`, {
    method: "POST",
    headers: auth,
    body: JSON.stringify({ keys: [pulled.records[0].key] }),
  });
  assert.equal((await (await worker.fetch(ack, env)).json()).moved, 1);
  assert.deepEqual([...env.INBOX.store.keys()], ["done/int_123.json"]);

  const after = await (await worker.fetch(signedHook(body), env)).json();
  assert.equal(after.duplicate, true);
});

test("bad signatures, stale timestamps and missing tokens are refused", async () => {
  const env = makeEnv();
  const body = JSON.stringify({ interaction_id: "int_456", text: "hello" });
  const now = Math.floor(Date.now() / 1000);

  assert.equal((await worker.fetch(signedHook(body, { secret: "swh_wrong" }), env)).status, 401);
  assert.equal((await worker.fetch(signedHook(body, { at: now - 400 }), env)).status, 401);
  assert.equal((await worker.fetch(signedHook(body, { at: now + 400 }), env)).status, 401);
  assert.equal((await worker.fetch(signedHook(body, { token: "nope" }), env)).status, 401);
  assert.equal((await worker.fetch(new Request(`${BASE}/hook/wrong`, { method: "POST" }), env)).status, 404);
  assert.equal((await worker.fetch(new Request(`${BASE}/pull`), env)).status, 401);
  assert.equal(env.INBOX.store.size, 0);
});

test("a body without an interaction id is keyed by its hash", async () => {
  const env = makeEnv();
  assert.equal((await worker.fetch(signedHook("not json"), env)).status, 200);
  assert.match([...env.INBOX.store.keys()][0], /^inbox\/sha256-[0-9a-f]{64}\.json$/);
});
