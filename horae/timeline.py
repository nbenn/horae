"""Harmonize: all sources' records for a time range become the timeline
(docs/ingest.md). This is the one place where records are deduplicated
across sources, mapped to projects and reconciled; the suggestion pass, the
AI step and the web app only read the timeline.

Rules:
  1. records with the same id from different sources are one (the first
     configured source wins; within a source the last read wins)
  2. project: subject.project, else the first of repo, workspace, title,
     domains that matches a projects.toml pattern
  3. an `attended` record overlapping a `scheduled` one by at least half of
     the shorter of the two replaces its times; one without becomes a meeting
     of its own
  4. a `scheduled` record is cancelled by status = cancelled, or by an
     `annotation` at its start time whose text says "cancel..."
  5. absent days: `absence` records for whole days, plus all-day
     `scheduled` records and whole-day `annotation`s whose text reads as a
     day off; `absence` intervals (sleep, sports) are times away (`away()`)
  6. `scheduled` records you declined or that leave you free are no meetings
  7. privacy: a record's effective llm level is the lower of the source's and
     its own; `context`, `presence` and `data` never reach the AI step
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from . import ingest, sources
from .blocks import TZ, snap
from .config import Projects

# whole words only: "day off" is a day off, "worked offline" is not
OFF = re.compile(r"\b(vacation|ooo|out of office|sick|holidays?|off)\b", re.I)
CANCEL = re.compile(r"\bcancel", re.I)
MAX_ITEMS = 25


@dataclass
class Entry:
    """A record on the timeline: times in local time, the source's name, the
    resolved project and the effective privacy level."""
    source: str
    rec: ingest.Record
    project: str | None
    llm: str
    start: datetime | None = None
    end: datetime | None = None
    extra: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.rec.start is not None:
            self.start = self.rec.start.astimezone(TZ)
            self.end = self.rec.end.astimezone(TZ) if self.rec.end is not None else None
        else:
            self.start = datetime.combine(self.rec.day, time(), TZ)
            self.end = datetime.combine(self.rec.until + timedelta(days=1), time(), TZ)

    def __getattr__(self, k):
        if k == "rec":
            raise AttributeError(k)
        return getattr(self.rec, k)

    @property
    def repo(self):
        """Bare repo name ("parser" for "acme/parser")."""
        r = self.rec.subject.repo
        return r.split("/")[-1] if r else None

    @property
    def stop(self):
        return self.end or self.start


def project_of(subject, projects):
    if subject.project:
        return subject.project
    return (projects.repo(subject.repo) or projects.workspace(subject.workspace)
            or projects.title(subject.title) or projects.domains(subject.domains))


def build(lo=None, hi=None, roles=None, srcs=None, projects=None):
    """The timeline of records overlapping [lo, hi) (aware datetimes; None
    for no bound), restricted to `roles` (a set) if given."""
    srcs = sources.load() if srcs is None else srcs
    projects = projects or Projects()
    taken, entries = set(), []
    for src in srcs:
        if roles and src.roles is not None and not (roles & src.roles):
            continue
        mine = {}
        for r in src.records(lo, hi, roles):
            r = ingest.parse(r)
            if roles and r.role not in roles:
                continue
            k = r.key()
            mine.pop(k, None)   # the last read wins and keeps its place
            mine[k] = r
        ids = set()
        for r in mine.values():
            if r.id is not None:
                if r.id in taken:
                    continue
                ids.add(r.id)
            e = Entry(src.name, r, project_of(r.subject, projects), ingest.lower(src.llm, r.llm))
            if (hi is None or e.start < hi) and (lo is None or e.stop > lo or e.start >= lo):
                entries.append(e)
        taken |= ids
    return Timeline(sorted(entries, key=lambda e: e.start), lo, hi, order=[s.name for s in srcs])


def merge(intervals, gap=timedelta(0)):
    out = []
    for s, e in sorted(intervals):
        if out and s - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


class Timeline:
    def __init__(self, entries, lo=None, hi=None, order=()):
        self.entries = entries
        self.order = list(order)   # source names in configuration order
        self.lo, self.hi = lo, hi
        self._meetings = None
        self._flags = defaultdict(list)

    def of(self, *roles):
        return [e for e in self.entries if e.role in roles]

    def work(self):
        return self.of("work")

    def booked(self):
        return self.of("booked")

    # --- annotations and absence --------------------------------------------------

    def notes(self):
        """Annotations as dicts: start, end (dates), time ("HH:MM" or None),
        text, llm."""
        return [dict(start=e.start.date(), end=e.rec.until if e.shape == "days" else e.start.date(),
                     time=None if e.shape == "days" else f"{e.start:%H:%M}",
                     text=e.text or e.type, llm=e.llm, source=e.source)
                for e in self.of("annotation")]

    def absent(self):
        """{date: reason} of days off (rule 5)."""
        off = {}
        for e in self.of("scheduled", "annotation", "absence"):
            if e.role == "absence":
                why = (e.text or e.type) if e.shape == "days" else None
            elif e.role == "scheduled" and (e.shape == "days" or e.attrs["all_day"]):
                why = e.subject.title if e.subject.title and OFF.search(e.subject.title) else None
            elif e.role == "annotation" and e.shape == "days":
                why = e.text if e.text and OFF.search(e.text) else None
            else:
                why = None
            if why:
                d = e.start.date()
                while d < e.end.date():
                    off[d] = why
                    d += timedelta(days=1)
        return off

    def away(self, lo=None, hi=None):
        """Times you were definitely not working (`absence` intervals: sleep,
        sports) overlapping [lo, hi), clipped to it, as dicts: start, end,
        type, text, source."""
        out = []
        for e in self.of("absence"):
            if e.shape != "interval":
                continue
            s, t = max(e.start, lo) if lo else e.start, min(e.end, hi) if hi else e.end
            if t > s:
                out.append(dict(start=s, end=t, type=e.type, text=e.text, source=e.source))
        return out

    # --- meetings (rules 3, 4, 6) --------------------------------------------------

    def _cancelled(self, e):
        if e.attrs.get("status") == "cancelled":
            return True
        return any(n.shape != "days" and n.start == e.start and n.text and CANCEL.search(n.text)
                   for n in self.of("annotation"))

    def meetings(self):
        """Meetings as dicts: start, end, title, project, source, type,
        scheduled (from a calendar), corrected_by (source of the actual
        times), llm. Per-day remarks go to flags()."""
        if self._meetings is not None:
            return self._meetings
        out = []
        for e in self.of("scheduled"):
            a = e.attrs
            if e.shape == "days" or a["all_day"] or not a["busy"] or a["response"] == "declined":
                continue
            title = e.subject.title or e.type
            if self._cancelled(e):
                self._flags[e.start.date()].append(f"skipped cancelled meeting '{title}'")
                continue
            out.append(dict(start=e.start, end=e.end, title=title, project=e.project, source=e.source,
                            type=e.type, scheduled=True, corrected_by=None, llm=e.llm))
        for c in self.of("attended"):
            day = c.start.date()
            best, best_ov = None, timedelta(0)
            for m in out:
                ov = min(m["end"], c.end) - max(m["start"], c.start)
                if m["scheduled"] and m["start"].date() == day and ov > best_ov:
                    best, best_ov = m, ov
            s, e = snap(c.start, c.end)
            if best and best_ov >= min(c.end - c.start, best["end"] - best["start"]) / 2:
                if snap(best["start"], best["end"]) != (s, e):
                    self._flags[day].append(
                        f"'{best['title']}' {best['start']:%H:%M}-{best['end']:%H:%M} took "
                        f"{s:%H:%M}-{e:%H:%M} according to {c.source}")
                best.update(start=c.start, end=c.end, corrected_by=c.source)
            else:
                n = c.attrs.get("participants")
                title = " ".join(x for x in (c.subject.title or c.type,
                                             f"({n} participants)" if n else None) if x)
                out.append(dict(start=c.start, end=c.end, title=title, project=c.project,
                                source=c.source, type=c.type, scheduled=False,
                                corrected_by=c.source, llm=c.llm))
                self._flags[day].append(f"{c.source} {c.type} '{title}' {s:%H:%M}-{e:%H:%M} "
                                        f"isn't in the calendar")
        self._meetings = sorted(out, key=lambda m: m["start"])
        return self._meetings

    def flags(self, day):
        """Remarks for `day`: cancelled meetings, corrected times, calls not in
        the calendar, notes (except cancellations)."""
        self.meetings()
        out = list(self._flags[day])
        for n in self.notes():
            if n["start"] <= day <= n["end"] and not CANCEL.search(n["text"]):
                out.append(f"note: {n['text']}")
        for b in self.booked():
            if b.start.date() == day:
                out.append(f"booked elsewhere ({b.source}) {b.start:%H:%M}-{b.end:%H:%M}: "
                           f"{b.text or b.subject.title or b.type}")
        return out

    # --- presence -------------------------------------------------------------------

    def presence(self, lo, hi, gap=timedelta(0)):
        """Desk use in [lo, hi) from the first source with presence records
        there: dict(covered=(first, last), sessions=[(s, e)]) with sessions
        joined across breaks up to `gap`, or None without data. Within
        `covered`, the absence of activity means you were away."""
        by_src = defaultdict(list)
        for e in self.of("presence"):
            if e.end > lo and e.start < hi:
                by_src[e.source].append(e)
        if not by_src:
            return None
        ps = by_src[min(by_src, key=lambda n: self.order.index(n) if n in self.order else len(self.order))]
        covered = (max(min(e.start for e in ps), lo), min(max(e.end for e in ps), hi))
        active = [(max(e.start, lo), min(e.end, hi)) for e in ps if e.attrs["state"] == "active"]
        return dict(covered=covered, sessions=merge([x for x in active if x[1] > x[0]], gap))

    def detail(self, start, end):
        """Time per app and title of `context` records in [start, end), plus
        active seconds. For the local UI only."""
        apps = {}
        for e in self.of("context"):
            sec = (min(e.end, end) - max(e.start, start)).total_seconds()
            if sec <= 0:
                continue
            a = apps.setdefault(e.attrs.get("app") or e.type, dict(seconds=0, titles={}))
            a["seconds"] += sec
            t = e.text or ""
            a["titles"][t] = a["titles"].get(t, 0) + sec
        p = self.presence(start, end)
        act = sum((e - s).total_seconds() for s, e in p["sessions"]) if p else 0
        return dict(
            active_seconds=round(act),
            apps=[dict(app=k, seconds=round(v["seconds"]),
                       titles=[dict(title=t, seconds=round(s)) for t, s in
                               sorted(v["titles"].items(), key=lambda x: -x[1])[:15]])
                  for k, v in sorted(apps.items(), key=lambda x: -x[1]["seconds"])])


# --- privacy (rule 7) ------------------------------------------------------------------

def describe(entries):
    """What the AI step may see of `work` entries (e.g. those within one
    block), per source: at level "summary" counts per type and the subject
    keys, at "full" also each record's text with its time."""
    by_src = defaultdict(list)
    for e in entries:
        if e.role == "work" and e.llm != "none":
            by_src[e.source].append(e)
    out = {}
    for src, evs in by_src.items():
        top = lambda xs: [x for x, _ in Counter(x for x in xs if x).most_common(6)]
        d = dict(n=dict(Counter(e.type for e in evs)), repos=top(e.repo for e in evs),
                 workspaces=top(e.subject.workspace for e in evs),
                 topics=top(e.subject.topic for e in evs))
        items, seen = [], set()
        for e in evs:
            if e.llm != "full" or not e.text:
                continue
            where = " ".join(x for x in (e.repo, e.subject.topic) if x)
            text = " ".join(e.text.split())[:240]
            if (e.type, where, text) in seen:
                continue
            seen.add((e.type, where, text))
            items.append(f"{e.start:%H:%M} {e.type}" + (f" [{where}]" if where else "") + f": {text}")
        if items:
            d["items"], d["n_items"] = items[:MAX_ITEMS], len(items)
        out[src] = {k: v for k, v in d.items() if v}
    return out
