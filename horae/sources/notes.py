"""Free-text, dated notes: vacation, offline work, meetings not in the
calendar, corrections. They take precedence over collected activity.

Notes are list items below a "## Notes" heading:
  - 2026-10-12..2026-10-16: vacation
  - 2026-10-28 14:00: Jour fixe cancelled

Built on the ingest format: each item becomes a `note` document.

Options:
  path  the notes file (default data/notes.md)
"""

import os
import re
from datetime import date

from ..config import data_dir
from ..ingest import Note
from .stream import StreamSource

RX = re.compile(r"^- (\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?"
                r"(?: (\d{1,2}:\d{2})(?:-(\d{1,2}:\d{2}))?)?: (.*)$")


class Notes(StreamSource):
    def path(self):
        return self.opts.get("path") or data_dir("notes.md")

    def read(self):
        if not os.path.exists(self.path()):
            return
        in_notes = False
        for line in open(self.path()):
            if line.startswith("## Notes"):
                in_notes = True
            m = RX.match(line.strip()) if in_notes else None
            if m:
                a = date.fromisoformat(m.group(1))
                b = date.fromisoformat(m.group(2)) if m.group(2) else a
                yield Note(start=a, end=b, time=m.group(3), text=m.group(5))
