import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from stream_drain.sweep import Ledger, sweep_lists
from stream_drain.tasks import OVERDUE_SECONDS, WAIT_SECONDS, Pending, PendingItems, TaskTool, TaskToolError, echoes, file_pending, overdue, pending_from, spoken

ZONE = ZoneInfo("America/Los_Angeles")
MOVED = datetime(2026, 12, 12, 12, 0, tzinfo=ZONE).timestamp()
READY = MOVED + WAIT_SECONDS


@pytest.fixture
def notes(tmp_path):
    folder = tmp_path / "notes"
    folder.mkdir()
    return folder


@pytest.fixture
def pending(tmp_path):
    return PendingItems(tmp_path / "pending.json")


@pytest.fixture
def tool(tmp_path):
    """A stand-in task command that records its calls and lists whatever open.txt holds."""
    script = tmp_path / "task"
    script.write_text(f'#!/bin/sh\nif [ "$1" = list ]; then cat "{tmp_path}/open.txt"; exit; fi\n'
                      f'printf "%s\\n" "$*" >> "{tmp_path}/calls.txt"\necho "added: it"\n')
    script.chmod(0o755)
    (tmp_path / "open.txt").write_text("")
    return TaskTool(str(script))


def _note(folder, day, text):
    (folder / f"{day}-1124-AAAA.md").write_text(f"---\nsource: stream\n---\n{text}\n")


def _calls(tmp_path):
    path = tmp_path / "calls.txt"
    return path.read_text().splitlines() if path.exists() else []


def test_an_item_nobody_heard_is_filed_once(tmp_path, notes, pending, tool):
    pending.add("i1", Pending("Get a seat binder", "2026-12-13", MOVED))
    file_pending(pending, tool, notes, ZONE, READY, print)
    file_pending(pending, tool, notes, ZONE, READY, print)
    assert _calls(tmp_path) == ["add --source stream-list:i1 --due 2026-12-13 -- Get a seat binder"]
    assert not PendingItems(pending.path).items


def test_an_item_waits_for_the_topics_job(tmp_path, notes, pending, tool):
    pending.add("i1", Pending("Get a seat binder", "", MOVED))
    file_pending(pending, tool, notes, ZONE, READY - 1, print)
    assert not _calls(tmp_path) and pending.items


def test_an_echo_of_a_recent_ring_note_is_left_alone(tmp_path, notes, pending, tool):
    _note(notes, "2026-12-12", "All right, black beans, shredded cheese, uncooked tortilla, lat tortilla.")
    pending.add("i1", Pending("Uncooked tortillas", "", MOVED))
    file_pending(pending, tool, notes, ZONE, READY, print)
    assert not _calls(tmp_path) and not pending.items


def test_an_old_note_does_not_swallow_a_new_item(tmp_path, notes, pending, tool):
    _note(notes, "2026-12-01", "I should call Mom about the trip.")
    pending.add("i1", Pending("Call Mom", "", MOVED))
    file_pending(pending, tool, notes, ZONE, READY, print)
    assert len(_calls(tmp_path)) == 1


def test_an_open_task_is_not_filed_again(tmp_path, notes, pending, tool):
    (tmp_path / "open.txt").write_text("Home / Errands | Get a seat binder. | 2026-12-20 | \n")
    pending.add("i1", Pending("Get a seat binder", "", MOVED))
    file_pending(pending, tool, notes, ZONE, READY, print)
    assert not _calls(tmp_path) and not pending.items


def test_an_outage_keeps_the_item(tmp_path, notes, pending):
    pending.add("i1", Pending("Get a seat binder", "", MOVED))
    with pytest.raises(TaskToolError):
        file_pending(pending, TaskTool(str(tmp_path / "missing")), notes, ZONE, READY, print)
    assert PendingItems(pending.path).items
    assert overdue(pending, READY) == 0
    assert overdue(pending, MOVED + OVERDUE_SECONDS) == 1


def test_done_and_empty_items_are_not_tasks():
    assert pending_from({"item": "Black beans", "checked": True}, ZONE) is None
    assert pending_from({"item": " "}, ZONE) is None
    assert pending_from({"item": "Pay rent", "remindAtUnixTs": MOVED}, ZONE).due == "2026-12-12"


def test_wording_is_compared_without_case_or_plurals():
    assert echoes("Send Joaquin $60 for the Stater Brothers bill", [spoken("Send Joaquin $60 from for the Stater Brothers Bill.")])
    assert not echoes("Get a seat binder", [spoken("Put new toilet paper in the master bathroom.")])


def test_words_scattered_through_a_long_note_are_not_an_echo():
    note = "Ask them about the stream. " + "Something else entirely was said here. " * 5 + "I want to get going, you know."
    assert not echoes("Ask Stream to get to know you", [spoken(note)])


def test_the_sweep_notes_an_item_before_deleting_it(tmp_path, pending):
    class Sandbar:
        async def artifacts(self, kind):
            return [{"id": "L"}]

        async def call(self, name, **args):
            if name == "update_list_item":
                assert args["item_id"] in json.loads(pending.path.read_text())
            return {"id": "L", "title": "Other Items", "lastUpdateUnixTs": 1,
                    "content": [{"type": "list_item", "id": "i1", "item": "Get a seat binder"}]}

    moved = asyncio.run(sweep_lists(Sandbar(), tmp_path / "lists", Ledger(tmp_path / "swept.json"), ZONE, False, pending))
    assert moved == (1, 0)
    assert pending.items["i1"].title == "Get a seat binder"
