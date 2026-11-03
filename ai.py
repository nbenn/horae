"""AI step: choose a ClickUp task for each block of a week's draft.

The deterministic pass (suggest.py) fixes times and projects. This step looks
at what was actually done in each block (Claude prompts, task directories, PR
and issue titles, commit messages) and picks an existing task of the block's
ClickUp list or proposes a new one, keeping work streams consistent across the
week.

Backends, tried in order:
  1. synthetic.new (OpenAI-compatible), key from the Keychain (service
     `synthetic-api-key`), model from HORAE_AI_MODEL (default
     `syn:large:text`)
  2. Anthropic API, key from the Keychain (service `anthropic-api-key`)
  3. the `claude` CLI in print mode (uses the CLI's own login)

Usage: .venv/bin/python ai.py MONDAY   (prints the assignment, changes nothing)
"""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from pydantic import BaseModel

import suggest

MODEL = "claude-opus-5-5"
SYNTHETIC_URL = "https://api.synthetic.new/openai/v1/chat/completions"
SYNTHETIC_MODEL = os.environ.get("HORAE_AI_MODEL", "syn:large:text")
MAX_PROMPTS = 25
MAX_GH = 25
COHERENCE_WEEKS = 2

SYSTEM = """\
You assign time-tracking blocks of a consultant's week to ClickUp tasks. The
times and the client/project (ClickUp list) of every block are already fixed;
you only decide which task within that list each block is booked on.

How the user books time:
- What matters for billing is the total per client. Which task within a client
  a block goes to is secondary; for some projects the client
  barely cares. Still, tasks should describe the actual work streams of the
  week, not just the repository that happened to see the most activity.
- Tasks are work streams, usually spanning a few days to a few weeks. Typical
  names: "parser: error recovery", "api v2", "docs overhaul",
  "core/ui improvements". Short, lower case unless a proper name, often
  "<package>: <topic>" or "<topic> v<n>".
- Prefer few, coherent tasks per week (typically 2-5 per project). Use the same
  task for related work across days. Don't create a task per block or per PR.
- Reuse an existing task when it genuinely describes the work. Create a new one
  when the work is a new stream (e.g. a large rewrite or new component); new
  tasks may be reused by several blocks.
- Stay coherent over time, not just within the week: `previous_weeks` lists
  the tasks booked or planned in the two weeks before. When work continues a
  stream from there, use the same task (same id, or exactly the same name if it
  has no id yet) instead of inventing a new name for it.

Evidence per block: the user's prompts to coding agents (with the repository
or task directory they ran in; task directories like `rewrite-2-0` or
`123-plugin-api` name the work item), and GitHub activity (PRs, issues,
reviews, commits with their titles). Activity in a block can overlap several
streams; pick the dominant one.

Return one entry per block id given. Use `task_id` for an existing task (from
the candidate list of the block's list) or `new_task` for a new name, never
both. Keep `reason` to one short sentence citing the evidence. In `summary`,
describe the week's work streams in two or three sentences.
"""


class Assignment(BaseModel):
    block_id: str
    task_id: str | None
    new_task: str | None
    reason: str


class Result(BaseModel):
    assignments: list[Assignment]
    summary: str


# --- evidence --------------------------------------------------------------

def prompt_text(text):
    """Readable form of a user prompt; slash commands become '/cmd args'."""
    if not text:
        return None
    m = re.search(r"<command-name>(.*?)</command-name>", text)
    if m:
        args = re.search(r"<command-args>(.*?)(</command-args>|$)", text, re.S)
        return f"{m.group(1)} {args.group(1).strip() if args else ''}".strip()
    if text.startswith("<"):
        return None
    return " ".join(text.split())[:240]


def task_dir(cwd):
    m = re.search(r"\.tasks/([^/]+)", cwd or "")
    return m.group(1) if m else None


def evidence(block, claude, github):
    s = datetime.fromisoformat(block["start"].replace("Z", "+00:00"))
    e = datetime.fromisoformat(block["end"].replace("Z", "+00:00"))
    prompts, seen = [], set()
    dirs = Counter()
    for ev in claude:
        if not s <= ev["t"] < e:
            continue
        if ev.get("cwd"):
            dirs[task_dir(ev["cwd"]) or ev["repo"]] += 1
        txt = prompt_text(ev["text"]) if ev["human"] else None
        if txt and txt not in seen:
            seen.add(txt)
            where = task_dir(ev["cwd"]) or ev["repo"] or "~/projects"
            prompts.append(f"{ev['t']:%H:%M} [{where}] {txt}")
    gh, seen = [], set()
    for ev in github:
        if not s <= ev["t"] < e:
            continue
        key = (ev["kind"], ev["repo"], ev.get("number"), ev.get("title"))
        if key in seen:
            continue
        seen.add(key)
        num = f"#{ev['number']}" if ev.get("number") else ""
        gh.append(f"{ev['kind']} {ev['repo']}{num}: {ev.get('title') or ''}")
    return dict(
        prompts=prompts[:MAX_PROMPTS], n_prompts=len(prompts),
        github=gh[:MAX_GH], n_github=len(gh),
        dirs=[d for d, _ in dirs.most_common(6) if d])


