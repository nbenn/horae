"""Time blocks on the half-hour grid and the rules every pass shares, above
all that blocks never overlap."""

import math
import os
from datetime import datetime, timedelta

from .config import tz

TZ = tz()
SLOT = timedelta(minutes=30)
MAX_BLOCK = 2.5                    # hours; suggested work blocks are split above this
                                   # (default; conventions.toml [blocks] max_hours)


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(TZ)


def dt(x):
    """A block time (datetime or ISO string) as a datetime."""
    return x if isinstance(x, datetime) else datetime.fromisoformat(x.replace("Z", "+00:00"))


def seconds(iso):
    return dt(iso).timestamp()


def hours(td):
    return td.total_seconds() / 3600


def round_slot(t):
    base = t.replace(minute=0, second=0, microsecond=0)
    return base + SLOT * round((t - base) / SLOT)


def snap(s, e):
    """Meeting times to the nearest half hour, keeping at least one slot.
    Exactly in between (:15, :45), the start moves earlier and the end later,
    so a meeting is never cut short by rounding."""
    def to_grid(t, up_on_tie):
        base = t.replace(minute=0, second=0, microsecond=0)
        mins = (t - base) / timedelta(minutes=1)
        k, r = divmod(mins, 30)
        up = r > 15 or (r == 15 and up_on_tie)
        return base + SLOT * (k + up)

    s, e = to_grid(s, False), to_grid(e, True)
    return s, max(e, s + SLOT)


def split_block(s, e, max_h=MAX_BLOCK):
    """[s, e) in equal parts on the grid of at most `max_h` hours each."""
    n_slots = round((e - s) / SLOT)
    if n_slots <= 0:
        return []
    n = math.ceil(n_slots * 0.5 / max_h)
    sizes = [n_slots // n + (i < n_slots % n) for i in range(n)]
    out, t = [], s
    for k in sizes:
        out.append((t, t + k * SLOT))
        t += k * SLOT
    return out


def subtract(span, cuts):
    segs = [span]
    for a, b in cuts:
        nxt = []
        for s, e in segs:
            if b <= s or a >= e:
                nxt.append((s, e))
                continue
            if s < a:
                nxt.append((s, a))
            if b < e:
                nxt.append((b, e))
        segs = nxt
    return segs


def block_day(b):
    """Local date a block belongs to (by its start)."""
    return dt(b["start"]).astimezone(TZ).date().isoformat()


def resolve_overlaps(blocks, flags=None, locked=()):
    """Enforce that no two blocks overlap. Higher priority blocks keep their
    time: submitted entries and blocks on `locked` days (ISO dates), then
    meetings, then work; among equals the
    earlier, then the longer one wins. Lower priority blocks are trimmed
    around them (or split, if one sits in the middle); pieces shorter than 30
    minutes are dropped, except for meetings. Works on datetimes or ISO
    strings and keeps whichever it was given."""
    def back(x, like):
        return x if isinstance(like, datetime) else x.isoformat()

    def prio(b):
        s, e = dt(b["start"]), dt(b["end"])
        fixed = b.get("entry_id") or block_day(b) in locked
        return (-(2 if fixed else 1 if b.get("kind") == "meeting" else 0), s, -(e - s))

    placed, out = [], []
    for b in sorted(blocks, key=prio):
        s, e = dt(b["start"]), dt(b["end"])
        segs = subtract((s, e), sorted(placed))
        min_len = timedelta(0) if b.get("kind") == "meeting" else SLOT
        segs = [(a, z) for a, z in segs if z - a >= max(min_len, timedelta(minutes=1))]
        if flags is not None and segs != [(s, e)]:
            what = b.get("title") or b.get("task") or "block"
            flags.append(f"{'dropped' if not segs else 'trimmed'} '{what}' at "
                         f"{s.astimezone(TZ):%a %H:%M} to avoid an overlap")
        if segs == [(s, e)]:  # untouched: keep the block exactly as it was
            out.append(b)
            placed.append((s, e))
            continue
        for i, (a, z) in enumerate(segs):
            part = dict(b, start=back(a, b["start"]), end=back(z, b["end"]))
            if i and "id" in b:
                part["id"] = os.urandom(6).hex()
            out.append(part)
            placed.append((a, z))
    return sorted(out, key=lambda b: dt(b["start"]))
