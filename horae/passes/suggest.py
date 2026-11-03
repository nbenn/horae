"""The deterministic suggestion pass: a week of time blocks from the raw
signals of all configured sources.

It decides when you worked, how long each day was and which project each
block belongs to: working time from evidence (gaps <= 30m), restricted to desk
sessions where a presence source covers the day; meetings from the calendar,
with actual times from call records, snapped to the half-hour grid and mapped
via past bookings of the same title. Picking tasks is heuristic (repo name vs.
recently used task names) and refined by the AI step.

CLI: python -m horae suggest MONDAY  (writes data/suggestions/<monday>.json)
"""


import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from .. import backends, sources
from ..blocks import (MAX_BLOCK, SLOT, TZ, hours, resolve_overlaps, round_slot, snap,
                      split_block, subtract)
from ..config import Projects, data_dir

BIN = timedelta(minutes=5)
FILL_GAP = timedelta(minutes=15)   # gaps up to this count as active
SPAN_GAP = timedelta(minutes=30)   # active bins closer than this form one span
DESK_GAP = timedelta(minutes=10)   # away periods up to this don't end a desk session
OOO_WORDS = ("vacation", "ooo", "out of office", "sick", "holiday", "off")


# --- history --------------------------------------------------------------

def meeting_history(cal, hist):
    """Most common booking (list, task) overlapping past occurrences of each
    calendar event title."""
    votes = defaultdict(Counter)
    for ev in cal:
        if ev["all_day"] or ev.get("my_status") == "declined":
            continue
        dur = ev["end"] - ev["start"]
        for h in hist:
            ov = min(ev["end"], h["end"]) - max(ev["start"], h["start"])
            if dur and ov >= dur / 2:
                votes[ev["summary"]][(h["list_id"], h["task_id"], h["task"])] += 1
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
    for (lst, tid, name), t in sorted(last.items(), key=lambda x: -x[1].timestamp()):
        out[lst].append((tid, name))
    return out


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
    """Per 5-minute bin of `day`: Counter of (project, repo) weights."""
    lo = datetime.combine(day, datetime.min.time(), TZ)
    bins = defaultdict(Counter)
    for e in events:
        if e["t"].date() == day:
            bins[int((e["t"] - lo) / BIN)][(e["project"], e["repo"])] += 1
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

    Within the span the watcher covered, a desk session counts as work if it has activity evidence (agent prompts,
    GitHub) within SPAN_GAP; all of it is then work, each bin attributed like
    the nearest evidence bin. Evidence outside desk sessions (agents running
    on their own) is dropped, sessions without evidence are flagged."""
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


def absorb_short(blocks, min_h=1.0):
    """Fold work blocks shorter than `min_h` into the nearest work block of the
    same project by extending it, keeping the day's total. Blocks that grow
    beyond MAX_BLOCK are split again."""
    def free(s, e, skip):
        return all(b is skip or b["end"] <= s or b["start"] >= e for b in blocks)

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
                        changed = True
                        break
                if changed:
                    break
                blocks.append(small)
            if changed:
                break
    out = []
    for b in sorted(blocks, key=lambda b: b["start"]):
        if b["kind"] == "work" and hours(b["end"] - b["start"]) > MAX_BLOCK:
            out += [dict(b, start=s, end=e) for s, e in split_block(b["start"], b["end"])]
        else:
            out.append(b)
    return out


def ooo_days(cal, notes, days):
    off = {}
    for ev in cal:
        if ev["all_day"] and any(w in ev["summary"].lower() for w in OOO_WORDS):
            d = ev["start"].date()
            while d < ev["end"].date():
                off[d] = ev["summary"]
                d += timedelta(days=1)
    for n in notes:
        if not n["time"] and any(w in n["text"].lower() for w in OOO_WORDS):
            d = n["start"]
            while d <= n["end"]:
                off[d] = n["text"]
                d += timedelta(days=1)
    return {d: off[d] for d in days if d in off}


def cancelled(ev, notes):
    for n in notes:
        if (n["start"] == ev["start"].date() and n["time"]
                and ev["start"].strftime("%H:%M") == n["time"].zfill(5)
                and "cancel" in n["text"].lower()):
            return True
    return ev.get("status") == "cancelled"


def apply_zoom(day, blocks, zoom, flags):
    """Zoom knows when calls actually happened. A call overlapping a calendar
    meeting by at least half of the shorter of the two replaces that
    meeting's times; a call without one becomes a meeting of its own, project
    left open. Times are snapped to the half-hour grid."""
    for z in zoom:
        if z["start"].date() != day:
            continue
        s, e = snap(z["start"], z["end"])
        best, best_ov = None, timedelta(0)
        for b in blocks:
            ov = min(b["end"], z["end"]) - max(b["start"], z["start"])
            if ov > best_ov:
                best, best_ov = b, ov
        shorter = min(z["end"] - z["start"], best["end"] - best["start"]) if best else None
        if best and best_ov >= shorter / 2:
            if (best["start"], best["end"]) != (s, e):
                flags.append(f"'{best['title']}' {best['start']:%H:%M}-{best['end']:%H:%M} "
                             f"took {s:%H:%M}-{e:%H:%M} according to Zoom")
            best.update(start=s, end=e, why=f"{best['why']}; actual times from Zoom")
        else:
            title = f"Zoom call ({z['participants']} participants)"
            blocks.append(dict(start=s, end=e, kind="meeting", title=title,
                               project=None, list_id=None, task_id=None, task=None,
                               why=f"Zoom call not in the calendar ({z['topic']})"))
            flags.append(f"Zoom call {s:%H:%M}-{e:%H:%M} isn't in the calendar")


def suggest_day(day, events, cal, notes, projects, mhist, tasks, off, zoom=(), desk=None):
    flags = []
    if day in off:
        return dict(date=day.isoformat(), off=off[day], blocks=[], flags=[])
    blocks = []
    # meetings
    meetings = []
    for ev in cal:
        if (ev["start"].date() != day or ev["all_day"] or not ev["busy"]
                or ev.get("my_status") == "declined"):
            continue
        if cancelled(ev, notes):
            flags.append(f"skipped cancelled meeting '{ev['summary']}'")
            continue
        s, e = ev["start"], ev["end"]
        meetings.append((s, e))
        b = dict(start=s, end=e, kind="meeting", title=ev["summary"])
        past = mhist.get(ev["summary"])
        pid = projects.calendar(ev["summary"])
        if past and (pid is None or projects.by_list(past[0][0]) == pid):
            (lst, tid, name), n = past
            b.update(project=projects.by_list(lst), list_id=lst, task_id=tid,
                     task=name, why=f"booked like this {n}x before")
        elif pid:
            lst = projects.list_id(pid)
            hint = projects.p[pid].get("task_hint")
            tid = next((t for t, n in tasks.get(lst, [])
                        if hint and n.strip().lower() == hint.lower()), None)
            b.update(project=pid, list_id=lst, task_id=tid, task=hint,
                     why="calendar title pattern")
        else:
            b.update(project=None, list_id=None, task_id=None, task=None,
                     why="unknown meeting")
        blocks.append(b)
    apply_zoom(day, blocks, zoom, flags)
    # all meetings on the half-hour grid (Zoom times already are)
    for b in blocks:
        b["start"], b["end"] = snap(b["start"], b["end"])
    blocks = resolve_overlaps(blocks, flags)
    meetings = [(b["start"], b["end"]) for b in blocks]
    # work
    evidence = activity_bins(events, day)
    bins = desk_bins(evidence, desk, flags)
    act = Counter()
    for c in bins.values():
        for (pid, _), w in c.items():
            act[pid] += w * hours(BIN)
    for s, e in spans(bins, SPAN_GAP):
        s, e = round_slot(s), round_slot(e)
        if e <= s:
            e = s + SLOT
        for a, b in subtract((s, e), sorted(meetings)):
            for x, y in split_block(round_slot(a), round_slot(b)):
                w = Counter()
                for t, c in bins.items():
                    if x <= t < y:
                        w.update(c)
                if not w:
                    continue
                proj = Counter()
                repo = Counter()
                for (pid, r), v in w.items():
                    proj[pid] += v
                    if r:
                        repo[r] += v
                pid = proj.most_common(1)[0][0]
                lst = projects.list_id(pid)
                top = [r for r, _ in repo.most_common(3)]
                tid, name, new = pick_task(lst, top[0] if top else None, tasks)
                blocks.append(dict(
                    start=x, end=y, kind="work", project=pid, list_id=lst,
                    task_id=tid, task=name, new_task=new, repos=top,
                    why="activity"))
    blocks = absorb_short(sorted(blocks, key=lambda b: b["start"]))
    blocks = resolve_overlaps(blocks, flags)
    total =sum(hours(b["end"] - b["start"]) for b in blocks)
    if total > 10:
        flags.append(f"long day ({total:.1f}h)")
    for b in blocks:
        if b["project"] is None:
            flags.append(f"no project for '{b.get('title') or b['repos']}'")
    for n in notes:
        if n["start"] <= day <= n["end"] and "cancel" not in n["text"].lower():
            flags.append(f"note: {n['text']}")
    return dict(date=day.isoformat(), blocks=blocks, flags=flags,
                activity_hours={str(k): round(v, 2) for k, v in act.items()},
                activity=spans(evidence, BIN),
                desk_hours=round(sum(hours(e - s) for s, e in desk["sessions"]), 2)
                if desk else None)


def desk_sessions(srcs, day):
    """Desk sessions of `day` from the first presence source with data: times
    the desktop was in use, joined across short breaks, and the span the
    source covered. None without data."""
    lo = datetime.combine(day, datetime.min.time(), TZ)
    for src in srcs:
        p = src.presence(lo, lo + timedelta(days=1), DESK_GAP)
        if p:
            loc = lambda iv: [(s.astimezone(TZ), e.astimezone(TZ)) for s, e in iv]
            return dict(sessions=loc(p["sessions"]), covered=loc([p["covered"]])[0])
    return None


def gather(srcs, projects):
    """All sources' signals: evidence, meetings, notes, calls."""
    return ([e for s in srcs for e in s.evidence(projects)],
            [m for s in srcs for m in s.meetings()],
            [n for s in srcs for n in s.notes()],
            [c for s in srcs for c in s.calls()])


def build(monday):
    """Suggested days for the week starting at `monday` (a date)."""
    days = [monday + timedelta(days=i) for i in range(7)]
    projects = Projects()
    srcs = sources.load()
    events, cal, notes, zoom = gather(srcs, projects)
    hist = backends.load().history()
    start = datetime.combine(monday, datetime.min.time(), TZ)
    mhist = meeting_history([c for c in cal if c["start"] < start],
                            [h for h in hist if h["start"] < start])
    tasks = recent_tasks(hist, start)
    off = ooo_days(cal, notes, days)
    return [suggest_day(d, events, cal, notes, projects, mhist, tasks, off, zoom,
                        desk_sessions(srcs, d))
            for d in days]


def to_json(x):
    return x.isoformat() if isinstance(x, (date, datetime)) else str(x)


def main(monday):
    monday = date.fromisoformat(monday)
    out = build(monday)
    path = data_dir("suggestions", f"{monday}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(out, f, indent=1, default=to_json)
    print_table(out, Projects())
    print(f"\nwritten to {path}")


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


if __name__ == "__main__":
    main(*sys.argv[1:])
