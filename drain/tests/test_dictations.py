from zoneinfo import ZoneInfo

from stream_drain.dictations import dictation_name, render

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


def test_file_stem_is_stable_and_dated():
    assert dictation_name(_dictation(), ZONE) == "2026-12-10-1448-d33445566"


def test_render_carries_text_and_dictation_frontmatter():
    body = render(_dictation(), ZONE)
    assert "source: stream-dictation" in body
    assert "dictation_source: macos" in body
    assert "dictation_id: ABCD1234-5678-9ABC-DEF0-112233445566" in body
    assert "tags: [stream, dictation]" in body
    assert body.rstrip().endswith("Purple pelican test, delete me, one two three.")


def test_render_tolerates_a_dictation_with_no_text():
    body = render(_dictation(text=None), ZONE)
    assert body.startswith("---")
    assert body.endswith("\n")
