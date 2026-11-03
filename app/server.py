"""Local web app for reviewing weekly time sheets and submitting them to ClickUp.

Drafts live in data/drafts/<monday>.json. A week's draft is created from
suggest.py the first time it is opened and then only changed by the UI.

Usage: python3 app/server.py [PORT]   (default 8790, binds to 127.0.0.1)
"""

import copy
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import uuid
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

import suggest  # noqa: E402

TEAM, USER = "1234567", "12345678"
API = "https://api.clickup.com/api/v2"
STATIC = os.path.join(ROOT, "app", "static")
LOCK = threading.Lock()
TASK_CACHE = {}


# --- ClickUp --------------------------------------------------------------

def token():
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", "clickup-api-token", "-w"],
        text=True).strip()


def clickup(method, path, body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": token(), "Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=30))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ClickUp {method} {path}: {e.code} {e.read().decode()}")


def ms(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def week_bounds(monday):
    lo = datetime.combine(monday, datetime.min.time(), suggest.TZ)
    return lo, lo + timedelta(days=7)


def existing_entries(monday):
    lo, hi = week_bounds(monday)
    data = clickup("GET", f"/team/{TEAM}/time_entries?start_date="
                   f"{int(lo.timestamp() * 1000)}&end_date={int(hi.timestamp() * 1000)}"
                   f"&assignee={USER}&include_location_names=true")["data"]
    out = []
    for e in data:
        s = datetime.fromtimestamp(int(e["start"]) / 1000, timezone.utc)
        out.append(dict(
            id=e["id"], start=s.isoformat(),
            end=(s + timedelta(milliseconds=int(e["duration"]))).isoformat(),
            task=(e.get("task") or {}).get("name"),
            list=(e.get("task_location") or {}).get("list_name")))
    return out


# --- projects and tasks ---------------------------------------------------

# --- desktop activity (ActivityWatch; stays local, never sent to an LLM) ----

def desk(monday):
    """Per day: desk sessions (short breaks joined) and the watched span."""
    aw = suggest.activitywatch
    lo, _ = week_bounds(monday)
    out = []
    for i in range(7):
        s = lo + timedelta(days=i)
        cov = aw.coverage(s, s + timedelta(days=1))
        act = aw.active(s, s + timedelta(days=1), timedelta(minutes=5)) if cov else []
        out.append(dict(date=s.date().isoformat(),
                        covered=[t.isoformat() for t in cov] if cov else None,
                        sessions=[[a.isoformat(), b.isoformat()] for a, b in act]))
    return out


def desk_detail(start, end):
    return suggest.activitywatch.detail(datetime.fromisoformat(start), datetime.fromisoformat(end))


def history():
    with open("data/raw/clickup/entries.json") as f:
        return json.load(f)


def projects():
    """Config projects first, then other lists booked in the last year."""
    cfg = suggest.Projects("config/projects.toml").p
    out = [dict(list_id=p["clickup_list"], name=p["name"], key=k)
           for k, p in cfg.items()]
    known = {p["list_id"] for p in out}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=365)).timestamp() * 1000
    hours = Counter()
    names = {}
    for e in history():
        loc = e.get("task_location") or {}
        lst = loc.get("list_id")
        if lst and lst not in known and int(e["start"]) >= cutoff:
            hours[lst] += int(e["duration"])
            names[lst] = loc.get("list_name")
    out += [dict(list_id=k, name=names[k], key=None) for k, _ in hours.most_common()]
    return out


def tasks(list_id):
    """Tasks of a list: recently booked ones first, then open tasks from the
    API. Cached per server run."""
    if list_id in TASK_CACHE:
        return TASK_CACHE[list_id]
    last = {}
    for e in history():
        t = e.get("task") or {}
        if (e.get("task_location") or {}).get("list_id") == list_id and t.get("id"):
            if int(e["start"]) > last.get(t["id"], (0, ""))[0]:
                last[t["id"]] = (int(e["start"]), t["name"])
    out = [dict(id=k, name=v[1], recent=True)
           for k, v in sorted(last.items(), key=lambda x: -x[1][0])]
    seen = set(last)
    try:
        for page in range(5):
            res = clickup("GET", f"/list/{list_id}/task?page={page}"
                          "&order_by=updated&include_closed=true&subtasks=true")
            for t in res["tasks"]:
                if t["id"] not in seen:
                    out.append(dict(id=t["id"], name=t["name"], recent=False))
                    seen.add(t["id"])
            if res.get("last_page", True):
                break
    except Exception as e:  # history alone is still useful
        print("task fetch failed:", e, file=sys.stderr)
    TASK_CACHE[list_id] = out
    return out


# --- drafts ---------------------------------------------------------------

def draft_path(monday):
    return f"data/drafts/{monday}.json"


