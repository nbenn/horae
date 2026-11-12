"""The record format and the ways to write a plugin."""

import gzip
import json
import os
import shutil
from datetime import date
from importlib.metadata import EntryPoint

import pytest

from horae import drafts, ingest, sources, timeline
from horae.__main__ import collect
from horae.ai import assign as ai
from horae.passes import suggest
from horae.sources import Source

from .conftest import DATA, MONDAY, at


class Listed(Source):
    """A Python plugin: records from a list, as fetched."""

    def __init__(self, name, recs=(), **opts):
        super().__init__(name, **opts)
        self.recs = list(recs)

    def fetch(self, frm, to):
        return self.recs


def rec(**kw):
    return dict(dict(type="x", role="work", start="2026-03-03T09:00:00+01:00"), **kw)


# --- the format -------------------------------------------------------------------

def test_records_are_validated():
    r = ingest.parse(rec(subject=dict(repo="acme/x")))
    assert r.start.tzinfo and r.v == ingest.SCHEMA_VERSION and r.shape == "point"
    days = ingest.parse(dict(type="note", role="annotation", day="2026-03-03"))
    assert days.until == date(2026, 3, 3) and days.shape == "days"
    sched = ingest.parse(dict(type="event", role="scheduled", start="2026-03-03T09:00:00Z",
                              end="2026-03-03T10:00:00Z"))
    assert sched.attrs == dict(all_day=False, busy=True, response=None, status=None)
    bad = [rec(start="2026-03-03T09:00:00"),                        # naive time
           rec(role="nope"),                                          # unknown role
           rec(extra=1),                                              # unknown field
           rec(subject=dict(repository="x")),                         # unknown subject key
           rec(type=""),
           rec(day="2026-03-03"),                                     # both start and day
           dict(type="x", role="work"),                               # neither
           rec(end="2026-03-03T08:00:00+01:00"),                      # end before start
           rec(role="attended"),                                      # needs an interval
           rec(role="absence"),                                       # needs days
           dict(type="afk", role="presence", start="2026-03-03T09:00:00Z",
                end="2026-03-03T10:00:00Z"),                          # state is required
           rec(attrs=dict(busy=False)),                               # not a work attr
           rec(v=99), rec(llm="all")]
    for b in bad:
        with pytest.raises(ingest.IngestError):
            ingest.parse(b)
    with pytest.raises(ingest.IngestError, match="line 2"):
        ingest.parse_lines([json.dumps(rec()), "{oops", ""])


def test_migrations_upgrade_old_records(monkeypatch):
    monkeypatch.setattr(ingest, "SCHEMA_VERSION", 2)
    rename = lambda d: {k: v for k, v in d.items() if k != "label"} | {"text": d["label"]}
    monkeypatch.setitem(ingest.MIGRATIONS, 1, rename)
    assert ingest.migrate(dict(v=1, role="work", label="renamed")) == dict(v=2, role="work", text="renamed")


def test_schema_and_dump_round_trip():
    s = ingest.schema()
    assert "role" in s["required"] and "annotation" in json.dumps(s)
    r = ingest.parse(dict(type="event", role="scheduled", start="2026-03-03T09:00:00Z",
                          end="2026-03-03T10:00:00Z", subject=dict(title="x"), attrs=dict(busy=False)))
    d = json.loads(ingest.dump(r))
    assert d["attrs"] == {"busy": False} and d["subject"] == {"title": "x"} and "data" not in d
    assert ingest.parse_lines([ingest.dump(r)])[0] == r


# --- writing a plugin ----------------------------------------------------------------

def test_python_plugin_collect_validates_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(Listed, "store_dir", lambda self, *p: os.path.join(tmp_path, *p))
    monkeypatch.setattr(sources, "cursor_path", lambda: os.path.join(tmp_path, "cursors.json"))
    Listed("x", [rec(text="hi")]).collect("2026-03-01", "2026-03-31")
    assert [r.text for r in Listed("x").records()] == ["hi"]
    assert sources.cursors()["x"]["through"] == "2026-03-31"
    with pytest.raises(ingest.IngestError):
        Listed("x", [rec(text="new"), dict(role="work")]).collect("2026-04-01", "2026-04-30")
    assert [r.text for r in Listed("x").records()] == ["hi"]   # nothing was written
    assert sources.cursors()["x"]["through"] == "2026-03-31"   # nor did the cursor move


