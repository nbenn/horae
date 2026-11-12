import json
from datetime import date

import pytest

from horae import drafts
from horae.ai import assign as ai

pytestmark = pytest.mark.usefixtures("clean_drafts")
MON = date(2026, 3, 2)


def test_system_prompt_falls_back_to_shipped_conventions():
    s = ai.system()  # the tests' config has no ai-conventions.md
    assert "{conventions}" not in s
    assert 'Typical\n  names: "parser: error recovery"' in s


def test_needs_ai_scopes():
    tue = "2026-03-03T09:00:00+01:00"
    meeting = dict(kind="meeting", list_id="L1", task_id="T2", task="Meetings", start=tue)
    work = dict(kind="work", list_id="L1", task_id=None, task="parser", start=tue)
    empty = dict(kind="work", list_id=None, task_id=None, task=None, start=tue)
    assert not ai.needs_ai(meeting, "all") and ai.needs_ai(work, "all") and ai.needs_ai(empty, "all")
    assert not ai.needs_ai(work, "gaps") and ai.needs_ai(empty, "gaps")
    assert not ai.needs_ai(dict(work, task_source="user"), "all")
    assert not ai.needs_ai(dict(work, clickup_id="x"), "all")
    assert not ai.needs_ai(work, "all", locked={"2026-03-03"})


def test_request_carries_evidence_but_no_window_titles():
    d = drafts.load(MON)
    blocks, payload = ai.build_request(d, "all")
    items = {i["id"]: i for i in payload["blocks"]}
    assert {b["id"] for b in blocks} == set(items)
    tue = next(i for i in payload["blocks"] if i["when"].startswith("Tue") and i["kind"] == "work")
    assert tue["claude"]["n"]["prompt"] > 0 and tue["claude"]["repos"] == ["parser"]
    assert any(i.endswith("prompt [parser]: /review pr 7") for i in tue["claude"]["items"])
    assert tue["github"]["items"] == ["10:40 commit [parser #7]: Recover from errors"]
    assert tue["github"]["n"] == {"commit": 2}
    text = json.dumps(payload)
    assert "api.py" not in text and "Editor" not in text  # ActivityWatch stays local
    # blocks without a project make every list booked in the past year a candidate
    assert {p["list_id"] for p in payload["projects"]} == {"L1", "L2", "L3"}
    assert "worked offline on slides" in " ".join(payload["notes"])


def test_assign_validates_model_output(monkeypatch):
    d = drafts.load(MON)
    blocks, _ = ai.build_request(d, "all")
    zoom = next(b for b in blocks if b["list_id"] is None)
    tue = next(b for b in blocks if b["kind"] == "work" and b["start"].startswith("2026-03-03"))
    thu = next(b for b in blocks if b["start"].startswith("2026-03-05"))

    def fake(system, user, schema):
        return schema(summary="parser and api work", assignments=[
            dict(block_id=tue["id"], list_id="L1", task_id="T1", new_task=None, reason="r1"),
            dict(block_id=thu["id"], list_id="L1", task_id="nope", new_task=None, reason="unknown id"),
            dict(block_id=zoom["id"], list_id="L3", task_id=None, new_task=" pairing ", reason="r3"),
            dict(block_id="ghost", list_id="L1", task_id="T1", new_task=None, reason="no such block"),
        ])

    monkeypatch.setattr(ai, "complete", fake)
    out, summary = ai.assign(d, "all")
    assert summary == "parser and api work"
    assert out[tue["id"]] == dict(list_id="L1", task_id="T1", task="parser", reason="r1")
    assert thu["id"] not in out and "ghost" not in out
    assert out[zoom["id"]] == dict(list_id="L3", task_id=None, task="pairing", reason="r3")

    ai.apply(d, out)
    z = next(b for b in d["blocks"] if b["start"] == zoom["start"])
    assert (z["list_id"], z["task"], z["task_source"]) == ("L3", "pairing", "ai")


def test_previous_streams_include_earlier_drafts():
    d = drafts.load(date(2026, 2, 23))  # the week before, also from raw data
    d["blocks"].append(dict(id="z", start="2026-02-26T09:00:00+01:00", end="2026-02-26T10:00:00+01:00",
                            kind="work", list_id="L1", task_id=None, task="planning"))
    drafts.save(date(2026, 2, 23), d)
    prev = ai.previous_streams(MON, {"L1"})
    names = {p["task"]: p for p in prev}
    assert names["planning"]["source"] == "draft"
    assert names["parser"]["source"] == "clickup" and names["parser"]["hours"] == 3.0