def candidates(list_ids, before, days=120):
    """Recently booked tasks per list with hours and last use."""
    lo = before - timedelta(days=days)
    agg = defaultdict(lambda: [0.0, None, None])
    for h in suggest.clickup_history():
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
    lo = datetime.combine(monday - timedelta(weeks=weeks), datetime.min.time(), suggest.TZ)
    hi = datetime.combine(monday, datetime.min.time(), suggest.TZ)
    agg = {}

    def add(lst, tid, name, hrs, day, source):
        if lst not in list_ids or not name:
            return
        a = agg.setdefault((lst, tid or name.lower()), dict(
            list_id=lst, task_id=tid, task=name, hours=0.0, days=set(), source=source))
        a["hours"] += hrs
        a["days"].add(day)
        a["task_id"] = a["task_id"] or tid

    for h in suggest.clickup_history():
        if lo <= h["start"] < hi:
            add(h["list_id"], h["task_id"], h["task"],
                (h["end"] - h["start"]).total_seconds() / 3600, h["start"].date(), "clickup")
    for w in range(1, weeks + 1):
        path = f"data/drafts/{monday - timedelta(weeks=w)}.json"
        if not os.path.exists(path):
            continue
        with open(path) as f:
            for b in json.load(f)["blocks"]:
                if b.get("clickup_id"):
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


def build_request(draft):
    monday = date.fromisoformat(draft["monday"])
    start = datetime.combine(monday, datetime.min.time(), suggest.TZ)
    projects = suggest.Projects("config/projects.toml")
    events = suggest.claude_events(projects)
    gh = suggest.github_events(projects)
    lo, hi = start, start + timedelta(days=7)
    claude = sorted((e for e in events if lo <= e["t"] < hi), key=lambda e: e["t"])
    github = sorted((e for e in gh if lo <= e["t"] < hi), key=lambda e: e["t"])
    # meetings that already map to a task (via booking history) stay as they are
    blocks = [b for b in draft["blocks"]
              if not b.get("clickup_id") and b.get("list_id")
              and b.get("task_source") != "user"
              and not (b["kind"] == "meeting" and b.get("task_id"))]
    lists = {b["list_id"] for b in blocks}
    names = {p["clickup_list"]: p["name"] for p in projects.p.values()}
    cands = candidates(lists, start)
    items = []
    for b in sorted(blocks, key=lambda b: b["start"]):
        s = datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(suggest.TZ)
        e = datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(suggest.TZ)
        item = dict(id=b["id"], when=f"{s:%a %d.%m. %H:%M}-{e:%H:%M}",
                    list=names.get(b["list_id"], b["list_id"]), list_id=b["list_id"],
                    kind=b["kind"], current_task=b.get("task"))
        if b["kind"] == "meeting":
            item["title"] = b.get("title")
        else:
            item.update(evidence(b, claude, github))
        items.append(item)
    notes = [f"{n['start']}{'..' + str(n['end']) if n['end'] != n['start'] else ''}: {n['text']}"
             for n in suggest.read_notes()
             if lo.date() <= n["end"] and n["start"] < hi.date()]
    prev = previous_streams(monday, lists)
    for p in prev:
        p["list"] = names.get(p.pop("list_id"), "?")
    payload = dict(
        week=f"{monday} - {monday + timedelta(days=6)}",
        notes=notes,
        previous_weeks=prev,
        candidate_tasks={names.get(k, k) + f" ({k})": v for k, v in cands.items()},
        blocks=items)
    return blocks, payload


# --- model call --------------------------------------------------------------

def keychain(service):
    try:
        return subprocess.check_output(
            ["security", "find-generic-password", "-s", service, "-w"],
            text=True, stderr=subprocess.DEVNULL).strip()
    except subprocess.CalledProcessError:
        return None


def parse_result(text):
    """Validate model output, tolerating a ```json fence around it."""
    m = re.search(r"\{.*\}", text, re.S)
    return Result.model_validate_json(m.group(0) if m else text)


def call_synthetic(key, user):
    schema = Result.model_json_schema()
    messages = [
        {"role": "system", "content": SYSTEM + "\nAnswer with a single JSON object "
         "matching this schema, nothing else:\n" + json.dumps(schema)},
        {"role": "user", "content": user},
    ]

    def post(response_format):
        body = dict(model=SYNTHETIC_MODEL, messages=messages, max_tokens=32000,
                    response_format=response_format)
        req = urllib.request.Request(
            SYNTHETIC_URL, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.load(r)["choices"][0]["message"]["content"]

    try:
        text = post({"type": "json_schema", "json_schema": {
            "name": "assignments", "schema": schema, "strict": True}})
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise RuntimeError(f"synthetic: {e.code} {e.read().decode()[:300]}")
        text = post({"type": "json_object"})  # model without schema support
    try:
        return parse_result(text)
    except ValueError:
        # one retry with the validation problem spelled out
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": "That was not valid JSON for the "
                         "schema. Reply with the corrected JSON object only."})
        return parse_result(post({"type": "json_object"}))


