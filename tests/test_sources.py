from datetime import date, timedelta

import pytest

from horae import sources
from horae.config import Projects
from horae.sources import Source, instantiate
from horae.sources.claude import prompt_text, task_dir

from .conftest import at


def by_name():
    return {s.name: s for s in sources.load()}


def test_sources_load_in_config_order():
    assert [s.name for s in sources.load()] == [
        "claude", "github", "gcal", "zoom", "activitywatch", "notes", "editor"]


def test_external_source_by_module_path():
    s = instantiate("horae.sources:Source", "mine", flag=1)
    assert isinstance(s, Source) and s.name == "mine" and s.opts == {"flag": 1}
    assert s.evidence(None) == [] and s.presence(None, None, None) is None
    with pytest.raises(NotImplementedError):
        s.collect("2026-01-01", "2026-01-02")


def test_projects_match_repos_workspaces_calendar():
    p = Projects()
    assert p.repo("acme/parser") == "acme"
    assert p.repo("parser") is None           # bare name vs "acme/*": no match
    assert p.workspace("dev") == "acme"
    assert p.calendar("acme sync") == "acme"  # case-insensitive
    assert p.calendar("Team weekly") == "internal"
    assert p.list_id("acme") == "L1" and p.by_list("L2") == "internal"


def test_claude_evidence_and_description():
    src = by_name()["claude"]
    evs = src.evidence(Projects())
    assert evs and all(e["repo"] == "parser" and e["project"] == "acme" for e in evs)
    assert all(e["source"] == "claude" for e in evs)
    d = src.describe(sorted(evs, key=lambda e: e["t"]))
    assert d["n_prompts"] == len(d["prompts"]) == 25
    assert any("[parser] /review pr 7" in p for p in d["prompts"])
    assert d["dirs"] == ["parser"]


def test_claude_helpers():
    assert prompt_text("<command-name>/x</command-name><command-args>a b</command-args>") == "/x a b"
    assert prompt_text("<system-reminder>…") is None
    assert prompt_text("  many   spaces ") == "many spaces"
    assert task_dir("/work/.tasks/42-fix/worktrees/parser") == "42-fix"
    src = by_name()["claude"]
    assert src.repo_of("/work/.tasks/42-fix/worktrees/parser-trial/src") == "parser"
    assert src.repo_of("/work") is None


def test_github_description_dedupes():
    src = by_name()["github"]
    evs = sorted(src.evidence(Projects()), key=lambda e: e["t"])
    tue = [e for e in evs if e["t"].day == 3]
    assert src.describe(tue) == dict(github=["commit parser#7: Recover from errors"], n_github=1)


def test_calendar_meetings():
    cal = by_name()["gcal"].meetings()
    assert {m["summary"] for m in cal} == {"ACME sync", "Team weekly", "Vacation (OOO)"}
    assert all(m["start"].tzinfo for m in cal)


def test_zoom_skips_solo_and_short_calls():
    calls = by_name()["zoom"].calls()
    assert [(c["topic"], c["participants"]) for c in calls] == [("Pairing", 2)]
    assert calls[0]["start"] == at(4, "16:05")


def test_notes_only_below_heading():
    notes = by_name()["notes"].notes()
    assert [n["start"] for n in notes] == [date(2026, 3, 4), date(2026, 3, 4), date(2026, 3, 7)]
    assert notes[1]["time"] == "11:00"


def test_activitywatch_falls_back_to_snapshots():
    aw = by_name()["activitywatch"]
    lo = at(5, "00:00")
    p = aw.presence(lo, lo + timedelta(days=1), timedelta(minutes=10))
    assert p["covered"] == (at(5, "08:00"), at(5, "22:00"))
    assert p["sessions"] == [(at(5, "09:30"), at(5, "11:30")), (at(5, "14:00"), at(5, "16:00"))]
    # without joining, the 5 minute break splits the morning
    assert len(aw.active(lo, lo + timedelta(days=1))) == 3
    assert aw.presence(at(3, "00:00"), at(4, "00:00"), timedelta(0)) is None


def test_activitywatch_details_stay_out_of_ai_evidence():
    aw = by_name()["activitywatch"]
    d = aw.detail(at(5, "09:00"), at(5, "12:00"))
    assert d["active_seconds"] == 115 * 60
    assert [(a["app"], a["seconds"]) for a in d["apps"]] == [("Editor", 5400), ("Browser", 1500)]
    assert aw.describe([{"t": at(5, "10:00")}]) == {}
