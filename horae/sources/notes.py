"""Free-text, dated notes: vacation, offline work, meetings not in the
calendar, corrections. They take precedence over collected activity.

Notes are list items below a "## Notes" heading:
  - 2026-10-12..2026-10-16: vacation
  - 2026-10-28 14:00: Jour fixe cancelled

Records: `annotation`, type `note`, text; whole days (`day`/`until`) or, with
a time, a point in time (an interval with an end time). Whether a note means
a day off or a cancellation is decided when the timeline is built.

Options:
  path  the notes file (default: notes.md in the store, for the JSON store
        data/notes.md)
"""

import os
import re
from datetime import date, datetime, time

from ..blocks import TZ
from ..ingest import Record
from ..storage import Blobs
from . import Source

RX = re.compile(r"^- (\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?"
                r"(?: (\d{1,2}:\d{2})(?:-(\d{1,2}:\d{2}))?)?: (.*)$")


class Notes(Source):
    roles = {"annotation"}

    def text(self):
        """The notes file, "" if there is none."""
        p = self.opts.get("path")
        if p:
            p = os.path.expanduser(p)
            if not os.path.exists(p):
                return ""
            with open(p, encoding="utf-8") as f:
                return f.read()
        return Blobs("").text("notes.md") or ""

    def convert(self):
        in_notes = False
        for line in self.text().splitlines():
            if line.startswith("## Notes"):
                in_notes = True
            m = RX.match(line.strip()) if in_notes else None
            if m:
                a = date.fromisoformat(m.group(1))
                b = date.fromisoformat(m.group(2)) if m.group(2) else a
                if m.group(3):
                    at = lambda hm, a=a: datetime.combine(a, time.fromisoformat(hm.zfill(5)), TZ)
                    when = dict(start=at(m.group(3)), end=at(m.group(4)) if m.group(4) else None)
                else:
                    when = dict(day=a, until=b)
                yield Record(type="note", role="annotation", text=m.group(5), **when)
