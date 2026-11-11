"""Zoom calls with their actual times, from the web portal's usage export
(Reports -> Usage -> Export as CSV, saved to data/raw/<name>/). Only covers
meetings you hosted. Times in the export are in your profile's timezone.

Built on the ingest format: each CSV row becomes a `call` document; horae
does the rest (deduplication across overlapping exports, the `calls` signal).

Options:
  min_minutes  calls shorter than this are skipped (default 5); so are
               calls alone
"""

import csv
import glob
from datetime import datetime, timedelta

from ..blocks import TZ
from ..ingest import Call
from .stream import StreamSource


class ZoomExport(StreamSource):
    def read(self):
        min_minutes = self.opts.get("min_minutes", 5)
        for f in sorted(glob.glob(self.raw("*.csv"))):
            with open(f, newline="", encoding="utf-8-sig") as fh:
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
                    yield Call(id=s.isoformat(), start=s, end=e, topic=r.get("Topic", ""),
                               participants=n)
