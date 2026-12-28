"""Send Stream List items on to a task list, so a reminder does not end its life in a vault file.

Sandbar often puts one spoken sentence in two places: a Note, and an item on a List. The Note
reaches the vault through stream-drain, where the stream-topics job decides whether it is a task.
An item that echoes a recent Note is therefore left to that job, and only an item nobody else has
heard is filed here. Each one waits first, so the Note has time to arrive and be read.

Tasks are filed through a command with the interface of `pronto-task` (`list` and `add`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

WAIT_SECONDS = 15 * 60
OVERDUE_SECONDS = 60 * 60
ECHO_DAYS = 2


class TaskToolError(Exception):
    """The task command could not be run, or it refused."""


@dataclass(frozen=True)
class Pending:
    """A List item that has reached the vault and not yet been filed or left to the topics job."""

    title: str
    due: str
    moved: float


class PendingItems:
    """The items still to be decided on, kept on disk so a restart or an outage loses none."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.items = {key: Pending(**value) for key, value in json.loads(path.read_text()).items()}
        except FileNotFoundError:
            self.items = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({key: asdict(item) for key, item in self.items.items()}))
        os.replace(tmp, self.path)

    def add(self, item_id: str, item: Pending) -> None:
        self.items[item_id] = item
        self._save()

    def remove(self, item_id: str) -> None:
        del self.items[item_id]
        self._save()


def spoken(text: str) -> list[str]:
    """The words of a text in order, lowercase and without a plural s, for comparing transcriptions."""
    return [word[:-1] if len(word) > 3 and word.endswith("s") else word
            for word in re.findall(r"[a-z0-9]+", text.lower().replace("'", ""))]


def echoes(title: str, notes: list[list[str]]) -> bool:
    """True when nearly all of an item's words were said close together in one of these Notes.

    Close together matters: a long Note holds most common words somewhere, and would pass for the
    source of an item it never mentioned.
    """
    mine = set(spoken(title))
    if not mine:
        return False
    span = len(spoken(title)) * 2
    return any(len(mine & set(note[start:start + span])) / len(mine) >= 0.85
               for note in notes for start in range(max(1, len(note) - span + 1)))


def notes_near(notes_dir: Path, moved: float, zone: ZoneInfo) -> list[list[str]]:
    """The words of each ring Note spoken in the days before an item moved.

    Older Notes are left out: a short item such as "Call Mom" would match one of them by chance,
    and an item wrongly taken for an echo is never filed.
    """
    day = datetime.fromtimestamp(moved, zone)
    first = f"{day - timedelta(days=ECHO_DAYS):%Y-%m-%d}"
    found = []
    for path in notes_dir.glob("*.md"):
        if path.name[:10] >= first:
            text = path.read_text(errors="replace")
            body = text.split("---\n", 2)[-1] if text.startswith("---") else text
            found.append(spoken(body.split("\n## Stream replied", 1)[0]))
    return found


class TaskTool:
    """The task command, called the way the other unattended jobs call it."""

    def __init__(self, command: str) -> None:
        self.command = command

    def _run(self, *args: str) -> str:
        try:
            done = subprocess.run([self.command, *args], capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TaskToolError(str(exc)) from exc
        if done.returncode:
            raise TaskToolError((done.stderr or done.stdout).strip()[:300])
        return done.stdout

    def open_titles(self) -> list[list[str]]:
        """The words of every open task's title."""
        rows = [line.split(" | ") for line in self._run("list").splitlines()]
        return [spoken(" | ".join(row[1:-2])) for row in rows if len(row) >= 4]

    def add(self, item_id: str, item: Pending) -> str:
        """File one item; its id is the source, so asking again adds nothing."""
        due = ["--due", item.due] if item.due else []
        return self._run("add", "--source", f"stream-list:{item_id}", *due, "--", item.title).strip()


def file_pending(pending: PendingItems, tool: TaskTool, notes_dir: Path, zone: ZoneInfo, now: float,
                 say: Callable[[str], None]) -> None:
    """Decide every item that has waited long enough: file it, or leave it to whoever has it already."""
    ready = {key: item for key, item in pending.items.items() if now - item.moved >= WAIT_SECONDS}
    if not ready:
        return
    titles = tool.open_titles()
    for item_id, item in ready.items():
        if echoes(item.title, notes_near(notes_dir, item.moved, zone)):
            say(f"left to stream-topics, it was a ring note: {item.title}")
        elif spoken(item.title) in titles:
            say(f"already an open task: {item.title}")
        else:
            say(tool.add(item_id, item))
            titles.append(spoken(item.title))
        pending.remove(item_id)


def overdue(pending: PendingItems, now: float) -> int:
    """How many items have waited so long that the task command must be failing."""
    return sum(now - item.moved >= OVERDUE_SECONDS for item in pending.items.values())


def pending_from(item: dict, zone: ZoneInfo) -> Pending | None:
    """A Sandbar List item as something to file, or None when it is done or empty."""
    title = " ".join((item.get("item") or "").split())
    if item.get("checked") or not title:
        return None
    remind = item.get("remindAtUnixTs")
    due = f"{datetime.fromtimestamp(remind, zone):%Y-%m-%d}" if remind else ""
    return Pending(title, due, time.time())
