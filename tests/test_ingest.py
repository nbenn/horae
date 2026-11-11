import gzip
import json
import os
import shutil
from datetime import date, timedelta
from importlib.metadata import EntryPoint

import pytest

from horae import drafts, ingest, sources
from horae.__main__ import collect
from horae.ai import assign as ai
from horae.config import Projects
from horae.passes import suggest
from horae.sources.stream import StreamSource

from .conftest import DATA, MONDAY, at


class Listed(StreamSource):
    """A Python plugin: documents from a list."""

    def __init__(self, name, docs=(), **opts):
        super().__init__(name, **opts)
        self.docs = list(docs)

    def read(self):
        return self.docs

    def fetch(self, frm, to):
        return self.docs


# --- the format -----------------------------------------------------------------

def test_documents_are_validated():
    d = ingest.parse(dict(kind="evidence", t="2026-03-03T09:00:00Z", repo="acme/x"))
    assert isinstance(d, ingest.Evidence) and d.t.tzinfo and d.v == ingest.SCHEMA_VERSION
    bad = [dict(kind="evidence", t="2026-03-03T09:00:00"),              # naive time
           dict(kind="nope", t="2026-03-03T09:00:00Z"),                 # unknown kind
           dict(kind="evidence", t="2026-03-03T09:00:00Z", extra=1),    # unknown field
           dict(kind="call", start="2026-03-03T10:00:00Z", end="2026-03-03T09:00:00Z"),
           dict(kind="note", start="2026-03-03", time="noon", text="x"),
           dict(kind="evidence", t="2026-03-03T09:00:00Z", v=99),       # from the future
           dict(kind="evidence", t="2026-03-03T09:00:00Z", llm="all")]
    for b in bad:
        with pytest.raises(ingest.IngestError):
            ingest.parse(b)
    with pytest.raises(ingest.IngestError, match="line 2"):
        ingest.parse_lines(['{"kind":"note","start":"2026-03-03","text":"ok"}', "{oops", ""])
    assert ingest.parse(dict(kind="note", start="2026-03-03", text="x")).end == date(2026, 3, 3)


def test_migrations_upgrade_old_documents(monkeypatch):
    monkeypatch.setattr(ingest, "SCHEMA_VERSION", 2)
    rename = lambda d: {k: v for k, v in d.items() if k != "body"} | {"text": d["body"]}
    monkeypatch.setitem(ingest.MIGRATIONS, 1, rename)
    d = ingest.migrate(dict(v=1, kind="note", start="2026-03-03", body="renamed"))
    assert d == dict(v=2, kind="note", start="2026-03-03", text="renamed")


def test_schema_and_dump_round_trip():
    s = ingest.schema()
    assert set(s["discriminator"]["mapping"]) == {"evidence", "meeting", "call", "presence", "note"}
    d = ingest.Meeting(start=at(3, "09:00"), end=at(3, "10:00"), summary="x")
    line = ingest.dump(d)
    assert "data" not in json.loads(line) and ingest.parse_lines([line])[0] == d


def test_dedupe_by_content_and_id():
    same = [dict(kind="evidence", t="2026-03-03T08:00:00Z"),
            dict(kind="evidence", t="2026-03-03T09:00:00+01:00")]   # the same moment
    moved = [dict(kind="meeting", id="m1", start="2026-03-03T09:00:00Z",
                  end="2026-03-03T10:00:00Z", summary="old"),
             dict(kind="meeting", id="m1", start="2026-03-03T11:00:00Z",
                  end="2026-03-03T12:00:00Z", summary="moved")]
    src = Listed("x", same + moved)
    assert len(src.of("evidence")) == 1
    assert [m["summary"] for m in src.meetings()] == ["moved"]   # read last wins


# --- horae does the rest --------------------------------------------------------

def test_project_mapping_and_central_privacy():
    docs = [dict(kind="evidence", t="2026-03-03T09:00:00+01:00", repo="acme/api", label="secret plan"),
            dict(kind="evidence", t="2026-03-03T09:05:00+01:00", workspace="dev", label="b"),
            dict(kind="evidence", t="2026-03-03T09:10:00+01:00", project="internal", repo="acme/api"),
            dict(kind="evidence", t="2026-03-03T09:15:00+01:00", label="hidden", llm="none",
                 data=dict(path="/home/me/private"))]
    p = Projects()
    for level in ("none", "summary", "full"):
        src = Listed("ed", docs, llm=level)
        evs = src.evidence(p)
        assert [e["project"] for e in evs] == ["acme", "acme", "internal", None]
        assert evs[0]["repo"] == "api" and evs[0]["source"] == "ed"
        d = src.describe(evs)
        text = json.dumps(d, default=str)
        assert "hidden" not in text and "/home/me/private" not in text
        if level == "none":
            assert d == {}
        elif level == "summary":
            assert d == {"ed": dict(n_events=3, repos=["api"], workspaces=["dev"])}
        else:
            assert d["ed"]["labels"] == ["09:00 secret plan", "09:05 b"]
    with pytest.raises(ValueError):
        Listed("ed", llm="everything")


