"""Local web app for reviewing weekly time sheets and submitting them to the
billing backend.

A week's draft is created from the suggestion pass the first time it is
opened and then only changed by the UI (see horae.drafts).

CLI: python -m horae serve [PORT]   (default 8790, binds to 127.0.0.1)
"""

import copy
import json
import os
import threading
from collections import Counter
from datetime import date, datetime, timedelta, UTC
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .. import backends, drafts, sources, storage, timeline
from ..blocks import TZ, block_day, seconds, subtract
from ..config import Projects
from ..drafts import LOCK
from ..passes.suggest import to_json
from ..passes.tidy import tidy as tidy_pass

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def week_bounds(monday):
    lo = datetime.combine(monday, datetime.min.time(), TZ)
    return lo, lo + timedelta(days=7)


# --- projects and tasks ---------------------------------------------------

def projects():
    """Configured projects first, then other lists booked in the last year."""
    cfg = Projects().p
    out = [dict(list_id=p["list"], name=p["name"], key=k) for k, p in cfg.items()]
    known = {p["list_id"] for p in out}
    cutoff = datetime.now(UTC) - timedelta(days=365)
    hours = Counter()
    names = {}
    for h in backends.load().history():
        lst = h["list_id"]
        if lst and lst not in known and h["start"] >= cutoff:
            hours[lst] += (h["end"] - h["start"]).total_seconds()
            names[lst] = h["list_name"]
    out += [dict(list_id=k, name=names[k], key=None) for k, _ in hours.most_common()]
    return out


def existing_entries(monday):
    return backends.load().existing(*week_bounds(monday))


# --- desktop activity (stays local, never sent to an LLM) -------------------

def desk(monday):
    """Per day: desk sessions (breaks up to 5 minutes joined), the span the
    presence source covered, and the times away (sleep, sports), which are
    taken out of the sessions."""
    lo, hi = week_bounds(monday)
    tl = timeline.build(lo, hi, roles={"presence", "absence"})
    out = []
    for i in range(7):
        s = lo + timedelta(days=i)
        p = tl.presence(s, s + timedelta(days=1), timedelta(minutes=5))
        away = tl.away(s, s + timedelta(days=1))
        cuts = sorted((a["start"], a["end"]) for a in away)
        sessions = [x for ss in p["sessions"] for x in subtract(ss, cuts)] if p else []
        out.append(dict(date=s.date().isoformat(),
                        covered=[t.isoformat() for t in p["covered"]] if p else None,
                        sessions=[[a.isoformat(), b.isoformat()] for a, b in sessions],
                        away=[dict(start=a["start"].isoformat(), end=a["end"].isoformat(),
                                   type=a["type"], source=a["source"]) for a in away]))
    return out


def desk_detail(start, end):
    start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
    return timeline.build(start, end, roles={"presence", "context"}).detail(start, end)


# --- passes -------------------------------------------------------------------

def ai_tasks(monday, scope):
    from ..ai import assign as ai  # needs pydantic (and anthropic for that backend)
    with LOCK:
        d = drafts.read(monday)
    assignments, summary = ai.assign(d, scope)  # slow; don't hold the lock
    with LOCK:
        d = drafts.read(monday)
        ai.apply(d, assignments)
        if scope == "all" and summary:
            d["ai_summary"] = summary
            # the AI's version of the suggestion, before any later edits
            d["suggested_ai"] = copy.deepcopy(d["blocks"])
        drafts.save(monday, d)
    return dict(draft=d, assigned=len(assignments), summary=summary)


def tidy(monday):
    with LOCK:
        d = tidy_pass(drafts.read(monday))
        drafts.save(monday, d)
        return d


# --- refreshing the data ---------------------------------------------------------

REFRESH = dict(state="idle")


