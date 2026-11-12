"""Zoom calls with their actual times, from the web portal's usage export
(Reports -> Usage -> Export as CSV, saved to raw/<name>/ in the store:
data/raw/<name>/ for the JSON store). Only covers
meetings you hosted. Times in the export are in your profile's timezone.

Records: `attended`, type `call`, subject title (the topic), attrs
participants; one per start time across overlapping exports.

Options:
  min_minutes  calls shorter than this are skipped (default 5); so are
               calls alone
"""

import csv
import io
from datetime import datetime, timedelta

from ..blocks import TZ
from ..ingest import Record, Subject
from . import Source


class ZoomExport(Source):
    roles = {"attended"}

    def convert(self):
        min_minutes = self.opts.get("min_minutes", 5)
        for f in sorted(self.raw.names("*.csv")):
            with io.StringIO(self.raw.text(f, encoding="utf-8-sig"), newline="") as fh:
                for r in csv.DictReader(fh):
                    try:
                        s = datetime.strptime(r["Start time"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=TZ)
                        e = datetime.strptime(r["End time"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=TZ)
                        n = int(r["Participants"])
                    except (KeyError, ValueError):
                        continue
                    if n < 2 or e - s < timedelta(minutes=min_minutes):
                        continue
                    # one call per start time, whatever the export says of it
                    yield Record(id=f"zoom:{s.isoformat()}", start=s, end=e, type="call",
                                 role="attended", subject=Subject(title=r.get("Topic") or None),
                                 attrs=dict(participants=n))
