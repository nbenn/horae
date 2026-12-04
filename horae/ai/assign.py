"""AI step: choose a task (and, where missing, a project) for each block of a
week's draft.

The suggestion pass fixes times and mostly projects. This step looks at what
each source may tell about a block (timeline.describe, within each source's
privacy level: e.g. agent prompts, task directories, PR and issue titles,
commit messages) and picks an existing task
of the block's list or proposes a new one, keeping work streams consistent
across the week and with the weeks before. How you book time is described in
config/ai-conventions.md (template: conventions.md here) and becomes part of
the system prompt, as do the structured rules of config/conventions.toml
(horae/conventions.py). Blocks whose task those rules fix (one task per
project, repo or issue; meeting rules) are assigned without the model, and
the model's choices are corrected to them.

CLI: python -m horae ai MONDAY [--dump]   (prints the assignment, changes nothing)
"""

import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from pydantic import BaseModel

from .. import backends, conventions, storage, timeline
from ..blocks import TZ, block_day, seconds as ms
from ..config import Projects, path
from ..passes.tidy import tidy
from .providers import complete

COHERENCE_WEEKS = 2

SYSTEM = """\
You assign time-tracking blocks of a consultant's week to ClickUp tasks. The
times and the client/project (ClickUp list) of every block are already fixed;
you only decide which task within that list each block is booked on.

How the user books time:
{conventions}{rules}- Stay coherent over time, not just within the week: `previous_weeks` lists
  the tasks booked or planned in the two weeks before. When work continues a
  stream from there, use the same task (same id, or exactly the same name if it
  has no id yet) instead of inventing a new name for it.

Evidence per block, keyed by data source: `n` counts activity by type
(e.g. `prompt` for the user's prompts to coding agents, `commit`,
`pr_opened`, `pr_review` for GitHub activity), `repos`, `workspaces` and
`topics` say where it happened (topics like `rewrite-2-0` or
`123-plugin-api` are task directories and name the work item; `#12` is an
issue or PR number), and `items`, where given, list individual activities as
"HH:MM type [repo topic]: text" (prompts, PR and issue titles, commit
messages). Activity in a block can overlap several streams; pick the
dominant one.

- `this_week_fixed` lists tasks other blocks of this week are already booked
  on (set by the user or earlier passes). Reuse them where the work matches.
- A block without a list (`list_id` null) needs a project too: pick one from
  `projects` and return its id as `list_id`. For blocks that have a list,
  return that same `list_id`.

Return one entry per block id given. Use `task_id` for an existing task (from
the candidate list of the block's list, `previous_weeks` or `this_week_fixed`)
or `new_task` for a new name, never both. Keep `reason` to one short sentence citing the evidence. In `summary`,
describe the week's work streams in two or three sentences.
"""


def system(conv=None, projects=None):
    """The system prompt with your booking conventions: the free text
    (config/ai-conventions.md, else the generic one shipped with horae) and
    the structured rules (config/conventions.toml), if any."""
    p = path("ai-conventions.md")
    if not os.path.exists(p):
        p = os.path.join(os.path.dirname(__file__), "conventions.md")
    projects = projects or Projects()
    conv = conv or conventions.load(projects=projects)
    with open(p) as f:
        text = f.read()
    if text and not text.endswith("\n"):
        text += "\n"
    return SYSTEM.replace("{conventions}", text).replace("{rules}", conv.prompt(projects))


class Assignment(BaseModel):
    block_id: str
    list_id: str
    task_id: str | None
    new_task: str | None
    reason: str


class Result(BaseModel):
    assignments: list[Assignment]
    summary: str


# --- evidence --------------------------------------------------------------

def evidence(block, events):
    """What the model may see of the `work` records within the block, per
    source (timeline.describe enforces each source's privacy level)."""
    s, e = ms(block["start"]), ms(block["end"])
    return timeline.describe([ev for ev in events if s <= ev.start.timestamp() < e])


def candidates(list_ids, before, days=120):
    """Recently booked tasks per list with hours and last use."""
    lo = before - timedelta(days=days)
    agg = defaultdict(lambda: [0.0, None, None])
    for h in backends.load().history():
        if h["list_id"] in list_ids and lo <= h["start"] < before and h["task_id"]:
            a = agg[(h["list_id"], h["task_id"])]
            a[0] += (h["end"] - h["start"]).total_seconds() / 3600
            a[1] = max(a[1] or h["start"], h["start"])
            a[2] = h["task"]
    out = defaultdict(list)
    for (lst, tid), (hrs, last, name) in sorted(agg.items(), key=lambda x: -x[1][1].timestamp()):
        out[lst].append(dict(id=tid, name=name, hours=round(hrs, 1),
                             last_used=last.date().isoformat()))
    return out