def start_refresh():
    """Collect all sources (each from where its last run ended) in a
    background thread; the UI polls progress, then offers to regenerate."""
    from .. import collect
    global REFRESH
    with LOCK:
        if REFRESH["state"] == "running":
            return REFRESH
        REFRESH = job = dict(state="running", current=None, done=0, total=None)

    def progress(name, done, total):
        job.update(current=name, done=done, total=total)

    def run():
        try:
            job["results"] = collect.run("all", progress=progress)
            job["state"] = "done"
        except Exception as e:
            job.update(state="error", error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return job


# --- submission -----------------------------------------------------------------

SUBMITS = {}  # monday (ISO) -> progress of the running or last submission


def start_submit(monday, only_locked=False):
    """Submit in a background thread so the UI can poll progress."""
    key = monday.isoformat()
    job = SUBMITS.get(key)
    if job and job["state"] == "running":
        return job
    job = SUBMITS[key] = dict(state="running", done=0, total=None, error=None, result=None)

    def progress(done, total):
        job.update(done=done, total=total)

    def run():
        try:
            job["result"] = submit(monday, progress, only_locked)
            job["state"] = "done"
        except Exception as e:
            job.update(state="error", error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return job


def submit_status(monday):
    return SUBMITS.get(monday.isoformat()) or dict(state="idle")


def submit(monday, progress=lambda done, total: None, only_locked=False):
    """Create the week's unsubmitted blocks in the backend, then lock the
    whole week. With `only_locked`, only blocks on locked days are submitted
    and the other days stay open, to be signed off later; blocks submitted
    before are never sent again."""
    backend = backends.load()
    with LOCK:
        d = drafts.read(monday)
        if d is None:
            raise RuntimeError(f"no draft for the week of {monday}")
        todo = [b for b in d["blocks"] if not b.get("entry_id")]
        if only_locked:
            locked = set(d.get("locked_days") or [])
            if not locked:
                raise RuntimeError("no day is locked")
            todo = [b for b in todo if block_day(b) in locked]
        bad = [b for b in todo if not b.get("list_id") or not (b.get("task_id") or b.get("task"))]
        if bad:
            raise RuntimeError(f"{len(bad)} block(s) without project or task")
        # never submit overlapping entries, also not against what's booked
        mine = {b.get("entry_id") for b in d["blocks"]}
        spans = [(seconds(b["start"]), seconds(b["end"])) for b in d["blocks"]] + [
            (seconds(e["start"]), seconds(e["end"])) for e in existing_entries(monday)
            if e["id"] not in mine]
        spans.sort()
        if any(b[0] < a[1] for a, b in zip(spans, spans[1:])):
            raise RuntimeError("some entries overlap; fix them before submitting")
        created, new_tasks = 0, {}
        progress(0, len(todo))
        try:
            for b in sorted(todo, key=lambda b: b["start"]):
                if not b.get("task_id"):
                    key = (b["list_id"], b["task"].strip().lower())
                    if key not in new_tasks:
                        new_tasks[key] = backend.create_task(b["list_id"], b["task"].strip())
                    b["task_id"] = new_tasks[key]
                b["entry_id"] = backend.create_entry(b["start"], b["end"], b["task_id"])
                created += 1
                progress(created, len(todo))
            # signed off: the whole week is locked (a day can be unlocked
            # again to add something and submit once more); submitting the
            # locked days leaves the others open
            if not only_locked:
                d["locked_days"] = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
        finally:
            # persist progress even if a request failed midway
            if created:
                d["submitted"] = datetime.now(UTC).isoformat()
                drafts.record_feedback(d)
            drafts.save(monday, d)
        return dict(created=created, new_tasks=len(new_tasks), draft=d)


# --- HTTP -------------------------------------------------------------------------

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC, **kw)

    def end_headers(self):
        # revalidate every time, so a reload picks up changed front-end files
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, fmt, *args):
        if "/api/" in str(args[0] if args else ""):
            super().log_message(fmt, *args)

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=to_json).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"null")

    def route(self, method):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        monday = date.fromisoformat(q["monday"]) if "monday" in q else None
        p = url.path
        if method == "GET" and p == "/api/projects":
            return projects()
        if method == "GET" and p == "/api/tasks":
            return backends.load().tasks(q["list"])
        if method == "GET" and p == "/api/week":
            return drafts.load(monday)
        if method == "GET" and p == "/api/existing":
            return existing_entries(monday)
        if method == "GET" and p == "/api/desk":
            return desk(monday)
        if method == "GET" and p == "/api/desk/detail":
            return desk_detail(q["start"], q["end"])
        if method == "GET" and p == "/api/notes":
            from ..sources.notes import Notes
            return dict(text=next((s.text() for s in sources.load() if isinstance(s, Notes)), ""))
        if method == "POST" and p == "/api/regenerate":
            return drafts.load(monday, regenerate=True)
        if method == "PUT" and p == "/api/week":
            body = self.body()
            return drafts.update_blocks(monday, body["blocks"], body.get("rev"))
        if method == "POST" and p in ("/api/ai/gaps", "/api/ai/all"):
            return ai_tasks(monday, p.rsplit("/", 1)[1])
        if method == "POST" and p == "/api/lock":
            return drafts.set_lock(monday, q["date"], q.get("locked") == "1")
        if method == "POST" and p == "/api/tidy":
            return tidy(monday)
        if method == "GET" and p == "/api/resolve":
            return backends.load().resolve(q["kind"], q["ref"])
        if method == "POST" and p == "/api/refresh":
            return start_refresh()
        if method == "GET" and p == "/api/refresh":
            return REFRESH
        if method == "POST" and p == "/api/submit":
            return start_submit(monday, q.get("scope") == "locked")
        if method == "GET" and p == "/api/submit":
            return submit_status(monday)
        return None

    def handle_api(self, method):
        try:
            res = self.route(method)
            if res is None:
                return self.send_json(dict(error="not found"), 404)
            self.send_json(res)
        except storage.Conflict as e:
            self.send_json(dict(error=str(e), conflict=True), 409)
        except Exception as e:
            self.send_json(dict(error=str(e)), 500)

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self.handle_api("GET")
        super().do_GET()

    def do_PUT(self):
        self.handle_api("PUT")

    def do_POST(self):
        self.handle_api("POST")


def serve(port=8790):
    print(f"horae on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
