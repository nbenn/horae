"""Harmonize: the rules that turn records of all sources into the timeline."""

from datetime import timedelta

import pytest

from horae import timeline
from horae.config import Projects
from horae.sources import Source

from .conftest import at


class Listed(Source):
    def __init__(self, name, recs=(), roles=None, **opts):
        super().__init__(name, **opts)
        self.recs = list(recs)
        if roles:
            self.roles = roles

    def records(self, lo=None, hi=None, roles=None):
        return self.recs


def iv(day, a, b):
    return dict(start=at(day, a).isoformat(), end=at(day, b).isoformat())


def build(*srcs, lo=None, hi=None, roles=None):
    return timeline.build(lo, hi, roles=roles, srcs=list(srcs), projects=Projects())


def test_dedupe_within_and_across_sources():
    a = Listed("a", [dict(type="x", role="work", start="2026-03-03T08:00:00Z"),
                     dict(type="x", role="work", start="2026-03-03T09:00:00+01:00"),  # same moment
                     dict(id="commit:o/r:1", type="commit", role="work", start="2026-03-03T10:00:00Z"),
                     dict(id="event:1", type="event", role="scheduled", subject=dict(title="old"),
                          **iv(3, "09:00", "10:00")),
                     dict(id="event:1", type="event", role="scheduled", subject=dict(title="moved"),
                          **iv(3, "11:00", "12:00"))])
    b = Listed("b", [dict(id="commit:o/r:1", type="commit", role="work", start="2026-03-03T10:00:00Z",
                          text="b's view")])
    tl = build(a, b)
    assert [e.source for e in tl.work()] == ["a", "a"]       # first configured source wins
    assert [m["title"] for m in tl.meetings()] == ["moved"]  # within a source, the last read wins


def test_project_mapping_is_the_same_for_every_role():
    recs = [dict(type="x", role="work", start=at(3, "09:00").isoformat(), subject=dict(repo="acme/api")),
            dict(type="x", role="work", start=at(3, "09:05").isoformat(), subject=dict(workspace="dev")),
            dict(type="x", role="work", start=at(3, "09:10").isoformat(),
                 subject=dict(project="internal", repo="acme/api")),
            dict(type="call", role="attended", subject=dict(title="ACME pairing"), **iv(3, "15:00", "16:00")),
            dict(type="event", role="scheduled", subject=dict(title="Kickoff", domains=["partner.example"]),
                 **iv(3, "17:00", "18:00"))]
    tl = build(Listed("s", recs))
    assert [e.project for e in tl.entries] == ["acme", "acme", "internal", "acme", "internal"]
    assert tl.entries[0].repo == "api"


def test_attended_corrects_scheduled_or_becomes_a_meeting():
    cal = Listed("cal", [dict(type="event", role="scheduled", subject=dict(title="ACME sync"),
                              **iv(3, "14:00", "14:30"))])
    calls = Listed("calls", [dict(type="call", role="attended", **iv(3, "14:05", "14:55")),
                             dict(type="call", role="attended", attrs=dict(participants=3),
                                  **iv(3, "16:00", "16:20"))])
    tl = build(cal, calls)
    m = tl.meetings()
    assert [(x["title"], x["start"], x["end"], x["corrected_by"]) for x in m] == [
        ("ACME sync", at(3, "14:05"), at(3, "14:55"), "calls"),
        ("call (3 participants)", at(3, "16:00"), at(3, "16:20"), "calls")]
    assert m[0]["project"] == "acme" and not m[1]["scheduled"]
    flags = tl.flags(at(3, "00:00").date())
    assert "'ACME sync' 14:00-14:30 took 14:00-15:00 according to calls" in flags
    assert any("isn't in the calendar" in f for f in flags)


def test_cancelled_declined_and_free_meetings():
    ev = lambda title, a, **attrs: dict(type="event", role="scheduled", subject=dict(title=title),
                                        attrs=attrs, **iv(4, a, a[:3] + "30"))
    cal = Listed("cal", [ev("A", "09:00", status="cancelled"), ev("B", "10:00"),
                         ev("C", "11:00", response="declined"), ev("D", "12:00", busy=False),
                         ev("E", "13:00")])
    notes = Listed("notes", [dict(type="note", role="annotation", start=at(4, "10:00").isoformat(),
                                  text="B is cancelled")])
    tl = build(cal, notes)
    assert [m["title"] for m in tl.meetings()] == ["E"]
    flags = tl.flags(at(4, "00:00").date())
    assert "skipped cancelled meeting 'A'" in flags and "skipped cancelled meeting 'B'" in flags
    assert not any(f.startswith("note:") for f in flags)   # cancellations aren't repeated as notes


