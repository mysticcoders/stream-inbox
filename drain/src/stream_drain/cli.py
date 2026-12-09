import json
import re
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import click


def call(base_url: str, token: str, path: str, payload: dict | None = None) -> dict:
    """Call the inbox Worker with the read token and return its JSON answer.

    A payload makes the request a POST; without one it is a GET. HTTP and
    network errors are raised to the caller unchanged.
    """
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "stream-drain",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def note_name(record: dict, zone: ZoneInfo) -> str:
    """Build a note's file stem from when it was received and its id.

    The id suffix keeps two notes from the same minute apart and makes the
    name the same on every run, so a record written twice lands on one file.
    """
    received = datetime.fromisoformat(record["received_at"].replace("Z", "+00:00"))
    suffix = re.sub(r"[^A-Za-z0-9]", "", record["id"])[-8:]
    return f"{received.astimezone(zone):%Y-%m-%d-%H%M}-{suffix}"


def render(record: dict, zone: ZoneInfo) -> str:
    """Render one delivery as a vault note in the Memoret capture format.

    The note body is the payload's `text` when it has one, followed by
    Stream's own `reply` as a quoted section when it sent one. A payload that is
    not JSON, or has no text, is kept whole in a code block so nothing is lost
    while the payload's shape is still being learned.
    """
    received = datetime.fromisoformat(record["received_at"].replace("Z", "+00:00"))
    try:
        payload = json.loads(record["body"])
    except json.JSONDecodeError:
        payload = None
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip():
        text = f"```\n{record['body']}\n```"
    front = [
        "---",
        f"created: {received.astimezone(zone):%Y-%m-%dT%H:%M}",
        "source: stream",
        f"capture_id: {record['id']}",
        "tags: [stream, capture]",
        "---",
    ]
    reply = payload.get("reply") if isinstance(payload, dict) else None
    note = "\n".join(front) + "\n" + text.strip() + "\n"
    if isinstance(reply, str) and reply.strip():
        quoted = "\n".join(f"> {line}" for line in reply.strip().splitlines())
        note += f"\n## Stream replied\n\n{quoted}\n"
    return note


@click.command()
@click.option("--url", envvar="STREAM_INBOX_URL", required=True, help="Base URL of the inbox Worker.")
@click.option("--token", envvar="STREAM_INBOX_TOKEN", required=True, help="Read token for pull and ack.")
@click.option(
    "--vault",
    envvar="STREAM_VAULT",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Root of the vault the notes are written into.",
)
@click.option(
    "--folder",
    envvar="STREAM_FOLDER",
    default="stream",
    show_default=True,
    help="Folder inside the vault that holds the queue.",
)
@click.option("--timezone", envvar="TZ", default="America/Los_Angeles", show_default=True)
def main(url: str, token: str, vault: Path, folder: str, timezone: str) -> None:
    """Pull pending ring notes into the queue folder and acknowledge them.

    Each delivery becomes a markdown note in notes/ and its raw record is kept
    in payloads/, both under the queue folder. A record is acknowledged only
    after both files are written, so a failed run is retried on the next one.
    """
    zone = ZoneInfo(timezone)
    notes = vault / folder / "notes"
    payloads = vault / folder / "payloads"
    notes.mkdir(parents=True, exist_ok=True)
    payloads.mkdir(parents=True, exist_ok=True)

    total = 0
    while True:
        page = call(url, token, "/pull?limit=50")
        records = page["records"]
        if not records:
            break
        for item in records:
            record = item["record"]
            name = note_name(record, zone)
            (payloads / f"{name}.json").write_text(json.dumps(record, indent=2) + "\n")
            (notes / f"{name}.md").write_text(render(record, zone))
        call(url, token, "/ack", {"keys": [item["key"] for item in records]})
        total += len(records)
        if not page.get("more"):
            break
    click.echo(f"Drained {total} ring note(s) into {vault / folder}")