def new_draft(monday):
    days = suggest.build(monday)
    blocks, meta = [], []
    for d in days:
        for b in d["blocks"]:
            blocks.append(dict(
                id=uuid.uuid4().hex[:12], start=b["start"].isoformat(),
                end=b["end"].isoformat(), kind=b["kind"],
                list_id=b.get("list_id"), task_id=b.get("task_id"),
                task=b.get("task"), title=b.get("title"),
                repos=b.get("repos", []), why=b.get("why"),
                clickup_id=None))
        meta.append(dict(date=d["date"], off=d.get("off"), flags=d["flags"],
                         activity=[[a.isoformat(), b.isoformat()]
                                   for a, b in d.get("activity", [])]))
    # `suggested` keeps the untouched suggestion so edits can be learned from
    return dict(monday=monday.isoformat(), blocks=blocks, days=meta,
                suggested=copy.deepcopy(blocks),
                created=datetime.now(timezone.utc).isoformat())


def frozen(d, b):
    """Blocks nobody may change: submitted ones and those on locked days."""
    return bool(b.get("clickup_id")) or suggest.block_day(b) in set(d.get("locked_days", []))


def read_draft(monday):
    """Every read of a draft goes through here. A draft violating the
    invariants (written by an older version, or edited by hand) is repaired
    with the same overlap rule the passes use, flagged and stored again."""
    with open(draft_path(monday)) as f:
        d = json.load(f)
    try:
        check_invariants(d)
    except RuntimeError:
        locked = set(d.get("locked_days", []))
        blocks = [b for b in d["blocks"] if ms(b["end"]) > ms(b["start"])]
        d["blocks"] = []
        for day in d["days"]:
            flags = []
            d["blocks"] += suggest.resolve_overlaps(
                [b for b in blocks if suggest.block_day(b) == day["date"]], flags, locked)
            day["flags"] = [f"repaired: {f}" for f in flags] + day["flags"]
        save_draft(monday, d)
    return d


def load_draft(monday, regenerate=False):
    path = draft_path(monday)
    with LOCK:
        if os.path.exists(path) and not regenerate:
            return read_draft(monday)
        d = new_draft(monday)
        if regenerate and os.path.exists(path):
            # rebuild only what isn't frozen: locked days and submitted
            # blocks are carried over unchanged
            old = read_draft(monday)
            locked = set(old.get("locked_days", []))
            keep = [b for b in old["blocks"] if frozen(old, b)]
            keep_days = {suggest.block_day(b) for b in keep} | locked
            d["blocks"] = suggest.resolve_overlaps(
                keep + [b for b in d["blocks"] if suggest.block_day(b) not in locked],
                locked=keep_days)
            d["days"] = [o if o["date"] in locked else n for o, n in zip(old["days"], d["days"])]
            d["locked_days"] = sorted(locked)
        save_draft(monday, d)
        return d


def check_invariants(d):
    """The draft store refuses states that must never exist, whoever (UI, a
    pass, a bug) produced them."""
    spans = sorted((ms(b["start"]), ms(b["end"]), b.get("task") or b.get("title") or b["id"])
                   for b in d["blocks"])
    for s, e, what in spans:
        if e <= s:
            raise RuntimeError(f"block '{what}' ends before it starts")
    for a, b in zip(spans, spans[1:]):
        if b[0] < a[1]:
            raise RuntimeError(f"refusing to save overlapping entries: '{a[2]}' and '{b[2]}'")


def save_draft(monday, d):
    check_invariants(d)
    os.makedirs("data/drafts", exist_ok=True)
    tmp = draft_path(monday) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, draft_path(monday))


def update_blocks(monday, blocks):
    with LOCK:
        d = read_draft(monday)
        locked = set(d.get("locked_days", []))
        # frozen blocks stay as stored; incoming changes to them, and new or
        # moved blocks landing on a locked day, are ignored
        keep = [b for b in d["blocks"] if frozen(d, b)]
        keep_ids = {b["id"] for b in keep}
        d["blocks"] = keep + [b for b in blocks if b["id"] not in keep_ids
                              and suggest.block_day(b) not in locked]
        d["updated"] = datetime.now(timezone.utc).isoformat()
        save_draft(monday, d)
        return d


def set_lock(monday, day, lock):
    with LOCK:
        d = read_draft(monday)
        days = set(d.get("locked_days", []))
        (days.add if lock else days.discard)(day)
        d["locked_days"] = sorted(days)
        save_draft(monday, d)
        return d


def ai_tasks(monday, scope):
    import ai  # needs the venv (pydantic, anthropic)
    with LOCK:
        d = read_draft(monday)
    assignments, summary = ai.assign(d, scope)  # slow; don't hold the lock
    with LOCK:
        d = read_draft(monday)
        ai.apply(d, assignments)
        if scope == "all" and summary:
            d["ai_summary"] = summary
            # the AI's version of the suggestion, before any later edits
            d["suggested_ai"] = copy.deepcopy(d["blocks"])
        save_draft(monday, d)
    return dict(draft=d, assigned=len(assignments), summary=summary)


def tidy(monday):
    import ai
    with LOCK:
        d = ai.tidy(read_draft(monday))
        save_draft(monday, d)
        return d


