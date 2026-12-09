# stream-inbox

Get what you say into a [Sandbar Stream](https://www.sandbar.com) ring out of
the app and into your own files.

The Stream app can post each interaction to a webhook. This project is the
other end of that webhook: a small Cloudflare Worker that receives and stores
the notes, and a command that pulls them into a folder of markdown files, such
as an Obsidian vault.

This is an unofficial project. It is not affiliated with or endorsed by
Sandbar.

## How it works

```
Stream app ──POST──> Worker ──> R2 bucket <──pull/ack── stream-drain ──> vault/stream/notes/*.md
```

- **`worker/`** verifies each delivery and stores its body
  verbatim in R2, keyed by the delivery's `interaction_id`, so a repeated
  delivery is stored once.
- **`drain/`** is a Python command, `stream-drain`, that pulls pending
  records, writes one markdown note per interaction, keeps the raw record
  beside it, and then acknowledges them. Acknowledged records move to a
  `done/` prefix in the bucket; nothing is deleted.
- **`deploy/`** has a systemd service and timer that run the drain every five
  minutes.

A note looks like this:

```markdown
---
created: 2026-12-08T23:08
source: stream
capture_id: int_abc12345
tags: [stream, capture]
---
Remind me to call the dentist.
```

## What is and is not known about the webhook

Sandbar documents the webhook in
[Set up Stream Webhook](https://support.sandbar.com/hc/en-us/articles/55372315664404-Set-up-Stream-Webhook).
The parts this project relies on:

- The body is JSON: `text` (what you said), `interaction_id` (unique per
  interaction) and an optional `reply` (what Stream answered).
- Every interaction is sent, not only notes: list items, reminders and
  questions to Stream arrive too.
- The `X-Stream-Signature` header is `t=<unix seconds>,v1=<hex>`, where the
  digest is HMAC-SHA256 of `<t>.<raw body>` keyed by the whole `swh_...`
  secret the app shows. Deliveries more than 5 minutes old are refused.
- The phone sends each interaction once, waits 5 seconds, and never retries.
  A delivery the Worker refuses or misses is gone, so check the Worker's logs
  if a note you spoke never shows up.
- The webhook needs an active Upstream subscription.

Sandbar says new fields may be added, so the Worker stores every body
exactly as it arrived and the drain keeps that raw record in `payloads/`. A
`reply` is added to the note as a quoted "Stream replied" section. If a body
has no `text`, the note holds the whole body in a code block, so nothing is
lost.

## Security

The Worker sees your notes in plaintext, and they are stored unencrypted in
your R2 bucket. A delivery is accepted only when all three of these hold:

1. It is posted to a path containing a secret you choose (`HOOK_PATH`).
2. It carries your `X-Inbox-Token` header (`INBOX_TOKEN`), set under
   "Send extra headers" in the app.
3. Its signature verifies against the app's signing secret (`STREAM_SECRET`).

Reading notes back requires a separate bearer token (`READ_TOKEN`). Until all
of the hook's secrets are set, the Worker answers every delivery with 503.

## Set up the Worker

You need a Cloudflare account and [Wrangler](https://developers.cloudflare.com/workers/wrangler/).

```sh
cd worker
npx wrangler r2 bucket create stream-inbox
npx wrangler deploy

openssl rand -hex 24 | npx wrangler secret put HOOK_PATH
openssl rand -hex 24 | npx wrangler secret put INBOX_TOKEN
openssl rand -hex 32 | npx wrangler secret put READ_TOKEN
```

Keep a copy of each value as you generate it; Wrangler will not show a secret
again. To serve the Worker from your own domain, add a `routes` entry to a
copy of `wrangler.jsonc` and deploy with `-c`.

Then, in the Stream app under Developer > Webhook:

1. Paste `https://<your worker host>/hook/<HOOK_PATH>` as the webhook URL.
2. Turn on **Send extra headers** and add `X-Inbox-Token: <INBOX_TOKEN>`.
3. Turn on **Sign requests**, copy the `swh_...` secret, and store it:
   `npx wrangler secret put STREAM_SECRET`
4. Turn on **Send interactions**.

## Set up the drain

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```sh
uv tool install ./drain
stream-drain --url https://<your worker host> --token <READ_TOKEN> --vault ~/vault
```

Every option can also come from the environment: `STREAM_INBOX_URL`,
`STREAM_INBOX_TOKEN`, `STREAM_VAULT`, `STREAM_FOLDER` (default `stream`) and
`TZ`.

To run it on a schedule with systemd:

```sh
mkdir -p ~/.config/stream-inbox
cp deploy/drain.env.example ~/.config/stream-inbox/drain.env   # then edit it
chmod 600 ~/.config/stream-inbox/drain.env
cp deploy/stream-drain.service deploy/stream-drain.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now stream-drain.timer
```

## The Worker's API

| Request | Auth | Answer |
|---|---|---|
| `POST /hook/<HOOK_PATH>` | extra header and signature | `{"ok": true}`, with `"duplicate": true` for a repeat |
| `GET /pull?limit=50` | `Authorization: Bearer <READ_TOKEN>` | `{"ok": true, "records": [{"key", "record"}], "more": false}` |
| `POST /ack` with `{"keys": [...]}` | `Authorization: Bearer <READ_TOKEN>` | `{"ok": true, "moved": 1}` |

A record is `{"id", "received_at", "headers", "body"}`, where `body` is the
delivery's raw text and `headers` holds only the content type, user agent and
signature. The sender's IP address is not stored.

## Tests

```sh
cd worker && npm test
```

## License

MIT
