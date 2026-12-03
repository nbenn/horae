"""The deterministic suggestion pass: a week of time blocks from the timeline
(horae/timeline.py: all sources' records, harmonized).

It decides when you worked, how long each day was and which project each
block belongs to: working time from `work` records (gaps <= 30m), restricted
to desk sessions where a presence source covers the day; meetings (with
actual times from calls) snapped to the half-hour grid and mapped via past
bookings of the same title. Times you were away (sleep, sports: `absence`
intervals) are carved out like meetings, and evidence during them is dropped.
Tasks follow the booking conventions (horae/conventions.py: one task per
project, repo or issue, meeting rules); where those leave it open, picking is
heuristic (repo name vs. recently used task names) and refined by the AI step.

CLI: python -m horae suggest MONDAY  (stores it as suggestions/<monday>)
"""


import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from .. import backends, conventions, sources, storage, timeline
from ..blocks import (MAX_BLOCK, SLOT, TZ, hours, resolve_overlaps, round_slot, snap,
                      split_block, subtract)
from ..config import Projects

BIN = timedelta(minutes=5)
FILL_GAP = timedelta(minutes=15)   # gaps up to this count as active
SPAN_GAP = timedelta(minutes=30)   # active bins closer than this form one span
DESK_GAP = timedelta(minutes=10)   # away periods up to this don't end a desk session
HISTORY_DAYS = 365                 # past meetings considered for their bookings


# --- history --------------------------------------------------------------

def meeting_history(meetings, hist):
    """Most common booking (list, task) overlapping past occurrences of each
    meeting title."""
    votes = defaultdict(Counter)
    for m in meetings:
        dur = m["end"] - m["start"]
        for h in hist:
            ov = min(m["end"], h["end"]) - max(m["start"], h["start"])
            if dur and ov >= dur / 2:
                votes[m["title"]][(h["list_id"], h["task_id"], h["task"])] += 1
    return {k: v.most_common(1)[0] for k, v in votes.items()}


def recent_tasks(hist, before, days=120):
    """Tasks per list used in the `days` before `before`, most recent first."""
    lo = before - timedelta(days=days)
    last = {}
    for h in hist:
        if lo <= h["start"] < before and h["task_id"]:
            k = (h["list_id"], h["task_id"], h["task"])
            last[k] = max(last.get(k, h["start"]), h["start"])
    out = defaultdict(list)
    for (lst, tid, name), _ in sorted(last.items(), key=lambda x: -x[1].timestamp()):
        out[lst].append((tid, name))
    return out


def find_task(list_id, name, tasks):
    """Id of the recently used task of `list_id` named `name` (any case)."""
    n = (name or "").strip().lower()
    return next((t for t, x in tasks.get(list_id, []) if x.strip().lower() == n), None) \
        if n else None


def pick_task(list_id, repo, tasks):
    if not repo:
        return None, None, False
    cands = tasks.get(list_id, [])
    r = repo.lower()
    for tid, name in cands:
        if name.strip().lower() == r:
            return tid, name, False
    for tid, name in cands:
        if r in name.lower():
            return tid, name, False
    return None, repo, True


# --- core -----------------------------------------------------------------

def activity_bins(events, day):
    """Per 5-minute bin of `day`: Counter of (project, repo, topic) weights."""
    lo = datetime.combine(day, datetime.min.time(), TZ)
    bins = defaultdict(Counter)
    for e in events:
        if e.start.date() == day:
            bins[int((e.start - lo) / BIN)][(e.project, e.repo, e.subject.topic)] += 1
    if not bins:
        return {}
    # normalise each bin to weight 1, then fill short gaps
    keys = sorted(bins)
    filled = {}
    for a, b in zip(keys, keys[1:] + [None]):
        tot = sum(bins[a].values())
        filled[a] = Counter({k: v / tot for k, v in bins[a].items()})
        if b is not None and (b - a) * BIN <= FILL_GAP:
            for i in range(a + 1, b):
                filled[i] = filled[a]
    return {lo + i * BIN: c for i, c in filled.items()}


def spans(times, gap):
    out = []
    for t in sorted(times):
        if out and t - out[-1][1] <= gap:
            out[-1][1] = t + BIN
        else:
            out.append([t, t + BIN])
    return out


