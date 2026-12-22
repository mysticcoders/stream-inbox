"""dictation-sweep: file Sandbar Stream dictations into the vault and delete them from Sandbar.

Dictations never reach the stream-inbox webhook: unlike ring Notes and Lists, they live only in
Sandbar's web and app backend, a Firebase-authenticated service that is separate from the MCP
server the rest of stream-inbox talks to. This command signs in with a stored Firebase refresh
token, pages every dictation, adds each one to its day's note in the vault, and then deletes it from Sandbar,
so dictation history is emptied the same way the ring captures already are.

This leans on Sandbar's own web API, which is unofficial and may change when the app updates.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Entry:
    """One dictation as it appears in its day's file."""

    spoken: str
    dictation_id: str
    source: str
    text: str


ENTRY = re.compile(r"^## (?P<time>\d\d:\d\d) \((?P<source>[^)\n]*)\)\n%% dictation_id: (?P<id>\S+) %%\n", re.MULTILINE)


def entry_of(dictation: dict, zone: ZoneInfo) -> Entry:
    """A Sandbar dictation as a day-file entry, its time in the vault's zone."""
    created = datetime.fromtimestamp(dictation.get("createdUnixTs", 0), zone)
    return Entry(f"{created:%Y-%m-%dT%H:%M}", dictation["id"], dictation.get("source") or "",
                 (dictation.get("text") or "").strip())


def render_day(day: str, entries: list[Entry]) -> str:
    """Render a day's dictations as one note, in the order they were spoken."""
    front = f"---\ndate: {day}\nsource: stream-dictation\ntags: [stream, dictation]\n---\n\n# Dictations {day}\n"
    ordered = sorted(entries, key=lambda entry: entry.spoken)
    return front + "".join(
        f"\n## {entry.spoken[11:]} ({entry.source})\n%% dictation_id: {entry.dictation_id} %%\n\n{entry.text}\n"
        for entry in ordered
    )


def parse_day(day: str, body: str) -> list[Entry]:
    """Read a day's note back into its dictations, refusing one that would not survive a rewrite."""
    marks = list(ENTRY.finditer(body))
    ends = [mark.start() for mark in marks[1:]] + [len(body)]
    entries = [Entry(f"{day}T{mark['time']}", mark["id"], mark["source"], body[mark.end():end].strip())
               for mark, end in zip(marks, ends)]
    if render_day(day, entries) != body:
        raise click.ClickException(f"{day}.md was changed by hand or is damaged; not rewriting it")
    return entries


def file_entries(target: Path, day: str, new: list[Entry]) -> int:
    """Add dictations to their day's note, skipping any already in it, and return how many were added."""
    path = target / f"{day}.md"
    entries = parse_day(day, path.read_text()) if path.exists() else []
    known = {entry.dictation_id for entry in entries}
    added = [entry for entry in new if entry.dictation_id not in known]
    if added:
        body = render_day(day, entries + added)
        parse_day(day, body)
        write_dictation(path, body)
    return len(added)


def read_single(path: Path) -> Entry:
    """Read a note from when each dictation had a file of its own."""
    _, front, text = path.read_text().split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in front.splitlines() if ": " in line)
    return Entry(fields["created"], fields["dictation_id"], fields.get("dictation_source", ""), text.strip())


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
    """Add each dictation to its day's note in the vault and delete it from Sandbar."""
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
        entry = entry_of(dictation, zone)
        if dictation_id not in ledger.ids:
            if dry_run:
                click.echo(f"would file dictation: {(dictation.get('text') or '')[:70]!r}")
            else:
                file_entries(target, entry.spoken[:10], [entry])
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


@main.command()
@click.option("--vault", envvar="STREAM_VAULT", required=True, type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--folder", envvar="STREAM_FOLDER", default="stream", show_default=True)
@click.option("--delete", is_flag=True, help="Remove the single-dictation files once every one is in its day's note.")
def fold(vault: Path, folder: str, delete: bool) -> None:
    """Fold files holding one dictation each into one note per day.

    Every day's note is read back from disk and compared with the files it came from before any
    of them is removed, because Sandbar no longer has these dictations. Safe to run again.
    """
    target = vault / folder / "dictations"
    singles = {path: read_single(path) for path in sorted(target.glob("????-??-??-????-d*.md"))}
    days: dict[str, list[Entry]] = {}
    for entry in singles.values():
        days.setdefault(entry.spoken[:10], []).append(entry)
    added = sum(file_entries(target, day, entries) for day, entries in days.items())
    for day, entries in days.items():
        missing = set(entries) - set(parse_day(day, (target / f"{day}.md").read_text()))
        if missing:
            raise click.ClickException(f"{day}.md lacks {len(missing)} dictation(s); nothing was removed")
    if delete:
        for path in singles:
            path.unlink()
    click.echo(f"Folded {added} dictation(s) into {len(days)} day note(s); {'removed' if delete else 'kept'} {len(singles)} single file(s).")
