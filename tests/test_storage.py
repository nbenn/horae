"""The storage interface, against each implementation, and what drafts build
on it (revisions, migrations, versions)."""

import pathlib
import threading
import uuid
from datetime import date
from importlib.metadata import EntryPoint

import pytest

from horae import drafts, sources, storage
from horae.storage import ANY, Blobs, Conflict

from .conftest import STORES

MON = date(2026, 3, 2)


@pytest.fixture(params=list(STORES))
def spec(request, tmp_path):
    if request.param == "postgres":
        yield dict(STORES["postgres"], schema=f"horae_t_{uuid.uuid4().hex[:12]}", keep=3)
        return
    path = tmp_path if request.param == "json" else tmp_path / "h.sqlite"
    yield dict(type=request.param, path=str(path), keep=3)


@pytest.fixture
def fresh(spec):
    """An empty store of each type (a Postgres one is dropped afterwards)."""
    s = storage.make(**spec)
    yield s
    if hasattr(s, "drop"):
        s.drop()


def test_documents_and_optimistic_concurrency(fresh):
    assert fresh.get_doc("drafts", "w") == (None, None)
    r1 = fresh.put_doc("drafts", "w", dict(n=1), expect=None)
    assert fresh.get_doc("drafts", "w") == (dict(n=1), r1)
    with pytest.raises(Conflict):
        fresh.put_doc("drafts", "w", dict(n=2), expect=None)   # exists already
    r2 = fresh.put_doc("drafts", "w", dict(n=2), expect=r1)
    with pytest.raises(Conflict):
        fresh.put_doc("drafts", "w", dict(n=3), expect=r1)     # based on an old version
    assert fresh.get_doc("drafts", "w") == (dict(n=2), r2)
    fresh.put_doc("feedback", "w", dict(x=1), expect=ANY)
    fresh.put_doc("feedback", "v", dict(x=1))
    assert fresh.doc_keys("feedback") == ["v", "w"] and fresh.doc_keys("nope") == []
    fresh.delete_doc("feedback", "w")
    assert fresh.doc_keys("feedback") == ["v"]


def test_two_instances_on_one_store_conflict(fresh, spec):
    """Like two server processes (or devices) on the same data."""
    other = storage.make(**spec)
    fresh.write(MON, dict(blocks=[]))
    a, b = fresh.read(MON), other.read(MON)
    assert a["rev"] == b["rev"]
    other.write(MON, dict(b, blocks=["from b"]))
    with pytest.raises(Conflict):
        fresh.write(MON, dict(a, blocks=["from a"]))
    assert fresh.read(MON)["blocks"] == ["from b"]


def test_concurrent_writers_from_one_revision_one_wins(fresh, spec):
    rev = fresh.put_doc("drafts", "w", dict(n=0))
    stores = [storage.make(**spec) for _ in range(8)]   # like separate processes
    results = []

    def write(i):
        try:
            stores[i].put_doc("drafts", "w", dict(n=i + 1), expect=rev)
            results.append(i + 1)
        except Conflict:
            results.append("conflict")

    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r != "conflict"]
    assert len(winners) == 1 and results.count("conflict") == 7
    assert fresh.get_doc("drafts", "w")[0] == dict(n=winners[0])


def test_earlier_versions_are_kept(fresh):
    revs = [fresh.put_doc("drafts", "w", dict(n=i)) for i in range(5)]
    vs = fresh.doc_revisions("drafts", "w")
    assert [v["rev"] for v in vs] == revs[::-1][:4]  # current + keep=3
    assert all(v["saved"] for v in vs)
    assert fresh.get_doc("drafts", "w", rev=revs[2]) == (dict(n=2), revs[2])
    assert fresh.get_doc("drafts", "w", rev=revs[0]) == (None, None)  # pruned
    fresh.put_doc("feedback", "w", dict(n=1))
    fresh.put_doc("feedback", "w", dict(n=2))
    assert len(fresh.doc_revisions("feedback", "w")) == 1   # only drafts keep history
    fresh.delete("w")
    assert fresh.doc_revisions("drafts", "w") == [] and fresh.list_weeks() == []


