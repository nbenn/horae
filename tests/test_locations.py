import json
import sys
import uuid

import fsspec
import pytest

from horae.locations import Location
from horae.sources import Source
from horae.sources.claude import ClaudeCode


def transcript(session, cwd, prompts, day="2026-03-03"):
    """Lines of a Claude Code transcript: per prompt a user and an assistant turn."""
    out = []
    for i, p in enumerate(prompts):
        out.append(dict(type="user", timestamp=f"{day}T09:{i:02d}:00+01:00", sessionId=session,
                        cwd=cwd, message=dict(role="user", content=p)))
        out.append(dict(type="assistant", timestamp=f"{day}T09:{i:02d}:30+01:00", sessionId=session,
                        cwd=cwd, message=dict(content=[dict(type="tool_use", name="Edit")])))
    out.append(dict(type="file-history-snapshot", messageId="x"))  # dropped
    return "".join(json.dumps(x) + "\n" for x in out) + "not json\n"


def name():
    return f"t{uuid.uuid4().hex[:8]}"


# --- locations ---------------------------------------------------------------------------

def test_local_location_lists_and_reads(tmp_path):
    (tmp_path / "-work-parser").mkdir()
    (tmp_path / "-work-parser" / "s1.jsonl").write_text("a\n")
    (tmp_path / "-work-parser" / "s1" / "subagents").mkdir(parents=True)
    (tmp_path / "-work-parser" / "s1" / "subagents" / "a1.jsonl").write_text("b\n")
    (tmp_path / "notes.txt").write_text("x")
    for url in (str(tmp_path), f"file://{tmp_path}"):
        loc = Location(url)
        assert loc.local
        files = loc.files("*.jsonl")
        assert list(files) == ["-work-parser/s1.jsonl", "-work-parser/s1/subagents/a1.jsonl"]
        with loc.open("-work-parser/s1.jsonl") as f:
            assert f.read() == b"a\n"


def test_home_is_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Location("~/.claude/projects").root == str(tmp_path / ".claude" / "projects")


def test_memory_location():
    root = f"/{name()}"
    fs = fsspec.filesystem("memory")
    fs.pipe(f"{root}/p/s1.jsonl", b"one\n")
    fs.pipe(f"{root}/p/other.txt", b"-")
    loc = Location(dict(url=f"memory://{root}"))
    assert not loc.local and list(loc.files("*.jsonl")) == ["p/s1.jsonl"]
    with loc.open("p/s1.jsonl") as f:
        assert f.read() == b"one\n"


def test_credentials_come_from_secrets(monkeypatch):
    with pytest.raises(ValueError, match="secrets, not the URL"):
        Location("sftp://me:hunter2@host/x")
    with pytest.raises(ValueError, match="unknown keys"):
        Location(dict(url="s3://b/p", password="x"))
    monkeypatch.setenv("HORAE_SECRET_S3_KEY", "k-value")
    loc = Location(dict(url="s3://b/p", options=dict(anon=False), secrets=dict(key="s3-key")))
    assert loc._options() == dict(anon=False, key="k-value")
    assert "k-value" not in repr(loc)


def test_missing_extra_is_named(monkeypatch):
    monkeypatch.setitem(sys.modules, "fsspec", None)
    with pytest.raises(RuntimeError, match=r"horae\[s3\]"):
        Location("s3://bucket/prefix").files()
    with pytest.raises(RuntimeError, match=r"horae\[sftp\]"):
        Location("sftp://host/~/x").files()


def test_changes_hand_out_new_and_changed_files(tmp_path):
    src = Source(name())
    (tmp_path / "a.jsonl").write_text("1\n")
    (tmp_path / "b.jsonl").write_text("2\n")
    loc = src.locations(default=str(tmp_path))[""]
    first = src.changes("", loc, "*.jsonl")
    assert list(first) == ["a.jsonl", "b.jsonl"]
    assert list(src.changes("", loc, "*.jsonl")) == ["a.jsonl", "b.jsonl"]  # not committed
    first.commit()
    assert len(src.changes("", loc, "*.jsonl")) == 0
    (tmp_path / "b.jsonl").write_text("2\n3\n")
    (tmp_path / "c.jsonl").write_text("4\n")
    assert list(src.changes("", loc, "*.jsonl")) == ["b.jsonl", "c.jsonl"]
    moved = Location(f"file://{tmp_path}")  # another url: read again
    assert len(src.changes("", moved, "*.jsonl")) == 3


def test_source_location_options():
    s = Source("x", location="/a", key="k", locations=dict(m="memory://b"))
    assert {k: v.url for k, v in s.locations().items()} == {"m": "memory://b", "k": "/a"}
    assert list(Source("y").locations()) == []


# --- the Claude source on top ------------------------------------------------------------

def test_claude_locations_from_options():
    c = ClaudeCode("c", hosts=dict(vm="devbox"), locations=dict(ci="s3://b/claude"))
    assert {k: v.url for k, v in c.locations().items()} == {
        "vm": "sftp://devbox/~/.claude/projects", "ci": "s3://b/claude"}
    assert {k: v.url for k, v in ClaudeCode("c").locations().items()} == {"local": "~/.claude/projects"}
    assert list(ClaudeCode("c", location="/x", key="box").locations()) == ["box"]


def test_claude_fetches_from_local_and_memory_locations(tmp_path):
    (tmp_path / "-work-parser").mkdir()
    f = tmp_path / "-work-parser" / "s1.jsonl"
    f.write_text(transcript("s1", "/work/parser/src", ["fix the lexer", "add tests"]))
    root = f"/{name()}"
    mem = fsspec.filesystem("memory")
    mem.pipe(f"{root}/-work-api/s2.jsonl",
             transcript("s2", "/work/api", ["<command-name>/review</command-name>"]).encode())
    src = ClaudeCode(name(), root="/work", locations=dict(dev=str(tmp_path), vm=f"memory://{root}"))

    src.fetch("2026-03-01", "2026-03-08")
    names = src.raw.names("*.jsonl.gz")
    assert len(names) == 2 and {n.split("-")[0] for n in names} == {"dev", "vm"}
    stored = [json.loads(line) for _, line in src.raw.lines("*.jsonl.gz")]
    assert {e["file"] for e in stored} == {"-work-parser/s1.jsonl", "-work-api/s2.jsonl"}
    assert not any("message" in e for e in stored)          # only the compact stream
    recs = list(src.convert())
    by_ws = {(r.subject.workspace, r.subject.repo, r.type) for r in recs}
    assert by_ws == {("dev", "parser", "prompt"), ("dev", "parser", "agent"),
                     ("vm", "api", "prompt"), ("vm", "api", "agent")}
    assert {r.text for r in recs if r.type == "prompt"} == {"fix the lexer", "add tests", "/review"}

    src.fetch("2026-03-01", "2026-03-08")                   # nothing new: nothing written
    assert len(src.raw.names("*.jsonl.gz")) == 2

    f.write_text(transcript("s1", "/work/parser/src", ["fix the lexer", "add tests", "ship it"]))
    src.fetch("2026-03-01", "2026-03-08")
    assert len(src.raw.names("*.jsonl.gz")) == 3
    prompts = [r.text for r in src.convert() if r.type == "prompt"]
    assert sorted(prompts) == ["/review", "add tests", "fix the lexer", "ship it"]  # deduplicated