def test_jsonl_folder(tmp_path):
    with gzip.open(tmp_path / "a.jsonl.gz", "wt") as f:
        f.write(json.dumps(dict(type="call", role="attended", start="2026-03-04T15:00:00+01:00",
                                end="2026-03-04T15:30:00+01:00")) + "\n")
    (tmp_path / "b.jsonl").write_text(json.dumps(dict(type="note", role="annotation",
                                                      day="2026-03-04", text="from a tool")) + "\n")
    (tmp_path / "ignored.txt").write_text("not a record")
    src = sources.instantiate("jsonl", "inbox", path=str(tmp_path))
    assert sorted(r.role for r in src.records()) == ["annotation", "attended"]
    with pytest.raises(NotImplementedError):
        src.collect("2026-03-01", "2026-03-31")


def test_plugins_are_discovered_by_entry_point(monkeypatch):
    ep = EntryPoint(name="inbox", value="horae.sources.command:Folder", group="horae.sources")
    monkeypatch.setattr(sources, "entry_points", lambda group: [ep] if group == "horae.sources" else [])
    assert type(sources.instantiate("inbox", "x")).__name__ == "Folder"
    with pytest.raises(ValueError, match="unknown source type 'nope'.*inbox"):
        sources.resolve("nope")


def test_llm_option_is_checked():
    with pytest.raises(ValueError, match="llm must be one of"):
        Listed("x", llm="everything")


# --- an external command, end to end ----------------------------------------------------

@pytest.fixture
def collected(clean_drafts):
    store = os.path.join(DATA, "records", "editor")
    shutil.rmtree(store, ignore_errors=True)
    collect("editor", "2026-03-02", "2026-03-08")
    yield store
    shutil.rmtree(store, ignore_errors=True)
    os.remove(sources.cursor_path())


def test_external_command_end_to_end(collected):
    assert os.listdir(collected) == ["2026-03-02_2026-03-08.jsonl.gz"]
    ed = {s.name: s for s in sources.load()}["editor"]
    recs = ed.records()
    assert len(recs) == 14 and recs[0].data["range"] == "2026-03-02..2026-03-08"
    assert sources.cursors()["editor"]["through"] == "2026-03-08"
    # collecting again overlaps and deduplicates
    collect("editor", "2026-03-02", "2026-03-08")
    tl = timeline.build(at(2, "00:00"), at(9, "00:00"))
    assert len([e for e in tl.entries if e.source == "editor"]) == 13  # the commit is GitHub's

    wed = {d["date"]: d for d in suggest.build(date.fromisoformat(MONDAY))}["2026-03-04"]
    got = [(b["start"], b["end"], b["kind"], b["project"]) for b in wed["blocks"]]
    assert (at(4, "09:00"), at(4, "11:00"), "work", "acme") in got
    assert (at(4, "13:00"), at(4, "14:00"), "meeting", "acme") in got

    d = drafts.load(date.fromisoformat(MONDAY))
    _, payload = ai.build_request(d, "all")
    item = next(i for i in payload["blocks"] if i["when"].startswith("Wed") and i["kind"] == "work")
    assert item["editor"]["items"][0] == "09:00 edit [api]: edit handlers.py"
    assert "local only" not in json.dumps(payload)   # payloads never reach the LLM


def test_collect_without_dates_starts_at_the_cursor(collected, monkeypatch):
    seen = []
    monkeypatch.setattr(sources.Source, "collect", lambda self, frm, to: seen.append((self.name, frm, to)))
    collect("editor")
    (name, frm, to), = seen
    assert name == "editor" and frm == "2026-03-06" and to == date.today().isoformat()


def test_failing_command_is_reported(monkeypatch):
    ed = {s.name: s for s in sources.load()}["editor"]
    monkeypatch.setitem(ed.opts, "command", ["sh", "-c", "echo broken >&2; exit 3"])
    with pytest.raises(RuntimeError, match="exited with 3:\nbroken"):
        ed.fetch("2026-03-02", "2026-03-08")
    monkeypatch.setitem(ed.opts, "command", ["sh", "-c", "echo '{}'"])
    with pytest.raises(ingest.IngestError, match="output of sh, line 1"):
        ed.fetch("2026-03-02", "2026-03-08")