def test_presence_from_intervals():
    docs = [dict(kind="presence", start=at(5, "08:00").isoformat(), end=at(5, "20:00").isoformat(),
                 active=False),
            dict(kind="presence", start=at(5, "09:00").isoformat(), end=at(5, "10:00").isoformat()),
            dict(kind="presence", start=at(5, "10:05").isoformat(), end=at(5, "11:00").isoformat())]
    src = Listed("desk", docs)
    lo = at(5, "00:00")
    p = src.presence(lo, lo + timedelta(days=1), timedelta(minutes=10))
    assert p == dict(covered=(at(5, "08:00"), at(5, "20:00")), sessions=[(at(5, "09:00"), at(5, "11:00"))])
    assert src.presence(at(4, "00:00"), at(5, "00:00"), timedelta(0)) is None


def test_python_plugin_collect_validates_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(Listed, "raw", lambda self, *p: os.path.join(tmp_path, *p))
    ok = Listed("x", [dict(kind="note", start="2026-03-03", text="hi")])
    ok.collect("2026-03-01", "2026-03-31")
    assert [d.text for d in Listed("x").stored()] == ["hi"]
    bad = Listed("x", [dict(kind="note", start="2026-03-04", text="new"), dict(kind="note")])
    with pytest.raises(ingest.IngestError):
        bad.collect("2026-03-01", "2026-03-31")
    assert [d.text for d in Listed("x").stored()] == ["hi"]   # the old snapshot is untouched


def test_jsonl_folder(tmp_path):
    with gzip.open(tmp_path / "a.jsonl.gz", "wt") as f:
        f.write('{"kind":"call","start":"2026-03-04T15:00:00+01:00","end":"2026-03-04T15:30:00+01:00"}\n')
    (tmp_path / "b.jsonl").write_text('{"kind":"note","start":"2026-03-04","text":"from a tool"}\n')
    (tmp_path / "ignored.txt").write_text("not a document")
    src = sources.instantiate("jsonl", "inbox", path=str(tmp_path))
    assert len(src.calls()) == 1 and src.notes()[0]["text"] == "from a tool"
    with pytest.raises(NotImplementedError):
        src.collect("2026-03-01", "2026-03-31")


def test_plugins_are_discovered_by_entry_point(monkeypatch):
    ep = EntryPoint(name="inbox", value="horae.sources.stream:JsonlSource", group="horae.sources")
    monkeypatch.setattr(sources, "entry_points", lambda group: [ep] if group == "horae.sources" else [])
    assert type(sources.instantiate("inbox", "x")).__name__ == "JsonlSource"
    with pytest.raises(ValueError, match="unknown source type 'nope'.*inbox"):
        sources.resolve("nope")


def test_ported_builtins_use_the_stream_path():
    by_name = {s.name: s for s in sources.load()}
    assert isinstance(by_name["zoom"], StreamSource) and isinstance(by_name["notes"], StreamSource)
    assert {d.kind for d in by_name["zoom"].documents()} == {"call"}


# --- an external command, end to end ---------------------------------------------

@pytest.fixture
def collected(clean_drafts):
    raw = os.path.join(DATA, "raw", "editor")
    shutil.rmtree(raw, ignore_errors=True)
    collect("editor", "2026-03-02", "2026-03-08")
    yield raw
    shutil.rmtree(raw, ignore_errors=True)


def test_external_command_end_to_end(collected):
    stored = os.listdir(collected)
    assert stored == ["2026-03-02_2026-03-08.jsonl.gz"]
    ed = {s.name: s for s in sources.load()}["editor"]
    docs = ed.documents()
    assert len(docs) == 13 and docs[0].data["range"] == "2026-03-02..2026-03-08"
    # collecting again overlaps and deduplicates
    collect("editor", "2026-03-02", "2026-03-08")
    assert len({s.name: s for s in sources.load()}["editor"].documents()) == 13

    wed = {d["date"]: d for d in suggest.build(date.fromisoformat(MONDAY))}["2026-03-04"]
    got = [(b["start"], b["end"], b["kind"], b["project"]) for b in wed["blocks"]]
    assert (at(4, "09:00"), at(4, "11:00"), "work", "acme") in got
    assert (at(4, "13:00"), at(4, "14:00"), "meeting", "acme") in got

    d = drafts.load(date.fromisoformat(MONDAY))
    _, payload = ai.build_request(d, "all")
    item = next(i for i in payload["blocks"] if i["when"].startswith("Wed") and i["kind"] == "work")
    assert item["editor"]["labels"][0] == "09:00 edit handlers.py"
    assert "local only" not in json.dumps(payload)   # payloads never reach the LLM


def test_failing_command_is_reported(monkeypatch):
    ed = {s.name: s for s in sources.load()}["editor"]
    monkeypatch.setitem(ed.opts, "command", ["sh", "-c", "echo broken >&2; exit 3"])
    with pytest.raises(RuntimeError, match="exited with 3:\nbroken"):
        ed.collect("2026-03-02", "2026-03-08")
    monkeypatch.setitem(ed.opts, "command", ["sh", "-c", "echo '{}'"])
    with pytest.raises(ingest.IngestError, match="output of sh, line 1"):
        ed.collect("2026-03-02", "2026-03-08")