def resolve(kind, ref):
    """ClickUp task or list from an id or a pasted URL."""
    ref = ref.strip().rstrip("/")
    if kind == "task":
        m = re.search(r"/t/(?:\d+/)?([a-z0-9]+)$", ref) or re.fullmatch(r"#?([a-z0-9]+)", ref)
        t = clickup("GET", f"/task/{m.group(1) if m else ref}")
        return dict(id=t["id"], name=t["name"], list_id=t["list"]["id"],
                    list_name=t["list"]["name"])
    m = re.search(r"/li/(\d+)", ref) or re.search(r"(\d{6,})", ref)
    lst = clickup("GET", f"/list/{m.group(1) if m else ref}")
    return dict(list_id=lst["id"], name=lst["name"])


def record_feedback(d):
    """Store what was suggested next to what was submitted, so recurring
    edits (trimmed days, renamed tasks, moved blocks) can become rules."""
    os.makedirs("data/feedback", exist_ok=True)
    with open(f"data/feedback/{d['monday']}.json", "w") as f:
        json.dump(dict(monday=d["monday"], submitted=d.get("submitted"),
                       suggested=d.get("suggested"),
                       suggested_ai=d.get("suggested_ai"),
                       final=d["blocks"]), f, indent=1)


SUBMITS = {}  # monday (ISO) -> progress of the running or last submission


def start_submit(monday):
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
            job["result"] = submit(monday, progress)
            job["state"] = "done"
        except Exception as e:
            job.update(state="error", error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return job


def submit_status(monday):
    return SUBMITS.get(monday.isoformat()) or dict(state="idle")


def submit(monday, progress=lambda done, total: None):
    with LOCK:
        d = read_draft(monday)
        todo = [b for b in d["blocks"] if not b.get("clickup_id")]
        bad = [b for b in todo if not b.get("list_id") or not (b.get("task_id") or b.get("task"))]
        if bad:
            raise RuntimeError(f"{len(bad)} block(s) without project or task")
        # never submit overlapping entries, also not against what's in ClickUp
        mine = {b.get("clickup_id") for b in d["blocks"]}
        spans = [(ms(b["start"]), ms(b["end"])) for b in d["blocks"]] + [
            (ms(e["start"]), ms(e["end"])) for e in existing_entries(monday)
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
                        t = clickup("POST", f"/list/{b['list_id']}/task",
                                    dict(name=b["task"].strip(), assignees=[int(USER)]))
                        new_tasks[key] = t["id"]
                        TASK_CACHE.pop(b["list_id"], None)
                    b["task_id"] = new_tasks[key]
                res = clickup("POST", f"/team/{TEAM}/time_entries", dict(
                    start=ms(b["start"]), duration=ms(b["end"]) - ms(b["start"]),
                    tid=b["task_id"], billable=False, description="",
                    assignee=int(USER)))
                b["clickup_id"] = str(res["data"]["id"])
                created += 1
                progress(created, len(todo))
            # signed off: the whole week is locked (a day can be unlocked
            # again to add something and submit once more)
            d["locked_days"] = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
        finally:
            # persist progress even if a request failed midway
            if created:
                d["submitted"] = datetime.now(timezone.utc).isoformat()
                record_feedback(d)
            save_draft(monday, d)
        return dict(created=created, new_tasks=len(new_tasks), draft=d)


# --- HTTP -----------------------------------------------------------------

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC, **kw)

    def log_message(self, fmt, *args):
        if "/api/" in str(args[0] if args else ""):
            super().log_message(fmt, *args)

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=suggest.to_json).encode()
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
            return tasks(q["list"])
        if method == "GET" and p == "/api/week":
            return load_draft(monday)
        if method == "GET" and p == "/api/existing":
            return existing_entries(monday)
        if method == "GET" and p == "/api/desk":
            return desk(monday)
        if method == "GET" and p == "/api/desk/detail":
            return desk_detail(q["start"], q["end"])
        if method == "GET" and p == "/api/notes":
            return dict(text=open("data/notes.md").read())
        if method == "POST" and p == "/api/regenerate":
            return load_draft(monday, regenerate=True)
        if method == "PUT" and p == "/api/week":
            return update_blocks(monday, self.body()["blocks"])
        if method == "POST" and p in ("/api/ai/gaps", "/api/ai/all"):
            return ai_tasks(monday, p.rsplit("/", 1)[1])
        if method == "POST" and p == "/api/lock":
            return set_lock(monday, q["date"], q.get("locked") == "1")
        if method == "POST" and p == "/api/tidy":
            return tidy(monday)
        if method == "GET" and p == "/api/resolve":
            return resolve(q["kind"], q["ref"])
        if method == "POST" and p == "/api/submit":
            return start_submit(monday)
        if method == "GET" and p == "/api/submit":
            return submit_status(monday)
        return None

    def handle_api(self, method):
        try:
            res = self.route(method)
            if res is None:
                return self.send_json(dict(error="not found"), 404)
            self.send_json(res)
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


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
    print(f"horae on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