def previous_streams(monday, list_ids, weeks=COHERENCE_WEEKS):
    """Tasks booked (ClickUp history) or planned (earlier drafts) in the
    `weeks` weeks before `monday`, per list, with hours. This is the rolling
    window the model should stay coherent with."""
    lo = datetime.combine(monday - timedelta(weeks=weeks), datetime.min.time(), TZ)
    hi = datetime.combine(monday, datetime.min.time(), TZ)
    agg = {}

    def add(lst, tid, name, hrs, day, source):
        if lst not in list_ids or not name:
            return
        a = agg.setdefault((lst, tid or name.lower()), dict(
            list_id=lst, task_id=tid, task=name, hours=0.0, days=set(), source=source))
        a["hours"] += hrs
        a["days"].add(day)
        a["task_id"] = a["task_id"] or tid

    for h in backends.load().history():
        if lo <= h["start"] < hi:
            add(h["list_id"], h["task_id"], h["task"],
                (h["end"] - h["start"]).total_seconds() / 3600, h["start"].date(), "clickup")
    for w in range(1, weeks + 1):
        d = storage.load().read((monday - timedelta(weeks=w)).isoformat())
        if d is None:
            continue
        for b in d["blocks"]:
            if b.get("entry_id"):
                continue  # already counted if the history is fresh
            s = datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
            e = datetime.fromisoformat(b["end"].replace("Z", "+00:00"))
            add(b.get("list_id"), b.get("task_id"), b.get("task"),
                (e - s).total_seconds() / 3600, s.date(), "draft")
    out = sorted(agg.values(), key=lambda a: -a["hours"])
    for a in out:
        a["hours"] = round(a["hours"], 1)
        a["days"] = len(a["days"])
    return out


def needs_ai(b, scope, locked=()):
    """Blocks the AI may change. scope "gaps": only blocks missing a project
    or task; "all": everything the user hasn't set by hand. Never blocks on
    locked days or already submitted ones."""
    if b.get("entry_id") or b.get("task_source") == "user" or block_day(b) in locked:
        return False
    missing = not b.get("list_id") or not (b.get("task_id") or b.get("task"))
    if scope == "gaps":
        return missing
    # meetings that already map to a task (via booking history) stay as they are
    return missing or not (b["kind"] == "meeting" and b.get("task_id"))


def list_names(projects, start):
    """Names of the projects' lists, plus every list booked in the year
    before `start`, so e.g. admin work has a home."""
    names = {p["list"]: p["name"] for p in projects.p.values()}
    for h in backends.load().history():
        if h["list_id"] and h["start"] >= start - timedelta(days=365):
            names.setdefault(h["list_id"], h["list_name"])
    return names


def ruled(blocks, projects, conv, names):
    """Assignments the booking conventions fix (no model needed), by block
    id; task ids are resolved later."""
    out = {}
    for b in blocks:
        d = conv.determined(b, projects, names.get(b.get("list_id")))
        if d:
            out[b["id"]] = dict(list_id=b["list_id"], task_id=None, task=d[0],
                                reason=d[1], source="convention")
    return out


def build_request(draft, scope="all", conv=None):
    monday = date.fromisoformat(draft["monday"])
    start = datetime.combine(monday, datetime.min.time(), TZ)
    projects = Projects()
    conv = conv or conventions.load(projects=projects)
    lo, hi = start, start + timedelta(days=7)
    tl = timeline.build(lo, hi, roles={"work", "annotation"}, projects=projects)
    events = tl.work()
    locked = set(draft.get("locked_days", []))
    names = list_names(projects, start)
    todo = [b for b in draft["blocks"] if needs_ai(b, scope, locked)]
    fixed_by_rule = ruled(todo, projects, conv, names)
    blocks = [b for b in todo if b["id"] not in fixed_by_rule]
    lists = {b["list_id"] for b in blocks if b.get("list_id")}
    if any(not b.get("list_id") for b in blocks):
        lists |= set(names)  # the model has to pick a project for these
    cands = candidates(lists, start)
    items = []
    for b in sorted(blocks, key=lambda b: b["start"]):
        s = datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(TZ)
        e = datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(TZ)
        item = dict(id=b["id"], when=f"{s:%a %d.%m. %H:%M}-{e:%H:%M}",
                    list=names.get(b.get("list_id"), b.get("list_id")),
                    list_id=b.get("list_id"), kind=b["kind"],
                    current_task=b.get("task"))
        if b["kind"] == "meeting":
            # withheld if its source may not show anything to the model
            item["title"] = b.get("title") if b.get("llm") != "none" else "(private)"
        else:
            item.update(evidence(b, events))
        items.append(item)
    # tasks the rest of the week already uses, to stay consistent with them
    fixed = Counter()
    for b in draft["blocks"]:
        r = fixed_by_rule.get(b["id"])
        task_id, task = (None, r["task"]) if r else (b.get("task_id"), b.get("task"))
        if b not in blocks and task:
            fixed[(names.get(b.get("list_id"), b.get("list_id")), task_id, task)] += \
                (ms(b["end"]) - ms(b["start"])) / 3600
    week_tasks = [dict(list=lst, task_id=t, task=n, hours=round(h, 1))
                  for (lst, t, n), h in fixed.most_common()]
    notes = [f"{n['start']}{'..' + str(n['end']) if n['end'] != n['start'] else ''}: {n['text']}"
             for n in tl.notes() if n["llm"] != "none"]
    prev = previous_streams(monday, lists)
    for p in prev:
        p["list"] = names.get(p.pop("list_id"), "?")
    payload = dict(
        week=f"{monday} - {monday + timedelta(days=6)}",
        notes=notes,
        previous_weeks=prev,
        this_week_fixed=week_tasks,
        projects=[dict(list_id=k, name=v) for k, v in names.items()],
        candidate_tasks={names.get(k, k) + f" ({k})": v for k, v in cands.items()},
        blocks=items)
    return blocks, payload


