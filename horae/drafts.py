"""Week drafts: created from the suggestion pass, then changed by the UI and
the AI/tidy passes, and finally submitted.

Every read and write goes through here, so the invariants (no overlapping
entries, frozen blocks untouched) hold whatever the storage backend or the
caller. Drafts carry a schema version; older ones are migrated when read.
Each stored draft has a revision ("rev"): a write based on an outdated one
fails with storage.Conflict, so two processes or devices can't silently
overwrite each other's changes. `LOCK` only serializes this process.
"""

import copy
import threading
import uuid
from datetime import datetime, UTC

from . import storage
from .blocks import block_day, resolve_overlaps, seconds
from .passes import suggest

LOCK = threading.Lock()

SCHEMA = 2


def _entry_id(d):
    """1 -> 2: the backend's entry id of a submitted block is `entry_id`
    (was `clickup_id`)."""
    for key in ("blocks", "suggested", "suggested_ai"):
        for b in d.get(key) or []:
            if "clickup_id" in b:
                b["entry_id"] = b.pop("clickup_id")


MIGRATIONS = {1: _entry_id}  # from version: function changing the draft in place


def migrate(d):
    """Bring a draft to SCHEMA; True if it changed."""
    v = d.get("schema", 1)
    if v > SCHEMA:
        raise RuntimeError(f"draft {d.get('monday')} has schema {v}; this horae knows "
                           f"up to {SCHEMA}: update it")
    for n in range(v, SCHEMA):
        MIGRATIONS[n](d)
    d["schema"] = SCHEMA
    return v != SCHEMA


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
                entry_id=None, **({"llm": b["llm"]} if b.get("llm") else {}),
                **({"topics": b["topics"]} if b.get("topics") else {})))
        meta.append(dict(date=d["date"], off=d.get("off"), flags=d["flags"],
                         activity=[[a.isoformat(), b.isoformat()]
                                   for a, b in d.get("activity", [])]))
    # `suggested` keeps the untouched suggestion so edits can be learned from
    return dict(monday=monday.isoformat(), schema=SCHEMA, blocks=blocks, days=meta,
                suggested=copy.deepcopy(blocks),
                created=datetime.now(UTC).isoformat())


def frozen(d, b):
    """Blocks nobody may change: submitted ones and those on locked days."""
    return bool(b.get("entry_id")) or block_day(b) in set(d.get("locked_days", []))


def read(monday):
    """A stored draft (with its "rev"), or None. An older draft is migrated;
    one violating the invariants (written by an older version, or edited by
    hand) is repaired with the same overlap rule the passes use, flagged.
    Either is stored again."""
    d = storage.load().read(monday)
    if d is None:
        return None
    changed = migrate(d)
    try:
        check_invariants(d)
    except RuntimeError:
        changed = True
        locked = set(d.get("locked_days", []))
        blocks = [b for b in d["blocks"] if seconds(b["end"]) > seconds(b["start"])]
        d["blocks"] = []
        for day in d["days"]:
            flags = []
            d["blocks"] += resolve_overlaps(
                [b for b in blocks if block_day(b) == day["date"]], flags, locked)
            day["flags"] = [f"repaired: {f}" for f in flags] + day["flags"]
    if changed:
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
            d["rev"] = old["rev"]
            locked = set(old.get("locked_days", []))
            keep = [b for b in old["blocks"] if frozen(old, b)]
            keep_days = {block_day(b) for b in keep} | locked
            d["blocks"] = resolve_overlaps(
                keep + [b for b in d["blocks"] if block_day(b) not in locked],
                locked=keep_days)
            d["days"] = [o if o["date"] in locked else n for o, n in zip(old["days"], d["days"])]
            d["locked_days"] = sorted(locked)
        try:
            save(monday, d)
        except storage.Conflict:
            if old is not None:
                raise
            return read(monday)  # another process created it first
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
    """Store `d` if it is valid and based on the stored revision; sets its
    new "rev"."""
    check_invariants(d)
    d["rev"] = storage.load().write(monday, d)


def update_blocks(monday, blocks, rev=None):
    """The UI's edit of the blocks. With `rev` (the revision the UI
    started from), refused if the draft was changed elsewhere since."""
    with LOCK:
        d = read(monday)
        if rev is not None and rev != d["rev"]:
            raise storage.Conflict("this week was changed elsewhere (another window "
                                   "or device) in the meantime")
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


def versions(monday):
    """Stored versions of a week's draft, newest (current) first: rev, saved."""
    return storage.load().versions(monday)


def restore(monday, rev):
    """Make an earlier version the current one (a new revision; frozen blocks
    of the current version are kept as they are)."""
    with LOCK:
        cur = read(monday)
        old = storage.load().read(monday, rev)
        if cur is None or old is None:
            raise KeyError(f"no version {rev} of {monday}")
        migrate(old)
        keep = [b for b in cur["blocks"] if frozen(cur, b)]
        locked = set(cur.get("locked_days", []))
        keep_ids = {b["id"] for b in keep}
        old["blocks"] = resolve_overlaps(
            keep + [b for b in old["blocks"] if b["id"] not in keep_ids
                    and block_day(b) not in locked and not b.get("entry_id")],
            locked={block_day(b) for b in keep} | locked)
        old["locked_days"] = cur.get("locked_days", [])
        old["rev"] = cur["rev"]
        old["updated"] = datetime.now(UTC).isoformat()
        save(monday, old)
        return old


def record_feedback(d):
    """Store what was suggested next to what was submitted, so recurring
    edits (trimmed days, renamed tasks, moved blocks) can become rules."""
    storage.load().write_feedback(d["monday"], dict(
        monday=d["monday"], submitted=d.get("submitted"),
        suggested=d.get("suggested"), suggested_ai=d.get("suggested_ai"),
        final=d["blocks"]))
