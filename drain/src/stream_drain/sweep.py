"""stream-sweep: empty Sandbar Stream into the vault through Sandbar's MCP server.

stream-drain copies what the ring hears (from the webhook); stream-sweep finishes the job on the
Sandbar side. Every List item is copied into a checklist file per List and then deleted from
Sandbar, except items whose reminder is still in the future, which stay until it fires. Sandbar's
MCP cannot delete Notes, so each Note that is safely in the vault is moved to a "Drained" Folder
instead, where it can be cleared in the app.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import click
import httpx2
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from .sandbar_web import Creds as WebCreds, FirebaseError, Session as WebSession, state_dir
from .tasks import PendingItems, TaskTool, TaskToolError, file_pending, overdue, pending_from

SERVER = "https://api.sandbar.com/mcp"
CALLBACK_PORT = 33418
NOTE_GRACE_SECONDS = 30 * 60


class FileTokenStorage:
    """Keeps the Sandbar sign-in (client registration and tokens) in one private JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".token-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._read().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._read()
        data["tokens"] = tokens.model_dump(mode="json")
        self._write(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._read().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._read()
        data["client_info"] = client_info.model_dump(mode="json")
        self._write(data)


def oauth_provider(token_file: Path, interactive: bool) -> OAuthClientProvider:
    """The SDK's OAuth hook. Interactive sign-in opens a browser and catches the redirect on
    localhost; the unattended job has no handlers, so a lost sign-in fails instead of waiting."""
    result: dict = {}

    async def open_browser(url: str) -> None:
        click.echo(f"Opening the Sandbar sign-in page. If it doesn't open, visit:\n{url}")
        webbrowser.open(url)

    async def wait_for_callback() -> AuthorizationCodeResult:
        """Serve one request on the callback port and return the code Sandbar sent back."""

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                params = parse_qs(urlparse(self.path).query)
                result.update({k: v[0] for k, v in params.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Signed in to Sandbar. You can close this tab.")

            def log_message(self, *args) -> None:
                return

        server = HTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
        thread = Thread(target=server.handle_request, daemon=True)
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.2)
        server.server_close()
        if "code" not in result:
            raise click.ClickException(f"Sign-in did not finish: {result.get('error_description') or result.get('error') or 'no code'}")
        return AuthorizationCodeResult(code=result["code"], state=result.get("state"), iss=result.get("iss"))

    return OAuthClientProvider(
        server_url=SERVER,
        client_metadata=OAuthClientMetadata(
            client_name="stream-inbox sweep",
            redirect_uris=[f"http://localhost:{CALLBACK_PORT}/callback"],
        ),
        storage=FileTokenStorage(token_file),
        redirect_handler=open_browser if interactive else None,
        callback_handler=wait_for_callback if interactive else None,
    )


class Sandbar:
    """A thin wrapper that calls Sandbar MCP tools and decodes their JSON answers."""

    def __init__(self, client: Client) -> None:
        self.client = client

    async def call(self, name: str, **args) -> dict:
        result = await self.client.call_tool(name, args)
        if getattr(result, "isError", False) or getattr(result, "is_error", False):
            raise click.ClickException(f"Sandbar {name} failed: {self._text(result)[:300]}")
        data = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
        if not data:
            data = json.loads(self._text(result) or "{}")
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            data = json.loads(data["result"])
        return data

    @staticmethod
    def _text(result) -> str:
        return "".join(getattr(c, "text", "") for c in result.content)

    async def artifacts(self, kind: str) -> list[dict]:
        """Every artifact of one kind, following Sandbar's paging to the end."""
        out, before = [], None
        while True:
            args = {"type": kind, "limit": 200}
            if before is not None:
                args["before"] = before
            page = await self.call("list_artifacts", **args)
            out.extend(a for a in page.get("artifacts", []) if a.get("type") == kind)
            if not page.get("hasMore"):
                return out
            before = page.get("nextBefore")


def normalize(text: str) -> str:
    """Text reduced to lowercase words, for telling whether two captures say the same thing."""
    return " ".join(re.findall(r"[a-z0-9']+", text.lower()))


def note_text(artifact: dict) -> str:
    """A Note's body as plain text from its content blocks."""
    return "\n".join(b.get("text", "") for b in artifact.get("content", []) if isinstance(b, dict)).strip()


def in_vault(text: str, bodies: set[str]) -> bool:
    """True when a Note's text is already in one of the vault's notes. The webhook keeps what was
    said ("All right, so mental note...") and Sandbar keeps a tidied Note ("Mental note..."), so a
    Note counts as present when its words appear inside a vault note, or most of them match."""
    words = normalize(text)
    if not words:
        return True
    if words in bodies or any(words in body or (len(body) > 20 and body in words) for body in bodies):
        return True
    mine = set(words.split())
    return any(len(mine & set(body.split())) / len(mine) >= 0.85 for body in bodies)


def vault_bodies(notes_dir: Path) -> set[str]:
    """The normalized body of every note already in the vault's stream notes."""
    bodies = set()
    for path in notes_dir.glob("*.md"):
        text = path.read_text(errors="replace")
        if text.startswith("---"):
            parts = text.split("---", 2)
            text = parts[2] if len(parts) == 3 else text
        text = text.split("\n## Stream replied", 1)[0]
        bodies.add(normalize(text))
    return bodies


def safe_name(title: str) -> str:
    """A List title usable as a file name."""
    return re.sub(r'[\\/:*?"<>|]+', "-", title).strip() or "Untitled"


class Ledger:
    """Sandbar item ids already copied into the vault, so a failed delete never copies twice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.ids = set(json.loads(path.read_text()))
        except (OSError, ValueError):
            self.ids = set()

    def add(self, item_id: str) -> None:
        self.ids.add(item_id)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.ids)))
        os.replace(tmp, self.path)


def append_line(path: Path, line: str, header: str) -> None:
    """Append one line to a markdown file, creating it with a header, and flush it to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a") as f:
        if new:
            f.write(header)
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


async def sweep_lists(sb: Sandbar, lists_dir: Path, ledger: Ledger, zone: ZoneInfo, dry_run: bool,
                      pending: PendingItems | None = None) -> tuple[int, int]:
    """Copy every List item into the vault and delete it from Sandbar; returns (moved, kept).

    With `pending`, each item not yet done is also noted there, before the delete, to be filed as a task.
    """
    moved = kept = 0
    now = time.time()
    for summary in await sb.artifacts("list"):
        lst = await sb.call("get_artifact", artifact_id=summary["id"])
        title = lst.get("title") or "Untitled"
        target = lists_dir / f"{safe_name(title)}.md"
        header = f"---\nsource: stream\nsandbar_list: {lst['id']}\ntags: [stream, list]\n---\n# {title}\n\n"
        for item in [c for c in lst.get("content", []) if c.get("type") == "list_item"]:
            remind = item.get("remindAtUnixTs")
            if remind and remind > now and not item.get("checked"):
                kept += 1
                continue
            stamp = datetime.now(zone).strftime("%Y-%m-%d")
            extra = f" (reminder {datetime.fromtimestamp(remind, zone):%Y-%m-%d %H:%M})" if remind else ""
            line = f"- [{'x' if item.get('checked') else ' '}] {item.get('item', '').strip()}{extra} <!-- {stamp} sandbar:{item['id']} -->"
            if dry_run:
                click.echo(f"would move {title!r} item: {item.get('item')!r}")
                moved += 1
                continue
            if item["id"] not in ledger.ids:
                append_line(target, line, header)
                task = pending_from(item, zone) if pending is not None else None
                if task:
                    pending.add(item["id"], task)
                ledger.add(item["id"])
            fresh = await sb.call("get_artifact", artifact_id=lst["id"])
            await sb.call("update_list_item", artifact_id=lst["id"], expected_last_update_ts=fresh["lastUpdateUnixTs"],
                          action="delete", item_id=item["id"])
            moved += 1
    return moved, kept


def sweep_notes(web: WebSession, notes_dir: Path, zone: ZoneInfo, dry_run: bool) -> tuple[int, int, int]:
    """Delete each vaulted Note from Sandbar through the web backend; returns (removed, copied, waiting).

    Notes go through Sandbar's web backend, not the MCP (which cannot delete Notes), so note
    cleanup does not depend on the MCP sign-in. The delete is the same call the web app's own
    "Delete Note" makes. A Note the webhook missed is copied into the vault first, so nothing is
    removed before it is safely in the vault, and a Note is left alone until the grace period
    passes since its last change.
    """
    have = vault_bodies(notes_dir)
    removed = copied = waiting = 0
    now = time.time()
    for note in web.notes():
        changed = note.get("lastUpdateUnixTs") or note.get("createdUnixTs") or now
        if now - changed < NOTE_GRACE_SECONDS:
            waiting += 1
            continue
        text = note_text(note)
        if not text.strip():
            continue
        if not in_vault(text, have):
            created = note.get("createdUnixTs") or changed
            name = f"{datetime.fromtimestamp(created, zone):%Y-%m-%d-%H%M}-sb{re.sub(r'[^A-Za-z0-9]', '', note['id'])[:8]}"
            body = (f"---\ncreated: {datetime.fromtimestamp(created, zone):%Y-%m-%dT%H:%M}\nsource: stream\n"
                    f"capture_id: {note['id']}\ntags: [stream, capture]\n---\n{text}\n")
            if dry_run:
                click.echo(f"would copy note missing from the vault: {text[:70]!r}")
            else:
                (notes_dir / f"{name}.md").write_text(body)
                have.add(normalize(text))
            copied += 1
        if dry_run:
            click.echo(f"would delete from Sandbar: {text[:70]!r}")
        else:
            web.delete_entry(note["id"])
        removed += 1
    return removed, copied, waiting


async def run(token_file: Path, interactive: bool, body) -> None:
    """Open an MCP session with Sandbar and run one coroutine against it."""
    auth = oauth_provider(token_file, interactive)
    async with httpx2.AsyncClient(auth=auth, timeout=httpx2.Timeout(30.0, read=120.0)) as http:
        async with Client(streamable_http_client(SERVER, http_client=http)) as client:
            await body(Sandbar(client))


@click.group()
def main() -> None:
    """Empty Sandbar Stream into the vault through Sandbar's MCP server."""


@main.command()
def login() -> None:
    """Sign in to Sandbar in a browser once and save the sign-in for the unattended sweep."""
    token_file = state_dir() / "oauth.json"

    async def check(sb: Sandbar) -> None:
        folders = (await sb.call("list_folders")).get("folders", [])
        click.echo(f"Signed in. Sandbar has {len(folders)} Folder(s). Saved to {token_file}")

    asyncio.run(run(token_file, True, check))


@main.command()
@click.option("--vault", envvar="STREAM_VAULT", required=True, type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--folder", envvar="STREAM_FOLDER", default="stream", show_default=True)
@click.option("--timezone", envvar="TZ", default="America/Los_Angeles", show_default=True)
@click.option("--dry-run", is_flag=True, help="Show what would move without changing anything.")
@click.option("--task-tool", envvar="TASK_TOOL", default="", help="Command that files tasks, e.g. pronto-task. Without it, List items stay in the vault.")
def sweep(vault: Path, folder: str, timezone: str, dry_run: bool, task_tool: str) -> None:
    """Delete vaulted Notes from Sandbar (web backend) and move List items into the vault (MCP).

    Notes and Lists are swept independently so a failure of one sign-in never blocks the other:
    Notes go through the Firebase web backend, Lists through the MCP. With a task tool, a List item
    that is not an echo of a ring Note is then filed as a task.
    """
    zone = ZoneInfo(timezone)
    base = vault / folder
    skipped: list[str] = []

    try:
        web = WebSession(WebCreds(state_dir() / "firebase.json"))
        removed, copied, waiting = sweep_notes(web, base / "notes", zone, dry_run)
        verb = "Would delete" if dry_run else "Deleted"
        click.echo(f"{verb} {removed} Note(s) from Sandbar "
                   f"({copied} copied in because the webhook missed them, {waiting} waiting out the grace period).")
    except FirebaseError as exc:
        click.echo(f"Notes skipped: {exc.message} Re-auth with 'dictation-sweep login'.", err=True)
        skipped.append("Notes")

    ledger = Ledger(state_dir() / "swept-items.json")
    pending = PendingItems(state_dir() / "pending-tasks.json") if task_tool else None

    async def body(sb: Sandbar) -> None:
        moved, kept = await sweep_lists(sb, base / "lists", ledger, zone, dry_run, pending)
        verb = "Would move" if dry_run else "Moved"
        click.echo(f"{verb} {moved} List item(s) ({kept} kept for future reminders).")

    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    try:
        asyncio.run(run(state_dir() / "oauth.json", False, body))
    except Exception as exc:
        click.echo(f"List items skipped: Sandbar MCP sign-in failed. Re-auth with 'stream-sweep login'. "
                   f"({type(exc).__name__})", err=True)
        skipped.append("List items")

    stuck = 0
    if pending is not None and not dry_run:
        try:
            file_pending(pending, TaskTool(task_tool), base / "notes", zone, time.time(), click.echo)
        except TaskToolError as exc:
            stuck = overdue(pending, time.time())
            click.echo(f"Tasks not filed, will retry: {exc}", err=True)

    # Notes and Lists are attempted independently, but a skipped step still fails the run so the
    # watchdog notices and notifies.
    if skipped:
        raise SystemExit(f"stream-sweep: {' and '.join(skipped)} skipped; re-auth needed.")
    if stuck:
        raise SystemExit(f"stream-sweep: {stuck} List item(s) have waited over an hour to be filed as tasks.")
