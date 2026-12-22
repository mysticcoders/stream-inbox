from zoneinfo import ZoneInfo

import click
import pytest
from click.testing import CliRunner

from stream_drain.dictations import Entry, entry_of, file_entries, main, parse_day, render_day

ZONE = ZoneInfo("America/Los_Angeles")

# 2026-12-10 14:48 Pacific as a Unix timestamp.
SPOKEN_AT = 1796942880


def _dictation(**extra):
    base = {
        "id": "ABCD1234-5678-9ABC-DEF0-112233445566",
        "text": "Purple pelican test, delete me, one two three.",
        "source": "macos",
        "createdUnixTs": SPOKEN_AT,
    }
    base.update(extra)
    return base


def _single(folder, stem, created, dictation_id, text):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{stem}.md").write_text(
        f"---\ncreated: {created}\nsource: stream-dictation\ndictation_id: {dictation_id}\n"
        f"dictation_source: ios\ntags: [stream, dictation]\n---\n{text}\n")


def test_entry_is_dated_in_the_vaults_zone():
    entry = entry_of(_dictation(), ZONE)
    assert entry.spoken == "2026-12-10T14:48"
    assert entry.source == "macos"


def test_entry_tolerates_a_dictation_with_no_text():
    assert entry_of(_dictation(text=None), ZONE).text == ""


def test_day_reads_back_in_spoken_order():
    late, early = Entry("2026-12-10T14:48", "b", "ios", "Two.\n\nLines."), Entry("2026-12-10T09:01", "a", "macos", "")
    body = render_day("2026-12-10", [late, early])
    assert body.index("## 09:01 (macos)") < body.index("## 14:48 (ios)")
    assert parse_day("2026-12-10", body) == [early, late]


def test_filing_twice_adds_once(tmp_path):
    entry = entry_of(_dictation(), ZONE)
    assert file_entries(tmp_path, "2026-12-10", [entry]) == 1
    assert file_entries(tmp_path, "2026-12-10", [entry]) == 0


def test_a_hand_edited_day_is_left_alone(tmp_path):
    path = tmp_path / "2026-12-10.md"
    path.write_text(render_day("2026-12-10", []) + "\nA line of my own.\n")
    before = path.read_text()
    with pytest.raises(click.ClickException):
        file_entries(tmp_path, "2026-12-10", [entry_of(_dictation(), ZONE)])
    assert path.read_text() == before


def test_fold_keeps_singles_until_told_to_remove_them(tmp_path):
    folder = tmp_path / "stream" / "dictations"
    _single(folder, "2026-12-10-0901-daaaaaaaa", "2026-12-10T09:01", "a", "First.")
    _single(folder, "2026-12-10-1448-dbbbbbbbb", "2026-12-10T14:48", "b", "Second.")
    _single(folder, "2026-12-11-0800-dcccccccc", "2026-12-11T08:00", "c", "Third.")
    kept = CliRunner().invoke(main, ["fold", "--vault", str(tmp_path)])
    assert kept.exit_code == 0 and len(list(folder.glob("*.md"))) == 5
    removed = CliRunner().invoke(main, ["fold", "--vault", str(tmp_path), "--delete"])
    assert removed.exit_code == 0, removed.output
    assert sorted(p.name for p in folder.glob("*.md")) == ["2026-12-10.md", "2026-12-11.md"]
    assert [e.text for e in parse_day("2026-12-10", (folder / "2026-12-10.md").read_text())] == ["First.", "Second."]
