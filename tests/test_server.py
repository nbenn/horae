import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from horae import backends
from horae.web.server import Handler

pytestmark = pytest.mark.usefixtures("clean_drafts")
MON = "2026-03-02"


@pytest.fixture(scope="module")
def url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def call(url, method, path, body=None):
    req = urllib.request.Request(url + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_static_page(url):
    with urllib.request.urlopen(url + "/") as r:
        assert b"<title>horae</title>" in r.read()
        assert r.headers["Cache-Control"] == "no-cache"  # reloads pick up new front-end files


def test_read_endpoints(url):
    status, projects = call(url, "GET", "/api/projects")
    assert status == 200
    assert [(p["list_id"], p["key"]) for p in projects] == [("L1", "acme"), ("L2", "internal"), ("L3", None)]
    _, tasks = call(url, "GET", "/api/tasks?list=L1")
    assert [t["name"] for t in tasks] == ["parser", "Meetings"]  # history only, no network
    _, desk = call(url, "GET", f"/api/desk?monday={MON}")
    thu = desk[3]
    # the ride 14:30-15:30 is cut out of the afternoon session and shown apart
    assert thu["date"] == "2026-03-05" and len(thu["sessions"]) == 3
    assert [(a["type"], a["start"][11:16], a["end"][11:16]) for a in thu["away"]] == [
        ("cycling", "14:30", "15:30")]
    assert [a["type"] for a in desk[1]["away"]] == ["sleep"]   # Tue until 07:00
    _, detail = call(url, "GET", "/api/desk/detail?start=2026-03-05T09:00:00%2B01:00"
                                 "&end=2026-03-05T12:00:00%2B01:00")
    assert detail["apps"][0]["app"] == "Editor"
    _, notes = call(url, "GET", "/api/notes")
    assert "worked offline" in notes["text"]
    assert call(url, "GET", "/api/nope")[0] == 404


def test_edit_lock_and_refuse_overlaps(url):
    _, week = call(url, "GET", f"/api/week?monday={MON}")
    blocks = week["blocks"]
    a, b = blocks[:2]
    status, err = call(url, "PUT", f"/api/week?monday={MON}",
                       dict(blocks=[dict(a, end=b["end"])] + blocks[1:]))
    assert status == 500 and "overlapping" in err["error"]
    _, week = call(url, "POST", f"/api/lock?monday={MON}&date=2026-03-03&locked=1")
    assert week["locked_days"] == ["2026-03-03"]
    _, week = call(url, "POST", f"/api/tidy?monday={MON}")
    assert len(week["blocks"]) == len(blocks)


def test_edits_from_a_stale_window_get_409(url):
    _, week = call(url, "GET", f"/api/week?monday={MON}")
    status, saved = call(url, "PUT", f"/api/week?monday={MON}",
                         dict(blocks=week["blocks"][1:], rev=week["rev"]))
    assert status == 200 and saved["rev"] != week["rev"]
    status, err = call(url, "PUT", f"/api/week?monday={MON}",   # another window, still on the old rev
                       dict(blocks=week["blocks"], rev=week["rev"]))
    assert status == 409 and err["conflict"] and "changed elsewhere" in err["error"]
    _, now = call(url, "GET", f"/api/week?monday={MON}")
    assert now["rev"] == saved["rev"] and len(now["blocks"]) == len(week["blocks"]) - 1


def test_submit_creates_tasks_and_entries_then_locks_the_week(url):
    fake = backends.load()
    fake.created.clear()
    _, week = call(url, "GET", f"/api/week?monday={MON}")
    # incomplete blocks block submission
    status, job = call(url, "POST", f"/api/submit?monday={MON}")
    while job["state"] == "running":
        time.sleep(0.05)
        _, job = call(url, "GET", f"/api/submit?monday={MON}")
    assert job["state"] == "error" and "without project or task" in job["error"]

    for b in week["blocks"]:
        b["list_id"] = b["list_id"] or "L2"
        b["task"] = b["task"] or "pairing"
    call(url, "PUT", f"/api/week?monday={MON}", dict(blocks=week["blocks"]))
    _, job = call(url, "POST", f"/api/submit?monday={MON}")
    while job["state"] == "running":
        time.sleep(0.05)
        _, job = call(url, "GET", f"/api/submit?monday={MON}")
    assert job["state"] == "done", job
    res = job["result"]
    assert res["created"] == len(week["blocks"])
    kinds = [c[0] for c in fake.created]
    assert kinds.count("entry") == len(week["blocks"])
    assert {c[2] for c in fake.created if c[0] == "task"} == {"pairing", "api"}
    d = res["draft"]
    assert all(b["entry_id"] for b in d["blocks"]) and len(d["locked_days"]) == 7


def submit(url, scope=""):
    _, job = call(url, "POST", f"/api/submit?monday={MON}{scope}")
    while job["state"] == "running":
        time.sleep(0.05)
        _, job = call(url, "GET", f"/api/submit?monday={MON}")
    return job


def test_submit_locked_days_only_then_the_rest(url):
    fake = backends.load()
    fake.created.clear()
    _, week = call(url, "GET", f"/api/week?monday={MON}")
    job = submit(url, "&scope=locked")
    assert job["state"] == "error" and "no day is locked" in job["error"]
    tue = [b for b in week["blocks"] if b["start"].startswith("2026-03-03")]
    assert tue and len(tue) < len(week["blocks"])
    # only Tuesday is complete: blocks missing a task elsewhere don't matter
    for b in tue:
        b["list_id"] = b["list_id"] or "L2"
        b["task"] = b["task"] or "pairing"
    call(url, "PUT", f"/api/week?monday={MON}", dict(blocks=week["blocks"]))
    call(url, "POST", f"/api/lock?monday={MON}&date=2026-03-03&locked=1")
    job = submit(url, "&scope=locked")
    assert job["state"] == "done", job
    d = job["result"]["draft"]
    assert job["result"]["created"] == len(tue)
    assert d["locked_days"] == ["2026-03-03"]   # the rest of the week stays open
    assert {b["start"][:10] for b in d["blocks"] if b.get("entry_id")} == {"2026-03-03"}

    # later the rest: what was submitted before isn't sent again
    for b in d["blocks"]:
        b["list_id"] = b["list_id"] or "L2"
        b["task"] = b["task"] or "pairing"
    call(url, "PUT", f"/api/week?monday={MON}", dict(blocks=d["blocks"]))
    job = submit(url)
    assert job["state"] == "done", job
    assert job["result"]["created"] == len(d["blocks"]) - len(tue)
    assert sum(c[0] == "entry" for c in fake.created) == len(d["blocks"])
    assert len(job["result"]["draft"]["locked_days"]) == 7


def test_submit_refuses_overlap_with_booked_entries(url):
    fake = backends.load()
    _, week = call(url, "GET", f"/api/week?monday={MON}")
    for b in week["blocks"]:
        b["list_id"] = b["list_id"] or "L2"
        b["task"] = b["task"] or "pairing"
    call(url, "PUT", f"/api/week?monday={MON}", dict(blocks=week["blocks"]))
    b = week["blocks"][0]
    fake.booked = [dict(id="old", start=b["start"], end=b["end"], task="x", list="y")]
    try:
        _, job = call(url, "POST", f"/api/submit?monday={MON}")
        while job["state"] == "running":
            time.sleep(0.05)
            _, job = call(url, "GET", f"/api/submit?monday={MON}")
        assert job["state"] == "error" and "overlap" in job["error"]
    finally:
        fake.booked = []


def test_refresh_collects_in_the_background(url, monkeypatch):
    from horae import collect
    calls = []

    def fake(name="all", frm=None, to=None, progress=lambda *a: None):
        calls.append((name, frm, to))
        progress("github", 0, 2)
        return [dict(name="github", state="done", range=["2026-03-01", "2026-03-08"]),
                dict(name="zoom", state="skipped", reason="nothing to collect")]

    monkeypatch.setattr(collect, "run", fake)
    _, job = call(url, "POST", "/api/refresh")
    while job["state"] == "running":
        time.sleep(0.05)
        _, job = call(url, "GET", "/api/refresh")
    assert job["state"] == "done" and [r["state"] for r in job["results"]] == ["done", "skipped"]
    assert calls == [("all", None, None)]   # every source from its own cursor
