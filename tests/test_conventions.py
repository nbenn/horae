"""Structured booking conventions (config/conventions.toml): validation, and
that the suggestion pass, tidy and the AI step all follow them."""

import os
from datetime import date

import pytest

from horae import conventions, drafts
from horae.ai import assign as ai
from horae.config import Projects
from horae.passes import suggest
from horae.passes.tidy import tidy

from .conftest import CONFIG, MONDAY, at

MON = date.fromisoformat(MONDAY)
FILE = os.path.join(CONFIG, "conventions.toml")


@pytest.fixture
def rules(clean_drafts):
    """Write config/conventions.toml for one test."""
    def write(text):
        with open(FILE, "w") as f:
            f.write(text)
    yield write
    if os.path.exists(FILE):
        os.remove(FILE)


def parse(text):
    import tomllib
    return conventions.parse(tomllib.loads(text), Projects())


# --- validation ------------------------------------------------------------

@pytest.mark.parametrize("text, msg", [
    ("[tasks]\ngranularity = 'week'", "tasks.granularity: Input should be"),
    ("[tasks]\ngranuarity = 'repo'", "tasks.granuarity: unknown key"),
    ("[projects.nope]\ngranularity = 'repo'", "projects.nope: not a project in projects.toml"),
    ("[projects.acme]\ngranularity = 'project'", 'granularity "project" needs `task`'),
    ("[projects.acme]\ngranularity = 'repo'\nname = 'dev'", 'needs {repo} in the name'),
    ("[projects.acme]\ngranularity = 'repo'\nname = '{repo} {topic}'", "can't be named by {topic}"),
    ("[projects.acme]\ngranularity = 'issue'\nname = '{repo}'", 'needs {topic} in the name'),
    ("[tasks]\nname = '{branch}'", "unknown placeholder(s) branch"),
    ("[blocks]\nmin_hours = 3", "min_hours <= max_hours"),
    ("[blocks]\nmax_hours = 2.2", "multiple of 0.5"),
    ("[[meetings]]\ntitle = 'x'\ntask = 'y'\nproject = 'nope'", "meetings.0.project: 'nope'"),
    ("[[meetings]]\ntitle = 'x'", "meetings.0.task: Field required"),
])
def test_validation_names_file_and_key(text, msg):
    with pytest.raises(conventions.ConventionsError) as e:
        parse(text)
    assert msg in str(e.value) and str(e.value).startswith("conventions.toml: ")


def test_load_reports_toml_errors(rules):
    rules("[tasks\n")
    with pytest.raises(conventions.ConventionsError, match="conventions.toml"):
        conventions.load()


def test_without_the_file_there_are_no_rules():
    c = conventions.load()
    assert c.rules("acme").granularity == "stream" and c.prompt(Projects()) == ""
    assert c.blocks.max_hours == 2.5
    s = ai.system()  # the free text alone, as before
    assert "Binding rules" not in s and "{rules}" not in s


def test_effective_rules_merge_defaults():
    c = parse("[tasks]\ngranularity = 'stream'\nname = '{repo}: {topic}'\n"
              "[projects.acme]\ngranularity = 'repo'\n"
              "[projects.internal]\ngranularity = 'project'\ntask = 'Ops'\n")
    assert c.rules("acme").name == "{repo}"  # the stream template doesn't carry over
    assert c.rules(None).name == "{repo}: {topic}"
    assert c.task_for("acme", ["parser"]) == "parser"
    assert c.task_for("internal", ["x"]) == "Ops"
    assert c.task_for(None, ["parser"]) is None  # streams are the AI's call
    assert c.new_name(None, "parser", "#7") == "parser: #7"
    assert c.new_name(None, "parser") == "parser"  # template needs a topic


# --- suggestion pass ----------------------------------------------------------

def blocks(week, day, kind):
    return [b for d in week if d["date"] == day for b in d["blocks"] if b["kind"] == kind]


def test_suggest_follows_granularity_naming_and_meeting_rules(rules):
    rules("[projects.acme]\ngranularity = 'issue'\nname = '{project} {repo}{topic}'\n"
          "[[meetings]]\ntitle = 'acme sync'\ntask = 'Weekly'\n"
          "[[meetings]]\ntitle = 'Pairing*'\nproject = 'internal'\ntask = 'Pairing'\n")
    week = suggest.build(MON)
    tue = blocks(week, "2026-03-03", "work")[0]
    assert (tue["task"], tue["task_id"], tue["new_task"]) == ("ACME parser#7", None, True)
    thu = blocks(week, "2026-03-05", "work")[0]
    assert thu["task"] == "ACME api#3"
    # a meeting rule wins over the booking history (which says "Meetings")
    sync = blocks(week, "2026-03-03", "meeting")[0]
    assert (sync["task"], sync["task_id"], sync["list_id"]) == ("Weekly", None, "L1")
    # and puts a meeting nothing else maps into its project
    pair = blocks(week, "2026-03-04", "meeting")[0]
    assert (pair["project"], pair["list_id"], pair["task"]) == ("internal", "L2", "Pairing")


