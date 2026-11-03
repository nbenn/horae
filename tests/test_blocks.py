from datetime import timedelta

from horae.blocks import block_day, resolve_overlaps, snap, split_block

from .conftest import at


def test_snap_to_half_hours():
    assert snap(at(3, "09:10"), at(3, "09:50")) == (at(3, "09:00"), at(3, "10:00"))
    # exactly between two grid points: start earlier, end later
    assert snap(at(3, "09:15"), at(3, "09:45")) == (at(3, "09:00"), at(3, "10:00"))
    # never shorter than one slot
    assert snap(at(3, "09:02"), at(3, "09:08")) == (at(3, "09:00"), at(3, "09:30"))


def test_split_block_into_equal_parts_up_to_max():
    parts = split_block(at(3, "09:00"), at(3, "15:00"))
    assert len(parts) == 3
    assert all(e - s == timedelta(hours=2) for s, e in parts)
    assert parts[0][0] == at(3, "09:00") and parts[-1][1] == at(3, "15:00")
    assert split_block(at(3, "09:00"), at(3, "09:00")) == []


def block(s, e, kind="work", **kw):
    return dict(start=s, end=e, kind=kind, **kw)


def overlaps(blocks):
    spans = sorted((b["start"], b["end"]) for b in blocks)
    return any(b[0] < a[1] for a, b in zip(spans, spans[1:]))


def test_meeting_beats_work_and_work_is_split_around_it():
    work = block(at(3, "09:00"), at(3, "12:00"), title="w")
    meeting = block(at(3, "10:00"), at(3, "10:30"), kind="meeting", title="m")
    flags = []
    out = resolve_overlaps([work, meeting], flags)
    assert not overlaps(out)
    assert meeting in out
    assert [(b["start"], b["end"]) for b in out if b["kind"] == "work"] == [
        (at(3, "09:00"), at(3, "10:00")), (at(3, "10:30"), at(3, "12:00"))]
    assert flags and "trimmed 'w'" in flags[0]


def test_submitted_and_locked_beat_meetings():
    sub = block(at(3, "10:00"), at(3, "11:00"), clickup_id="x")
    meeting = block(at(3, "10:30"), at(3, "11:30"), kind="meeting")
    out = resolve_overlaps([meeting, sub])
    assert sub in out
    assert [(b["start"], b["end"]) for b in out if b is not sub] == [(at(3, "11:00"), at(3, "11:30"))]

    locked = block(at(3, "10:00"), at(3, "11:00"))
    out = resolve_overlaps([meeting, locked], locked={"2026-03-03"})
    assert locked in out and not overlaps(out)


def test_short_work_leftovers_are_dropped_meetings_kept():
    work = block(at(3, "10:00"), at(3, "11:15"))
    meeting = block(at(3, "10:00"), at(3, "11:00"), kind="meeting")
    out = resolve_overlaps([work, meeting], [])
    assert out == [meeting]  # 15 minutes left of the work block: dropped


def test_untouched_blocks_stay_identical_and_iso_strings_stay_strings():
    a = dict(start="2026-03-03T09:00:00+01:00", end="2026-03-03T10:00:00+01:00", kind="work", id="a")
    b = dict(start="2026-03-03T09:30:00+01:00", end="2026-03-03T11:00:00+01:00", kind="work", id="b")
    out = resolve_overlaps([a, b])
    assert out[0] is a
    assert out[1]["start"] == "2026-03-03T10:00:00+01:00" and out[1]["id"] == "b"


def test_block_day_uses_local_time():
    assert block_day(dict(start="2026-03-02T23:30:00+00:00")) == "2026-03-03"
