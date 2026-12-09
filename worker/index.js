const MAX_BODY_BYTES = 1024 * 1024;
const SIGNATURE_WINDOW_SECONDS = 300;
const INBOX_PREFIX = "inbox/";
const DONE_PREFIX = "done/";
const TOKEN_HEADER = "x-inbox-token";
const STORED_HEADERS = ["content-type", "user-agent", "x-stream-signature"];

export default {
  /**
   * Routes the three endpoints: the webhook Stream posts to, and the pull and
   * ack endpoints the drain uses. Everything else is a 404.
   */
  async fetch(request, env) {
    const url = new URL(request.url);
    const hookPath = `/hook/${env.HOOK_PATH}`;
    if (env.HOOK_PATH && url.pathname === hookPath && request.method === "POST") {
      return handleHook(request, env);
    }
    if (url.pathname === "/pull" && request.method === "GET") {
      return handlePull(request, url, env);
    }
    if (url.pathname === "/ack" && request.method === "POST") {
      return handleAck(request, env);
    }
    return new Response("Not found", { status: 404 });
  },
};

/**
 * Accepts one delivery from Stream: checks the extra-header token and the
 * signature, then stores the body verbatim with a few headers, keyed by the
 * interaction id so a repeated delivery is stored once.
 */
async function handleHook(request, env) {
  if (!env.STREAM_SECRET || !env.INBOX_TOKEN) {
    return json({ ok: false, error: "Receiver is not configured." }, 503);
  }
  if (!sameString(request.headers.get(TOKEN_HEADER) || "", env.INBOX_TOKEN)) {
    return json({ ok: false, error: "Unauthorized." }, 401);
  }

  const body = await request.text();
  if (new TextEncoder().encode(body).length > MAX_BODY_BYTES) {
    return json({ ok: false, error: "Body too large." }, 413);
  }

  const now = Math.floor(Date.now() / 1000);
  const signature = request.headers.get("x-stream-signature") || "";
  if (!(await verifySignature(signature, body, env.STREAM_SECRET, now))) {
    return json({ ok: false, error: "Bad signature." }, 401);
  }

  const id = await recordId(body);
  const key = `${INBOX_PREFIX}${id}.json`;
  const seen =
    (await env.INBOX.head(key)) || (await env.INBOX.head(`${DONE_PREFIX}${id}.json`));
  if (seen) {
    return json({ ok: true, duplicate: true });
  }

  const headers = {};
  for (const name of STORED_HEADERS) {
    const value = request.headers.get(name);
    if (value !== null) headers[name] = value;
  }
  const record = { id, received_at: new Date().toISOString(), headers, body };
  await env.INBOX.put(key, JSON.stringify(record), {
    httpMetadata: { contentType: "application/json" },
  });
  return json({ ok: true });
}

/**
 * Returns up to `limit` stored records that have not been acknowledged yet.
 */
async function handlePull(request, url, env) {
  if (!authorizedReader(request, env)) {
    return json({ ok: false, error: "Unauthorized." }, 401);
  }
  const limit = Math.min(Math.max(Number(url.searchParams.get("limit")) || 50, 1), 100);
  const listing = await env.INBOX.list({ prefix: INBOX_PREFIX, limit });
  const records = [];
  for (const object of listing.objects) {
    const stored = await env.INBOX.get(object.key);
    if (stored) records.push({ key: object.key, record: await stored.json() });
  }
  return json({ ok: true, records, more: listing.truncated });
}

/**
 * Moves acknowledged records from the inbox to the done prefix, so the raw
 * deliveries are kept but no longer returned by a pull.
 */
async function handleAck(request, env) {
  if (!authorizedReader(request, env)) {
    return json({ ok: false, error: "Unauthorized." }, 401);
  }
  let keys;
  try {
    keys = (await request.json()).keys;
  } catch {
    keys = null;
  }
  if (!Array.isArray(keys) || keys.some((key) => typeof key !== "string")) {
    return json({ ok: false, error: "Expected {\"keys\": [...]}." }, 400);
  }

  let moved = 0;
  for (const key of keys) {
    if (!key.startsWith(INBOX_PREFIX)) continue;
    const stored = await env.INBOX.get(key);
    if (!stored) continue;
    await env.INBOX.put(DONE_PREFIX + key.slice(INBOX_PREFIX.length), await stored.text(), {
      httpMetadata: { contentType: "application/json" },
    });
    await env.INBOX.delete(key);
    moved += 1;
  }
  return json({ ok: true, moved });
}

/**
 * Checks an X-Stream-Signature header of the form `t=<seconds>,v1=<hex>`,
 * where the digest is HMAC-SHA256 of "{t}.{body}" keyed by the whole secret.
 * Any one of several v1 values may match, and t must be within the window.
 */
export async function verifySignature(header, body, secret, nowSeconds) {
  let timestamp = null;
  const digests = [];
  for (const part of header.split(",")) {
    const [name, value] = part.trim().split("=", 2);
    if (name === "t") timestamp = value;
    if (name === "v1" && value) digests.push(value);
  }
  if (!timestamp || !/^\d+$/.test(timestamp) || digests.length === 0) return false;
  if (Math.abs(nowSeconds - Number(timestamp)) > SIGNATURE_WINDOW_SECONDS) return false;

  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["verify"]
  );
  const message = encoder.encode(`${timestamp}.${body}`);
  for (const digest of digests) {
    const bytes = hexToBytes(digest);
    if (bytes && (await crypto.subtle.verify("HMAC", key, bytes, message))) return true;
  }
  return false;
}

/**
 * Picks the storage id for a delivery: its interaction_id when the body has a
 * usable one, otherwise the SHA-256 of the body.
 */
async function recordId(body) {
  try {
    const id = JSON.parse(body).interaction_id;
    if (typeof id === "string" && /^[A-Za-z0-9_.:-]{1,128}$/.test(id)) {
      return id.replace(/[:.]/g, "-");
    }
  } catch {
    return hashId(body);
  }
  return hashId(body);
}

/**
 * Returns a body's SHA-256 as a hex id, prefixed so it cannot be mistaken for
 * an interaction id.
 */
async function hashId(body) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
  const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `sha256-${hex}`;
}

/**
 * Checks the bearer token on a pull or ack request.
 */
function authorizedReader(request, env) {
  const header = request.headers.get("authorization") || "";
  return Boolean(env.READ_TOKEN) && sameString(header, `Bearer ${env.READ_TOKEN}`);
}

/**
 * Compares two strings without stopping at the first difference.
 */
function sameString(a, b) {
  const left = new TextEncoder().encode(a);
  const right = new TextEncoder().encode(b);
  let diff = left.length ^ right.length;
  for (let i = 0; i < left.length; i += 1) {
    diff |= left[i] ^ right[i % Math.max(right.length, 1)];
  }
  return diff === 0;
}

/**
 * Decodes a hex string to bytes, or returns null when it is not valid hex.
 */
function hexToBytes(hex) {
  if (!/^([0-9a-fA-F]{2})+$/.test(hex)) return null;
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < bytes.length; i += 1) {
    bytes[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  }
  return bytes;
}

/**
 * Builds a JSON response.
 */
function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json" },
  });
}
