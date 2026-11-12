"""Week drafts: created from the suggestion pass, then changed by the UI and
the AI/tidy passes, and finally submitted.

Every read and write goes through here, so the invariants (no overlapping
entries, frozen blocks untouched) hold whatever the storage backend or the
caller.
"""

import copy
import threading
import uuid
from datetime import datetime, UTC

from . import storage
from .blocks import block_day, resolve_overlaps, seconds
from .passes import suggest

LOCK = threading.Lock()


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
                clickup_id=None, **({"llm": b["llm"]} if b.get("llm") else {})))
        meta.append(dict(date=d["date"], off=d.get("off"), flags=d["flags"],
                         activity=[[a.isoformat(), b.isoformat()]
                                   for a, b in d.get("activity", [])]))
    # `suggested` keeps the untouched suggestion so edits can be learned from
    return dict(monday=monday.isoformat(), blocks=blocks, days=meta,
                suggested=copy.deepcopy(blocks),
                created=datetime.now(UTC).isoformat())


def frozen(d, b):
    """Blocks nobody may change: submitted ones and those on locked days."""
    return bool(b.get("clickup_id")) or block_day(b) in set(d.get("locked_days", []))


def read(monday):
    """A stored draft, or None. A draft violating the invariants (written by
    an older version, or edited by hand) is repaired with the same overlap
    rule the passes use, flagged and stored again."""
    d = storage.load().read(monday)
    if d is None:
        return None
    try:
        check_invariants(d)
    except RuntimeError:
        locked = set(d.get("locked_days", []))
        blocks = [b for b in d["blocks"] if seconds(b["end"]) > seconds(b["start"])]
        d["blocks"] = []
        for day in d["days"]:
            flags = []
            d["blocks"] += resolve_overlaps(
                [b for b in blocks if block_day(b) == day["date"]], flags, locked)
            day["flags"] = [f"repaired: {f}" for f in flags] + day["flags"]
        save(monday, d)
    return d


def load(monday, regenerate=False):
    """The week's draft, created from the suggestion pass if there is none.
    `regenerate` rebuilds it, keeping only frozen blocks and locked days."""
    with LOCK:
        old = read(monday)
        if old is not None and not regenerate:
            return old
        d = new_draft(monday)
        if old is not None:
            locked = set(old.get("locked_days", []))
            keep = [b for b in old["blocks"] if frozen(old, b)]
            keep_days = {block_day(b) for b in keep} | locked
            d["blocks"] = resolve_overlaps(
                keep + [b for b in d["blocks"] if block_day(b) not in locked],
                locked=keep_days)
            d["days"] = [o if o["date"] in locked else n for o, n in zip(old["days"], d["days"])]
            d["locked_days"] = sorted(locked)
        save(monday, d)
        return d


def check_invariants(d):
    """The draft store refuses states that must never exist, whoever (UI, a
    pass, a bug) produced them."""
    spans = sorted((seconds(b["start"]), seconds(b["end"]),
                    b.get("task") or b.get("title") or b["id"]) for b in d["blocks"])
    for s, e, what in spans:
        if e <= s:
            raise RuntimeError(f"block '{what}' ends before it starts")
    for a, b in zip(spans, spans[1:]):
        if b[0] < a[1]:
            raise RuntimeError(f"refusing to save overlapping entries: '{a[2]}' and '{b[2]}'")


def save(monday, d):
    check_invariants(d)
    storage.load().write(monday, d)


def update_blocks(monday, blocks):
    with LOCK:
        d = read(monday)
        locked = set(d.get("locked_days", []))
        # frozen blocks stay as stored; incoming changes to them, and new or
        # moved blocks landing on a locked day, are ignored
        keep = [b for b in d["blocks"] if frozen(d, b)]
        keep_ids = {b["id"] for b in keep}
        d["blocks"] = keep + [b for b in blocks if b["id"] not in keep_ids
                              and block_day(b) not in locked]
        d["updated"] = datetime.now(UTC).isoformat()
        save(monday, d)
        return d


def set_lock(monday, day, lock):
    with LOCK:
        d = read(monday)
        days = set(d.get("locked_days", []))
        (days.add if lock else days.discard)(day)
        d["locked_days"] = sorted(days)
        save(monday, d)
        return d


def record_feedback(d):
    """Store what was suggested next to what was submitted, so recurring
    edits (trimmed days, renamed tasks, moved blocks) can become rules."""
    storage.load().write_feedback(d["monday"], dict(
        monday=d["monday"], submitted=d.get("submitted"),
        suggested=d.get("suggested"), suggested_ai=d.get("suggested_ai"),
        final=d["blocks"]))