def test_blobs(fresh):
    raw = Blobs("raw/x", fresh)
    raw.write("b.jsonl.gz", '{"a": 1}\n{"a": 2}\n')
    raw.write("a.csv", b"\xef\xbb\xbfTopic\n")
    raw.write("c.jsonl.gz", "")
    assert raw.names() == ["b.jsonl.gz", "a.csv", "c.jsonl.gz"]   # oldest write first
    assert raw.names("*.jsonl.gz") == ["b.jsonl.gz", "c.jsonl.gz"]
    assert raw.read("b.jsonl.gz")[:2] == b"\x1f\x8b"                # stored compressed
    assert list(raw.lines("*.jsonl.gz")) == [("b.jsonl.gz", '{"a": 1}'), ("b.jsonl.gz", '{"a": 2}')]
    assert raw.text("a.csv", encoding="utf-8-sig") == "Topic\n"
    assert raw.text("nope") is None and Blobs("raw/y", fresh).names() == []
    raw.write("b.jsonl.gz", "")                                      # rewriting makes it newest
    assert raw.names() == ["a.csv", "c.jsonl.gz", "b.jsonl.gz"]
    raw.delete("a.csv")
    raw.delete("a.csv")
    assert raw.names() == ["c.jsonl.gz", "b.jsonl.gz"]
    Blobs("", fresh).write("notes.md", "hi")
    assert Blobs("", fresh).text("notes.md") == "hi"


def test_storage_types_are_discovered_by_entry_point(monkeypatch, tmp_path):
    ep = EntryPoint(name="mine", value="horae.storage.sqlite:SQLite", group="horae.storage")
    monkeypatch.setattr(sources, "entry_points",
                        lambda group: [ep] if group == "horae.storage" else [])
    assert type(storage.make(type="mine", path=str(tmp_path / "x.sqlite"))).__name__ == "SQLite"
    with pytest.raises(ValueError, match="unknown storage type 'nope'.*mine"):
        storage.make(type="nope")


def test_no_paths_under_data_outside_storage():
    root = pathlib.Path(drafts.__file__).parent
    for f in root.rglob("*.py"):
        rel = f.relative_to(root).as_posix()
        if not rel.startswith("storage/") and rel != "config.py":
            assert "data_dir" not in f.read_text(), rel


# --- drafts on top of it ---------------------------------------------------------------

@pytest.mark.usefixtures("clean_drafts")
def test_old_draft_is_migrated_on_read(store):
    d = drafts.load(MON)
    old = {k: v for k, v in d.items() if k not in ("rev", "schema")}
    for key in ("blocks", "suggested"):
        old[key] = [{("clickup_id" if k == "entry_id" else k): v for k, v in b.items()}
                    for b in old[key]]
    old["blocks"][0]["clickup_id"] = "e1"
    store.put_doc("drafts", MON.isoformat(), old)

    got = drafts.read(MON)
    assert got["schema"] == drafts.SCHEMA
    assert got["blocks"][0]["entry_id"] == "e1"
    assert not any("clickup_id" in b for b in got["blocks"] + got["suggested"])
    assert drafts.frozen(got, got["blocks"][0])
    stored, rev = store.get_doc("drafts", MON.isoformat())
    assert stored["schema"] == drafts.SCHEMA and rev == got["rev"]   # stored migrated


@pytest.mark.usefixtures("clean_drafts")
def test_newer_schema_is_refused(store):
    store.put_doc("drafts", MON.isoformat(), dict(schema=drafts.SCHEMA + 1, blocks=[]))
    with pytest.raises(RuntimeError, match="update it"):
        drafts.read(MON)


@pytest.mark.usefixtures("clean_drafts")
def test_edits_based_on_an_old_revision_are_refused():
    d = drafts.load(MON)
    first = d["rev"]
    d = drafts.update_blocks(MON, d["blocks"][1:], first)
    assert d["rev"] != first
    with pytest.raises(Conflict, match="changed elsewhere"):
        drafts.update_blocks(MON, d["blocks"][1:], first)
    drafts.update_blocks(MON, d["blocks"][1:])   # without a rev: last write wins


@pytest.mark.usefixtures("clean_drafts")
def test_restore_an_earlier_version():
    d = drafts.load(MON)
    original = d["rev"]
    n = len(d["blocks"])
    d = drafts.update_blocks(MON, d["blocks"][2:])
    assert len(d["blocks"]) == n - 2
    vs = drafts.versions(MON)
    assert [v["rev"] for v in vs][:2] == [d["rev"], original]
    back = drafts.restore(MON, original)
    assert len(back["blocks"]) == n and back["rev"] == drafts.versions(MON)[0]["rev"]
    with pytest.raises(KeyError):
        drafts.restore(MON, "999999")


@pytest.mark.usefixtures("clean_drafts")
def test_cli_lists_weeks_and_versions(capsys):
    from horae.__main__ import main
    drafts.load(MON)
    main(["drafts"])
    assert capsys.readouterr().out.split() == ["2026-03-02"]
    main(["drafts", "2026-03-02"])
    assert "(current)" in capsys.readouterr().out
    main(["drafts", "2026-03-02", "--delete"])
    assert storage.load().list_weeks() == []