def test_suggest_project_granularity_reuses_existing_task(rules):
    rules("[projects.acme]\ngranularity = 'project'\ntask = 'PARSER'\n")
    tue = blocks(suggest.build(MON), "2026-03-03", "work")[0]
    assert (tue["task_id"], tue["new_task"]) == ("T1", False)  # names match in any case


def test_suggest_block_lengths(rules):
    rules("[blocks]\nmin_hours = 0.5\nmax_hours = 1.0\nmerge_max_hours = 1.5\n")
    tue = blocks(suggest.build(MON), "2026-03-03", "work")
    assert [(b["start"], b["end"]) for b in tue] == [(at(3, "09:00"), at(3, "10:00")),
                                                     (at(3, "10:00"), at(3, "11:00"))]
    # tidy joins them up to merge_max_hours only
    d = dict(monday=MONDAY, blocks=[
        dict(id=str(i), kind="work", list_id="L1", task="t", repos=[],
             start=b["start"].isoformat(), end=b["end"].isoformat()) for i, b in enumerate(tue)])
    assert len(tidy(d)["blocks"]) == 2
    assert len(tidy(d, cap=2.0)["blocks"]) == 1


# --- AI step ------------------------------------------------------------------

def test_ai_prompt_carries_the_rules(rules):
    rules("[projects.acme]\ngranularity = 'repo'\n"
          "[[meetings]]\ntitle = 'Pairing*'\ntask = 'Pairing'\n")
    s = ai.system()
    assert 'ACME (list_id L1): one task per repository; name tasks like "{repo}".' in s
    assert 'Meetings titled like "Pairing*": task "Pairing".' in s
    assert 'Typical\n  names: "parser: error recovery"' in s  # the free text stays


def test_ai_assigns_ruled_blocks_itself_and_corrects_the_model(rules, monkeypatch):
    d = drafts.load(MON)  # built without rules: Thu "api" is a new task
    rules("[projects.acme]\ngranularity = 'repo'\nname = '{repo} work'\n"
          "[[meetings]]\ntitle = 'Pairing*'\ntask = 'Pairing'\n")
    blocks_, payload = ai.build_request(d, "all")
    # work blocks of ACME are fixed by the rule; only the unmapped call is asked
    assert [b["title"] for b in blocks_] == ["Pairing (2 participants)"]
    assert {t["task"] for t in payload["this_week_fixed"]} >= {"parser work", "api work"}
    zoom = blocks_[0]
    seen = {}

    def fake(system, user, schema):
        seen["system"] = system
        return schema(summary="s", assignments=[
            dict(block_id=zoom["id"], list_id="L3", task_id=None, new_task="calls", reason="r")])

    monkeypatch.setattr(ai, "complete", fake)
    out, _ = ai.assign(d, "all")
    assert "one task per repository" in seen["system"]
    assert out[zoom["id"]]["task"] == "Pairing" and out[zoom["id"]]["list_id"] == "L3"
    assert "(model: r)" in out[zoom["id"]]["reason"]
    tue = next(b for b in d["blocks"] if b["start"].startswith("2026-03-03") and b["kind"] == "work")
    assert out[tue["id"]]["task"] == "parser work" and out[tue["id"]]["source"] == "convention"
    ai.apply(d, out)
    assert next(b for b in d["blocks"] if b["id"] == tue["id"])["task_source"] == "convention"


def test_ai_skips_the_model_when_rules_fix_everything(rules, monkeypatch):
    d = drafts.load(MON)
    rules("[tasks]\ngranularity = 'project'\ntask = 'parser'\n"
          "[[meetings]]\ntitle = 'Pairing*'\nproject = 'acme'\ntask = 'Pairing'\n")
    for b in d["blocks"]:
        if b["kind"] == "meeting" and not b["list_id"]:
            b["list_id"] = "L1"
    monkeypatch.setattr(ai, "complete", lambda *a: pytest.fail("model called"))
    out, summary = ai.assign(d, "all")
    tue = next(b for b in d["blocks"] if b["start"].startswith("2026-03-03") and b["kind"] == "work")
    assert out[tue["id"]]["task_id"] == "T1"  # the existing task of that name
    assert "booking conventions" in summary