def desk_bins(bins, desk, flags):
    """Restrict work time to desk sessions where there is desktop data.

    Within the span the watcher covered, a desk session counts as work if it
    has activity evidence (agent prompts, GitHub) within SPAN_GAP; all of it
    is then work, each bin attributed like the nearest evidence bin. Evidence
    outside desk sessions (agents running on their own) is dropped, sessions
    without evidence are flagged."""
    if not desk:
        return bins
    ev = sorted(bins)
    c0, c1 = desk["covered"]
    lo = datetime.combine(c0.date(), datetime.min.time(), TZ)
    out = {t: c for t, c in bins.items() if t + BIN <= c0 or t >= c1}
    for s, e in desk["sessions"]:
        near = [t for t in ev if s - SPAN_GAP <= t < e + SPAN_GAP]
        if not near:
            if e - s >= SLOT:
                flags.append(f"desk time without work signals "
                             f"{s:%H:%M}–{e:%H:%M} ({hours(e - s):.1f}h)")
            continue
        t = lo + BIN * ((s - lo) // BIN)
        while t < e:
            out[t] = bins.get(t) or bins[min(near, key=lambda x: abs(x - t))]
            t += BIN
    return out


def away_slots(away):
    """Away windows on the grid: each end to the nearest half hour, so a short
    walk may disappear while a long run takes its slots."""
    out = []
    for a in away:
        s, e = round_slot(a["start"]), round_slot(a["end"])
        if e > s:
            out.append((s, e))
    return out


def without_away(bins, desk, away):
    """Evidence bins and desk sessions outside the away windows: an agent
    working on its own or a screen left on during a run is no work."""
    inside = lambda t: any(a["start"] <= t < a["end"] for a in away)
    bins = {t: c for t, c in bins.items() if not inside(t + BIN / 2)}
    if desk and away:
        cuts = sorted((a["start"], a["end"]) for a in away)
        desk = dict(desk, sessions=[x for s in desk["sessions"] for x in subtract(s, cuts)])
    return bins, desk


def absorb_short(blocks, min_h=1.0, max_h=MAX_BLOCK, taken=()):
    """Fold work blocks shorter than `min_h` into the nearest work block of the
    same project by extending it, keeping the day's total, never into `taken`
    time (booked elsewhere, away). Blocks that grow beyond `max_h` are split
    again."""
    def free(s, e, skip):
        return all(b is skip or b["end"] <= s or b["start"] >= e for b in blocks) and \
            all(y <= s or x >= e for x, y in taken)

    changed = True
    while changed:
        changed = False
        for small in blocks:
            dur = small["end"] - small["start"]
            if small["kind"] != "work" or hours(dur) >= min_h:
                continue
            others = [b for b in blocks if b is not small and b["kind"] == "work"
                      and b["project"] == small["project"]]
            others.sort(key=lambda b: min(abs(b["start"] - small["end"]),
                                          abs(small["start"] - b["end"])))
            for b in others:
                blocks.remove(small)
                before = small["start"] < b["start"]
                # extend towards the small block, else away from it
                for s, e in ([(b["start"] - dur, b["end"]), (b["start"], b["end"] + dur)]
                             if before else
                             [(b["start"], b["end"] + dur), (b["start"] - dur, b["end"])]):
                    if free(s, e, b):
                        b["start"], b["end"] = s, e
                        b["repos"] = list(dict.fromkeys(b["repos"] + small["repos"]))[:3]
                        if small.get("topics"):
                            b["topics"] = list(dict.fromkeys(
                                b.get("topics", []) + small["topics"]))[:3]
                        changed = True
                        break
                if changed:
                    break
                blocks.append(small)
            if changed:
                break
    out = []
    for b in sorted(blocks, key=lambda b: b["start"]):
        if b["kind"] == "work" and hours(b["end"] - b["start"]) > max_h:
            out += [dict(b, start=s, end=e) for s, e in split_block(b["start"], b["end"], max_h)]
        else:
            out.append(b)
    return out


def suggest_day(day, tl, projects, mhist, tasks, off, desk=None, conv=None, away=()):
    conv = conv or conventions.Conventions()
    flags = []
    if day in off:
        return dict(date=day.isoformat(), off=off[day], blocks=[], flags=[])
    blocks = []
    # meetings, already reconciled with calls, cancellations and declines
    for m in tl.meetings():
        if m["start"].date() != day:
            continue
        b = dict(start=m["start"], end=m["end"], kind="meeting", title=m["title"])
        if m["llm"] == "none":
            b["llm"] = "none"
        past = mhist.get(m["title"])
        pid = m["project"]
        rule = conv.meeting(m["title"], pid)
        if rule:
            pid = rule.project or pid or (projects.by_list(past[0][0]) if past else None)
            lst = projects.list_id(pid)
            b.update(project=pid, list_id=lst, task_id=find_task(lst, rule.task, tasks),
                     task=rule.task, why="booking convention")
        elif past and (pid is None or projects.by_list(past[0][0]) == pid):
            (lst, tid, name), n = past
            b.update(project=projects.by_list(lst), list_id=lst, task_id=tid,
                     task=name, why=f"booked like this {n}x before")
        elif pid:
            lst = projects.list_id(pid)
            hint = projects.p.get(pid, {}).get("task_hint")
            tid = next((t for t, n in tasks.get(lst, [])
                        if hint and n.strip().lower() == hint.lower()), None)
            b.update(project=pid, list_id=lst, task_id=tid, task=hint,
                     why="title pattern")
        else:
            b.update(project=None, list_id=None, task_id=None, task=None,
                     why="unknown meeting")
        if not m["scheduled"]:
            b["why"] += f"; {m['source']} {m['type']} not in the calendar"
        elif m["corrected_by"]:
            b["why"] += f"; actual times from {m['corrected_by']}"
        blocks.append(b)
    flags += tl.flags(day)
    # all meetings on the half-hour grid
    for b in blocks:
        b["start"], b["end"] = snap(b["start"], b["end"])
    blocks = resolve_overlaps(blocks, flags)
    # meetings win over times away, but say so
    for b in blocks:
        for a in away:
            if a["start"] < b["end"] and b["start"] < a["end"]:
                flags.append(f"'{b['title']}' {b['start']:%H:%M}-{b['end']:%H:%M} overlaps "
                             f"{a['type']} {a['start']:%H:%M}–{a['end']:%H:%M} ({a['source']})")
    # time booked elsewhere and times away are carved out like meetings,
    # without a block
    taken = [(b["start"], b["end"]) for b in blocks] + \
        [snap(e.start, e.end) for e in tl.booked() if e.start.date() == day] + away_slots(away)
    # work
    evidence = activity_bins(tl.work(), day)
    bins = desk_bins(*without_away(evidence, desk, away), flags)
    act = Counter()
    for c in bins.values():
        for (pid, *_), w in c.items():
            act[pid] += w * hours(BIN)
    for s, e in spans(bins, SPAN_GAP):
        s, e = round_slot(s), round_slot(e)
        if e <= s:
            e = s + SLOT
        for a, b in subtract((s, e), sorted(taken)):
            for x, y in split_block(round_slot(a), round_slot(b), conv.blocks.max_hours):
                w = Counter()
                for t, c in bins.items():
                    if x <= t < y:
                        w.update(c)
                if not w:
                    continue
                proj = Counter()
                for (p, _, _), v in w.items():
                    proj[p] += v
                pid = proj.most_common(1)[0][0]
                # repos and topics of the dominant project only
                repo, topic = Counter(), Counter()
                for (p, r, t), v in w.items():
                    if p == pid and r:
                        repo[r] += v
                    if p == pid and t:
                        topic[t] += v
                lst = projects.list_id(pid)
                top = [r for r, _ in repo.most_common(3)]
                tops = [t for t, _ in topic.most_common(3)]
                blocks.append(dict(
                    start=x, end=y, kind="work", project=pid, list_id=lst,
                    repos=top, topics=tops, why="activity"))
    blocks = absorb_short(sorted(blocks, key=lambda b: b["start"]),
                          conv.blocks.min_hours, conv.blocks.max_hours, taken)
    # tasks once blocks are final, so merged blocks are named by what they hold
    for b in blocks:
        if b["kind"] == "work":
            name_task(b, projects, tasks, conv)
    blocks = resolve_overlaps(blocks, flags)
    total = sum(hours(b["end"] - b["start"]) for b in blocks)
    if total > 10:
        flags.append(f"long day ({total:.1f}h)")
    for b in blocks:
        if b["project"] is None:
            flags.append(f"no project for '{b.get('title') or b['repos']}'")
    return dict(date=day.isoformat(), blocks=blocks, flags=flags,
                activity_hours={str(k): round(v, 2) for k, v in act.items()},
                activity=spans(evidence, BIN),
                desk_hours=round(sum(hours(e - s) for s, e in desk["sessions"]), 2)
                if desk else None)


def name_task(b, projects, tasks, conv):
    """Task of a work block: fixed by the booking conventions where they say
    (granularity "project", "repo", "issue"), else the heuristic."""
    pid, lst, repos = b["project"], b["list_id"], b["repos"]
    pname = projects.p.get(pid, {}).get("name")
    name = conv.task_for(pid, repos, b["topics"], pname)
    if name:
        tid = find_task(lst, name, tasks)
        b.update(task_id=tid, task=name, new_task=tid is None,
                 why=b["why"] + "; booking convention")
        return
    tid, name, new = pick_task(lst, repos[0] if repos else None, tasks)
    if new:
        name = conv.new_name(pid, repos[0] if repos else None,
                             b["topics"][0] if b["topics"] else None, pname)
        tid = find_task(lst, name, tasks)
        new = tid is None
    b.update(task_id=tid, task=name, new_task=new)


def desk_sessions(tl, day):
    """Desk sessions of `day` (times the desktop was in use, joined across
    short breaks) and the span the presence source covered; None without
    data."""
    lo = datetime.combine(day, datetime.min.time(), TZ)
    return tl.presence(lo, lo + timedelta(days=1), DESK_GAP)


def day_away(tl, day):
    """Times away (sleep, sports) within `day`."""
    lo = datetime.combine(day, datetime.min.time(), TZ)
    return tl.away(lo, lo + timedelta(days=1))


def build(monday):
    """Suggested days for the week starting at `monday` (a date)."""
    days = [monday + timedelta(days=i) for i in range(7)]
    projects = Projects()
    srcs = sources.load()
    start = datetime.combine(monday, datetime.min.time(), TZ)
    end = start + timedelta(days=7)
    tl = timeline.build(start, end, srcs=srcs, projects=projects)
    # past meetings, to map them like they were booked before
    past = timeline.build(start - timedelta(days=HISTORY_DAYS), start, srcs=srcs, projects=projects,
                          roles={"scheduled", "attended", "annotation"})
    hist = backends.load().history()
    mhist = meeting_history(past.meetings(), [h for h in hist if h["start"] < start])
    tasks = recent_tasks(hist, start)
    off = {d: r for d, r in tl.absent().items() if d in days}
    conv = conventions.load(projects=projects)
    return [suggest_day(d, tl, projects, mhist, tasks, off, desk_sessions(tl, d), conv, day_away(tl, d))
            for d in days]


def to_json(x):
    return x.isoformat() if isinstance(x, (date, datetime)) else str(x)


def main(monday):
    monday = date.fromisoformat(monday)
    out = build(monday)
    storage.load().put_doc("suggestions", monday.isoformat(),
                           json.loads(json.dumps(out, default=to_json)))
    print_table(out, Projects())
    print(f"\nstored as suggestions/{monday}")


def print_table(out, projects):
    week = Counter()
    for d in out:
        day = date.fromisoformat(d["date"])
        if d.get("off"):
            print(f"\n## {day:%a %d.%m.} — off ({d['off']})")
            continue
        tot = sum(hours(b["end"] - b["start"]) for b in d["blocks"])
        print(f"\n## {day:%a %d.%m.} — {tot:.1f}h")
        for b in d["blocks"]:
            h = hours(b["end"] - b["start"])
            week[b["project"]] += h
            name = projects.p.get(b["project"], {}).get("name", "?")
            task = (b["task"] or "?") + (" (new)" if b.get("new_task") else "")
            extra = b.get("title") or ", ".join(b.get("repos", []))
            print(f"  {b['start']:%H:%M}-{b['end']:%H:%M} {h:4.1f}h  "
                  f"{name[:22]:22} {task[:32]:32} [{extra[:45]}]")
        for fl in d["flags"]:
            print(f"  ! {fl}")
    print("\n## week by project")
    for pid, h in week.most_common():
        print(f"  {projects.p.get(pid, {}).get('name', '?'):24} {h:5.1f}h")

