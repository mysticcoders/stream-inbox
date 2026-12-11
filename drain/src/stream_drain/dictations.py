"""dictation-sweep: file Sandbar Stream dictations into the vault and delete them from Sandbar.

Dictations never reach the stream-inbox webhook: unlike ring Notes and Lists, they live only in
Sandbar's web and app backend, a Firebase-authenticated service that is separate from the MCP
server the rest of stream-inbox talks to. This command signs in with a stored Firebase refresh
token, pages every dictation, writes each one into the vault, and then deletes it from Sandbar,
so dictation history is emptied the same way the ring captures already are.

This leans on Sandbar's own web API, which is unofficial and may change when the app updates.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import click

from .sandbar_web import BACKEND, Creds, Session, mint_id_token, state_dir


class Ledger:
    """Dictation ids already written into the vault, so a failed delete never writes twice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.ids = set(json.loads(path.read_text()))
        except (OSError, ValueError):
            self.ids = set()

    def add(self, dictation_id: str) -> None:
        self.ids.add(dictation_id)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.ids)))
        os.replace(tmp, self.path)


def dictation_name(dictation: dict, zone: ZoneInfo) -> str:
    """A dictation's file stem from when it was spoken and its id, stable across runs."""
    created = datetime.fromtimestamp(dictation.get("createdUnixTs", 0), zone)
    suffix = re.sub(r"[^A-Za-z0-9]", "", dictation.get("id", ""))[-8:]
    return f"{created:%Y-%m-%d-%H%M}-d{suffix}"


def render(dictation: dict, zone: ZoneInfo) -> str:
    """Render one dictation as a vault note in the capture format, tagged as a dictation."""
    created = datetime.fromtimestamp(dictation.get("createdUnixTs", 0), zone)
    text = (dictation.get("text") or "").strip()
    front = [
        "---",
        f"created: {created:%Y-%m-%dT%H:%M}",
        "source: stream-dictation",
        f"dictation_id: {dictation.get('id', '')}",
        f"dictation_source: {dictation.get('source', '')}",
        "tags: [stream, dictation]",
        "---",
    ]
    return "\n".join(front) + "\n" + text + "\n"


def write_dictation(path: Path, body: str) -> None:
    """Write a dictation file and flush it to disk before the delete that follows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".d-")
    with os.fdopen(fd, "w") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


@click.group()
def main() -> None:
    """File Sandbar Stream dictations into the vault and delete them from Sandbar."""


@main.command()
@click.option("--api-key", required=True, help="The Stream web app's public Firebase API key.")
def login(api_key: str) -> None:
    """Save the Sandbar web sign-in. Paste the Firebase refresh token at the hidden prompt.

    Both values come from the Stream web app's browser (stream.sandbar.com) while signed in. In
    the DevTools console, read IndexedDB database 'firebaseLocalStorageDb', store
    'firebaseLocalStorage': the record whose key starts 'firebase:authUser:' holds the public API
    key in its key name and the refresh token at value.stsTokenManager.refreshToken. Copy the
    refresh token to the clipboard with copy() and paste it here; it is read without echoing and
    written only to the sign-in file. Re-run this when the token is revoked and the sweep gets 401s.
    """
    refresh_token = click.prompt("Firebase refresh token", hide_input=True).strip()
    creds = Creds(state_dir() / "firebase.json")
    id_token, refresh_token, _ = mint_id_token(api_key, refresh_token)
    creds.save(api_key, refresh_token)
    session = Session(creds)
    counts = session.dictation_counts()
    click.echo(f"Signed in. Sandbar has {counts.get('all', '?')} dictation(s). Saved to {creds.path}")


@main.command()
@click.option("--vault", envvar="STREAM_VAULT", required=True, type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--folder", envvar="STREAM_FOLDER", default="stream", show_default=True)
@click.option("--timezone", envvar="TZ", default="America/Los_Angeles", show_default=True)
@click.option("--backend", envvar="STREAM_DICTATION_BACKEND", default=BACKEND, show_default=True)
@click.option("--grace-minutes", default=30, show_default=True, help="Leave dictations younger than this alone.")
@click.option("--limit", type=int, default=0, help="Process at most this many dictations (0 means all).")
@click.option("--no-delete", is_flag=True, help="File into the vault but do not delete from Sandbar.")
@click.option("--dry-run", is_flag=True, help="Show what would happen without changing anything.")
def sweep(vault: Path, folder: str, timezone: str, backend: str, grace_minutes: int, limit: int, no_delete: bool, dry_run: bool) -> None:
    """Write each dictation into the vault's dictations folder and delete it from Sandbar."""
    zone = ZoneInfo(timezone)
    target = vault / folder / "dictations"
    ledger = Ledger(state_dir() / "swept-dictations.json")
    session = Session(Creds(state_dir() / "firebase.json"), backend)

    grace = grace_minutes * 60
    now = time.time()
    copied = deleted = waiting = processed = 0
    for dictation in session.dictations():
        if now - dictation.get("createdUnixTs", 0) < grace:
            waiting += 1
            continue
        if limit and processed >= limit:
            break
        processed += 1
        dictation_id = dictation["id"]
        path = target / f"{dictation_name(dictation, zone)}.md"
        if dictation_id not in ledger.ids:
            if dry_run:
                click.echo(f"would file dictation: {(dictation.get('text') or '')[:70]!r}")
            else:
                write_dictation(path, render(dictation, zone))
                ledger.add(dictation_id)
            copied += 1
        if not no_delete:
            if dry_run:
                click.echo(f"would delete from Sandbar: {(dictation.get('text') or '')[:70]!r}")
            else:
                session.delete_dictation(dictation_id)
            deleted += 1

    verb = "Would file" if dry_run else "Filed"
    tail = "" if no_delete else f", {'would delete' if dry_run else 'deleted'} {deleted} from Sandbar"
    click.echo(f"{verb} {copied} dictation(s){tail} ({waiting} waiting out the grace period).")
