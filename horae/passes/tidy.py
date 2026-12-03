"""Tidy pass: join touching work blocks on the same task, split long ones."""

import os
from datetime import datetime, timedelta

from .. import conventions
from ..blocks import block_day, resolve_overlaps, seconds as ms


def tidy(draft, cap=None):
    """Join touching work blocks on the same task as long as the result stays
    within `cap` hours (default: `merge_max_hours` of the booking
    conventions, 5h), and split work blocks longer than `cap` into equal
    parts on the 30 minute grid. Submitted blocks and locked days are left
    alone."""
    if cap is None:
        cap = conventions.load().blocks.merge_max_hours
    locked = set(draft.get("locked_days", []))

    def key(b):
        return (b.get("list_id"), b.get("task_id") or (b.get("task") or "").lower())

    def fixed(b):
        return b.get("entry_id") or block_day(b) in locked

    out = []
    for b in sorted(draft["blocks"], key=lambda b: ms(b["start"])):
        prev = out[-1] if out else None
        if (prev and b["kind"] == prev["kind"] == "work"
                and not fixed(b) and not fixed(prev)
                and key(b) == key(prev) and key(b)[1]
                and ms(prev["end"]) == ms(b["start"])
                and (ms(b["end"]) - ms(prev["start"])) / 3600 <= cap):
            prev["end"] = b["end"]
            prev["repos"] = list(dict.fromkeys(prev.get("repos", []) + b.get("repos", [])))[:3]
            if b.get("ai_reason") and b["ai_reason"] != prev.get("ai_reason"):
                prev["ai_reason"] = f"{prev.get('ai_reason', '')} / {b['ai_reason']}".strip(" /")
        else:
            out.append(b)
    final = []
    for b in out:
        h = (ms(b["end"]) - ms(b["start"])) / 3600
        if b["kind"] != "work" or fixed(b) or h <= cap:
            final.append(b)
            continue
        slots = round(h * 2)
        n = -(-slots // int(cap * 2))
        sizes = [slots // n + (i < slots % n) for i in range(n)]
        t = datetime.fromisoformat(b["start"].replace("Z", "+00:00"))
        for i, k in enumerate(sizes):
            part = dict(b, start=t.isoformat(),
                        end=(t + timedelta(minutes=30 * k)).isoformat())
            if i:
                part["id"] = os.urandom(6).hex()
            final.append(part)
            t += timedelta(minutes=30 * k)
    draft["blocks"] = resolve_overlaps(final, locked=locked)
    return draft