def test_absent_days():
    recs = [dict(type="event", role="scheduled", subject=dict(title="Vacation"), day="2026-03-02",
                 until="2026-03-03"),
            dict(type="event", role="scheduled", subject=dict(title="Offsite planning"), day="2026-03-04"),
            dict(type="note", role="annotation", day="2026-03-05", text="sick"),
            dict(type="note", role="annotation", day="2026-03-06", text="worked offline"),
            dict(type="hr", role="absence", day="2026-03-07")]
    off = build(Listed("s", recs)).absent()
    assert {d.isoformat(): r for d, r in off.items()} == {
        "2026-03-02": "Vacation", "2026-03-03": "Vacation", "2026-03-05": "sick", "2026-03-07": "hr"}


def test_presence_from_the_first_source_with_data():
    pres = lambda name, *ivs: Listed(name, [dict(type="afk", role="presence", attrs=dict(state=s),
                                                 **iv(5, a, b)) for a, b, s in ivs])
    a = pres("a", ("08:00", "20:00", "idle"), ("09:00", "10:00", "active"), ("10:05", "11:00", "active"))
    b = pres("b", ("07:00", "23:00", "active"))
    lo = at(5, "00:00")
    p = build(a, b).presence(lo, lo + timedelta(days=1), timedelta(minutes=10))
    assert p == dict(covered=(at(5, "08:00"), at(5, "20:00")), sessions=[(at(5, "09:00"), at(5, "11:00"))])
    assert build(a).presence(at(4, "00:00"), at(5, "00:00")) is None


def test_roles_filter_skips_sources_that_cannot_contribute():
    class Boom(Listed):
        def records(self, lo=None, hi=None, roles=None):
            raise AssertionError("read although it has no presence records")
    tl = build(Boom("w", roles={"work"}), roles={"presence"})
    assert tl.entries == []


@pytest.mark.parametrize("level, expect", [
    ("none", {}),
    ("summary", {"ed": dict(n={"edit": 3}, repos=["api"], workspaces=["dev"], topics=["#7"])}),
])
def test_privacy_levels(level, expect):
    recs = [dict(type="edit", role="work", start=at(3, "09:00").isoformat(), text="secret plan",
                 subject=dict(repo="acme/api", topic="#7")),
            dict(type="edit", role="work", start=at(3, "09:05").isoformat(), text="b",
                 subject=dict(workspace="dev")),
            dict(type="edit", role="work", start=at(3, "09:10").isoformat(), data=dict(p="/home/me/x")),
            dict(type="edit", role="work", start=at(3, "09:15").isoformat(), text="hidden", llm="none")]
    tl = build(Listed("ed", recs, llm=level))
    assert timeline.describe(tl.entries) == expect


def test_full_level_shows_texts_but_never_payloads():
    recs = [dict(type="edit", role="work", start=at(3, "09:00").isoformat(), text="plan",
                 subject=dict(repo="acme/api", topic="#7"), data=dict(p="/home/me/x")),
            dict(type="edit", role="work", start=at(3, "09:05").isoformat(), text="plan",
                 subject=dict(repo="acme/api", topic="#7")),                      # repeated: once
            dict(type="edit", role="work", start=at(3, "09:15").isoformat(), text="hidden", llm="none"),
            dict(type="window", role="context", text="Inbox", **iv(3, "09:00", "09:30"))]
    d = timeline.describe(build(Listed("ed", recs, llm="full")).entries)
    assert d["ed"]["items"] == ["09:00 edit [api #7]: plan"] and d["ed"]["n"] == {"edit": 2}
    assert "/home/me/x" not in str(d) and "hidden" not in str(d) and "Inbox" not in str(d)


def test_times_away_are_no_days_off():
    recs = [dict(type="sleep", role="absence", start=at(2, "23:00").isoformat(),
                 end=at(3, "07:00").isoformat()),
            dict(type="running", role="absence", **iv(3, "12:00", "13:00")),
            dict(type="hr", role="absence", day="2026-03-07")]
    tl = build(Listed("g", recs))
    assert list(tl.absent()) == [at(7, "00:00").date()]
    lo = at(3, "00:00")
    assert [(a["type"], a["start"], a["end"]) for a in tl.away(lo, lo + timedelta(days=1))] == [
        ("sleep", lo, at(3, "07:00")), ("running", at(3, "12:00"), at(3, "13:00"))]