# --- model call --------------------------------------------------------------

def assign(draft, scope="all"):
    """Run the AI step; returns (assignments by block id, summary). Blocks
    whose task the booking conventions fix are assigned without the model."""
    projs = Projects()
    conv = conventions.load(projects=projs)
    blocks, payload = build_request(draft, scope, conv)
    names = {p["list_id"]: p["name"] for p in payload["projects"]}
    locked = set(draft.get("locked_days", []))
    out = ruled([b for b in draft["blocks"] if needs_ai(b, scope, locked)], projs, conv, names)
    if not blocks and not out:
        return {}, None
    if blocks:
        user = ("Assign a task to each block of this week.\n\n"
                + json.dumps(payload, indent=1, ensure_ascii=False))
        result = complete(system(conv, projs), user, Result)
    else:
        result = Result(assignments=[], summary="All blocks assigned by the booking conventions.")
    valid = {b["id"]: b for b in blocks}
    monday = date.fromisoformat(draft["monday"])
    projects = set(names)
    lists = projects | {b["list_id"] for b in blocks if b.get("list_id")}
    known = {(lst, t["id"]): t["name"]
             for lst, ts in candidates(lists, datetime.combine(
                 monday, datetime.min.time(), TZ)).items()
             for t in ts}
    known.update({(p["list_id"], p["task_id"]): p["task"]
                  for p in previous_streams(monday, lists) if p["task_id"]})
    known.update({(b["list_id"], b["task_id"]): b["task"]
                  for b in draft["blocks"] if b.get("task_id") and b.get("list_id")})
    by_name = {(lst, n.strip().lower()): tid for (lst, tid), n in known.items() if n}
    for a in result.assignments:
        b = valid.get(a.block_id)
        if not b:
            continue
        lst = b.get("list_id") or (a.list_id if a.list_id in projects else None)
        if not lst:
            continue
        if a.task_id and (lst, a.task_id) in known:
            out[a.block_id] = dict(list_id=lst, task_id=a.task_id,
                                   task=known[(lst, a.task_id)], reason=a.reason)
        elif a.new_task:
            out[a.block_id] = dict(list_id=lst, task_id=None,
                                   task=a.new_task.strip(), reason=a.reason)
        else:
            continue
        # the conventions win over the model where they fix the task (e.g.
        # for a block the model just gave a project)
        d = conv.determined(dict(b, list_id=lst), projs, names.get(lst))
        if d and d[0].strip().lower() != out[a.block_id]["task"].strip().lower():
            out[a.block_id] = dict(list_id=lst, task_id=None, task=d[0],
                                   reason=f"{d[1]} (model: {a.reason})", source="convention")
    # tasks named by the conventions: the existing task of that name, if any
    for a in out.values():
        if a.get("source") == "convention" and not a["task_id"]:
            a["task_id"] = by_name.get((a["list_id"], a["task"].strip().lower()))
            if a["task_id"]:
                a["task"] = known[(a["list_id"], a["task_id"])]
    return out, result.summary


def apply(draft, assignments):
    locked = set(draft.get("locked_days", []))
    for b in draft["blocks"]:
        a = assignments.get(b["id"])
        # the draft may have changed while the model ran (e.g. a day got locked)
        if a and needs_ai(b, "all", locked):
            b["list_id"], b["task_id"], b["task"] = a["list_id"], a["task_id"], a["task"]
            b["task_source"] = a.get("source", "ai")
            b["ai_reason"] = a["reason"]
    return tidy(draft)