def call_api(key, user):
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    response = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": user}],
        output_format=Result,
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("model refused the request")
    return response.parsed_output


def call_cli(user):
    cmd = ["claude", "-p", "--tools", "", "--strict-mcp-config",
           "--no-session-persistence", "--output-format", "json",
           "--model", MODEL, "--system-prompt", SYSTEM,
           "--json-schema", json.dumps(Result.model_json_schema())]
    res = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=900)
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed: {res.stderr or res.stdout}"[:500])
    if out.get("is_error"):
        raise RuntimeError(f"claude CLI: {out.get('result')}")
    return Result.model_validate(out["structured_output"])


def assign(draft):
    """Run the AI step; returns (assignments by block id, summary)."""
    blocks, payload = build_request(draft)
    if not blocks:
        return {}, "nothing to assign"
    user = ("Assign a task to each block of this week.\n\n"
            + json.dumps(payload, indent=1, ensure_ascii=False))
    if key := keychain("synthetic-api-key"):
        result = call_synthetic(key, user)
    elif key := keychain("anthropic-api-key"):
        result = call_api(key, user)
    else:
        result = call_cli(user)
    valid = {b["id"]: b for b in blocks}
    monday = date.fromisoformat(draft["monday"])
    lists = {b["list_id"] for b in blocks}
    known = {(lst, t["id"]): t["name"]
             for lst, ts in candidates(lists, datetime.combine(
                 monday, datetime.min.time(), suggest.TZ)).items()
             for t in ts}
    known.update({(p["list_id"], p["task_id"]): p["task"]
                  for p in previous_streams(monday, lists) if p["task_id"]})
    out = {}
    for a in result.assignments:
        b = valid.get(a.block_id)
        if not b:
            continue
        if a.task_id and (b["list_id"], a.task_id) in known:
            out[a.block_id] = dict(task_id=a.task_id, task=known[(b["list_id"], a.task_id)],
                                   reason=a.reason)
        elif a.task_id == b.get("task_id") and b.get("task_id"):
            out[a.block_id] = dict(task_id=b["task_id"], task=b["task"], reason=a.reason)
        elif a.new_task:
            out[a.block_id] = dict(task_id=None, task=a.new_task.strip(), reason=a.reason)
    return out, result.summary


def apply(draft, assignments):
    for b in draft["blocks"]:
        a = assignments.get(b["id"])
        if a and not b.get("clickup_id") and b.get("task_source") != "user":
            b["task_id"], b["task"] = a["task_id"], a["task"]
            b["task_source"] = "ai"
            b["ai_reason"] = a["reason"]
    return merge_adjacent(draft)


def merge_adjacent(draft):
    """Join touching work blocks booked on the same task. suggest.py splits
    long stretches so parts can go to different tasks; once they share one,
    the split has no purpose."""
    def key(b):
        return (b.get("list_id"), b.get("task_id") or (b.get("task") or "").lower())

    out = []
    for b in sorted(draft["blocks"], key=lambda b: ms(b["start"])):
        prev = out[-1] if out else None
        if (prev and b["kind"] == prev["kind"] == "work"
                and not b.get("clickup_id") and not prev.get("clickup_id")
                and key(b) == key(prev) and key(b)[1]
                and ms(prev["end"]) == ms(b["start"])):
            prev["end"] = b["end"]
            prev["repos"] = list(dict.fromkeys(prev.get("repos", []) + b.get("repos", [])))[:3]
            if b.get("ai_reason") and b["ai_reason"] != prev.get("ai_reason"):
                prev["ai_reason"] = f"{prev.get('ai_reason', '')} / {b['ai_reason']}".strip(" /")
        else:
            out.append(b)
    draft["blocks"] = out
    return draft


def ms(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


if __name__ == "__main__":
    monday = sys.argv[1]
    with open(f"data/drafts/{monday}.json") as f:
        draft = json.load(f)
    if "--dump" in sys.argv:
        print(json.dumps(build_request(draft)[1], indent=1, ensure_ascii=False, default=str))
        sys.exit()
    assignments, summary = assign(draft)
    print(summary, "\n")
    for b in sorted(draft["blocks"], key=lambda b: b["start"]):
        a = assignments.get(b["id"])
        if a:
            print(f"{b['start'][:16]}  {(a['task'] + (' (new)' if not a['task_id'] else ''))[:40]:40}  {a['reason']}")
