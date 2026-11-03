from datetime import date

import pytest

from horae import drafts, storage
from horae.passes.tidy import tidy

pytestmark = pytest.mark.usefixtures("clean_drafts")
MON = date(2026, 3, 2)


def test_first_load_creates_and_stores_draft():
    d = drafts.load(MON)
    assert d["monday"] == "2026-03-02" and d["blocks"]
    assert d["suggested"] == d["blocks"]
    assert storage.load().read("2026-03-02") == d
    assert drafts.load(MON) == d  # second load reads it back


def test_overlapping_edits_are_refused():
    d = drafts.load(MON)
    a, b = d["blocks"][:2]
    with pytest.raises(RuntimeError, match="overlapping"):
        drafts.update_blocks(MON, [dict(a, end=b["end"])] + d["blocks"][1:])
    with pytest.raises(RuntimeError, match="ends before"):
        drafts.update_blocks(MON, [dict(a, end=a["start"])] + d["blocks"][1:])


def test_frozen_blocks_ignore_changes():
    d = drafts.load(MON)
    d["blocks"][0]["clickup_id"] = "sent"
    drafts.save(MON, d)
    moved = [dict(b, task="renamed") for b in d["blocks"]]
    out = drafts.update_blocks(MON, moved)
    sent = next(b for b in out["blocks"] if b.get("clickup_id"))
    assert sent["task"] != "renamed"
    assert all(b["task"] == "renamed" for b in out["blocks"] if not b.get("clickup_id"))


def test_locked_day_survives_regenerate_and_edits():
    d = drafts.load(MON)
    tue = [b for b in d["blocks"] if b["start"].startswith("2026-03-03")]
    d = drafts.set_lock(MON, "2026-03-03", True)
    drafts.update_blocks(MON, [b for b in d["blocks"] if b not in tue])  # try deleting them
    d = drafts.load(MON, regenerate=True)
    assert [b for b in d["blocks"] if b["start"].startswith("2026-03-03")] == tue
    assert d["locked_days"] == ["2026-03-03"]
    d = drafts.set_lock(MON, "2026-03-03", False)
    assert d["locked_days"] == []


def test_reading_repairs_a_broken_draft():
    d = drafts.load(MON)
    a = next(b for b in d["blocks"] if b["kind"] == "work")
    clash = dict(a, id="clash", kind="meeting", title="clash")
    d["blocks"].append(clash)
    storage.load().write("2026-03-02", d)  # bypassing the checks
    fixed = drafts.read("2026-03-02")
    drafts.check_invariants(fixed)
    assert any(f.startswith("repaired:") for day in fixed["days"] for f in day["flags"])


def work(id, s, e, task="t", **kw):
    return dict(id=id, start=f"2026-03-03T{s}:00+01:00", end=f"2026-03-03T{e}:00+01:00",
                kind="work", list_id="L1", task_id=None, task=task, repos=[], **kw)


def test_tidy_merges_up_to_cap_and_splits_longer():
    d = dict(blocks=[work("a", "08:00", "10:00"), work("b", "10:00", "12:00"),
                     work("c", "12:00", "14:00"), work("d", "14:00", "15:00", task="other")])
    out = tidy(d)["blocks"]
    assert [(b["start"][11:16], b["end"][11:16], b["task"]) for b in out] == [
        ("08:00", "12:00", "t"), ("12:00", "14:00", "t"), ("14:00", "15:00", "other")]
    long = dict(blocks=[work("x", "08:00", "19:00")])
    parts = tidy(long)["blocks"]
    assert [(b["start"][11:16], b["end"][11:16]) for b in parts] == [
        ("08:00", "12:00"), ("12:00", "15:30"), ("15:30", "19:00")]
    assert len({b["id"] for b in parts}) == len(parts)


def test_tidy_leaves_locked_days_alone():
    d = dict(blocks=[work("a", "08:00", "10:00"), work("b", "10:00", "12:00")],
             locked_days=["2026-03-03"])
    assert len(tidy(d)["blocks"]) == 2
