from datetime import UTC, date, datetime, timedelta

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
        "claude", "github", "gcal", "zoom", "activitywatch", "garmin", "notes", "editor"]


def records(name, role=None):
    recs = by_name()[name].records()
    return [r for r in recs if role is None or r.role == role]


def test_external_source_by_module_path():
    s = instantiate("horae.sources:Source", "mine", flag=1)
    assert isinstance(s, Source) and s.name == "mine" and s.opts == {"flag": 1}
    assert s.records() == [] and s.llm == "summary"
    with pytest.raises(NotImplementedError):
        s.collect("2026-01-01", "2026-01-02")


def test_projects_match_subject_keys():
    p = Projects()
    assert p.repo("acme/parser") == "acme"
    assert p.repo("parser") is None           # bare name vs "acme/*": no match
    assert p.workspace("dev") == "acme" and p.workspace(None) is None
    assert p.title("acme sync") == "acme"     # case-insensitive, older key `calendar`
    assert p.title("Team weekly") == "internal"
    assert p.domains(["x.org", "partner.example"]) == "internal"
    assert p.list_id("acme") == "L1" and p.by_list("L2") == "internal"


def test_claude_records():
    recs = records("claude")
    assert recs and all(r.role == "work" and r.subject.repo == "parser"
                        and r.subject.workspace == "dev" for r in recs)
    prompts = [r for r in recs if r.type == "prompt"]
    assert len(prompts) == 25 and all(r.text for r in prompts)
    assert any(r.text == "/review pr 7" for r in prompts)
    assert {r.type for r in recs} == {"prompt", "agent"}
    assert by_name()["claude"].llm == "full"


def test_claude_helpers():
    assert prompt_text("<command-name>/x</command-name><command-args>a b</command-args>") == "/x a b"
    assert prompt_text("<system-reminder>…") is None
    assert prompt_text("  many   spaces ") == "many spaces"
    assert task_dir("/work/.tasks/42-fix/worktrees/parser") == "42-fix"
    src = by_name()["claude"]
    assert src.repo_of("/work/.tasks/42-fix/worktrees/parser-trial/src") == "parser"
    assert src.repo_of("/work") is None


def test_github_records():
    recs = records("github")
    c = next(r for r in recs if r.type == "commit")
    assert c.id == "commit:acme/parser:a" and c.subject.repo == "acme/parser"
    assert c.subject.topic == "#7" and c.text == "Recover from errors"
    assert {r.type for r in recs} == {"commit", "pr_opened"}


def test_calendar_records():
    recs = records("gcal")
    assert {r.subject.title for r in recs} == {"ACME sync", "Team weekly", "Vacation (OOO)"}
    assert all(r.role == "scheduled" and r.type == "event" for r in recs)
    off = next(r for r in recs if r.subject.title == "Vacation (OOO)")
    assert off.shape == "days" and off.day == off.until == date(2026, 3, 6)
    sync = next(r for r in recs if r.subject.title == "Team weekly")
    assert sync.attrs["response"] == "accepted" and sync.start.tzinfo


def test_zoom_skips_solo_and_short_calls():
    calls = records("zoom")
    assert [(c.subject.title, c.attrs["participants"]) for c in calls] == [("Pairing", 2)]
    assert calls[0].start == at(4, "16:05") and calls[0].role == "attended"


def test_notes_only_below_heading():
    notes = records("notes")
    assert [n.start.date() if n.start else n.day for n in notes] == [
        date(2026, 3, 4), date(2026, 3, 4), date(2026, 3, 7)]
    assert notes[0].shape == "days" and notes[1].start == at(4, "11:00")
    assert all(n.role == "annotation" for n in notes)


def test_activitywatch_falls_back_to_snapshots():
    aw = by_name()["activitywatch"]
    recs = aw.records(at(5, "00:00"), at(6, "00:00"))
    pres = [r for r in recs if r.role == "presence"]
    assert len(pres) == 4 and sum(r.attrs["state"] == "active" for r in pres) == 3
    ctx = [r for r in recs if r.role == "context"]
    assert [(r.attrs["app"], r.text) for r in ctx][0] == ("Editor", "api.py")
    assert aw.records(at(5, "00:00"), at(6, "00:00"), roles={"context"}) == ctx
    assert aw.llm == "none"


def test_garmin_keeps_times_only_and_filters_activities():
    recs = records("garmin")
    assert all(r.role == "absence" and r.shape == "interval" for r in recs)
    assert [(r.type, r.start, r.end) for r in recs] == [
        ("sleep", at(2, "23:00"), at(3, "07:00")),
        ("running", at(2, "12:00"), at(2, "13:00")),
        ("cycling", at(5, "14:30"), at(5, "15:30"))]   # the swim is short, walks are excluded


def test_garmin_fetch_stores_minimal_rows(monkeypatch):
    from horae.sources import garmin
    src = garmin.Garmin("g", api_key_secret="k", min_minutes=0)
    calls = []

    def get(tok, path, params):
        calls.append((path, params))
        if path == garmin.SLEEP:
            return [dict(id=7, calendarDate="2026-03-03", sleepStartTimestampGMT=1772488800000,
                         sleepEndTimestampGMT=1772517600000, avgHeartRate=57, sleepScores={}),
                    dict(id=8, calendarDate="2026-03-04", sleepStartTimestampGMT=None)]
        return [dict(activityId=9, activityName="Zurich Running", startTimeGMT="2026-03-03 11:00:00",
                     elapsedDuration=3600.5, startLatitude=47.4, activityType=dict(typeKey="running"))]

    monkeypatch.setattr(src, "token", lambda: "tok")
    monkeypatch.setattr(src, "get", get)
    src.fetch("2026-03-01", "2026-04-15")
    assert [c[1]["startDate"] for c in calls if c[0] == garmin.SLEEP] == ["2026-03-01", "2026-04-01"]
    text = "".join(line for _, line in src.raw.lines("*.jsonl.gz"))
    assert "57" not in text and "Zurich" not in text and "47.4" not in text  # times and type only
    recs = src.convert()
    assert [(r.id, r.type, r.start, r.end - r.start) for r in recs] == [
        ("garmin:sleep:7", "sleep", datetime(2026, 3, 2, 22, 0, tzinfo=UTC), timedelta(hours=8)),
        ("garmin:activity:9", "running", datetime(2026, 3, 3, 11, 0, tzinfo=UTC),
         timedelta(seconds=3600.5))]


def test_garmin_errors_name_the_status_only(monkeypatch):
    import io
    import urllib.error
    from horae.sources import garmin
    monkeypatch.setenv("HORAE_SECRET_K", "s3cret")

    def refuse(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b"bad key s3cret"))

    monkeypatch.setattr(garmin.urllib.request, "urlopen", refuse)
    with pytest.raises(garmin.GarminError) as e:
        garmin.Garmin("g", api_key_secret="k").token()
    assert "HTTP 401" in str(e.value) and "s3cret" not in str(e.value)
