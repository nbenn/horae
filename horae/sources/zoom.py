"""Zoom calls with their actual times, from the web portal's usage export
(Reports -> Usage -> Export as CSV, saved to data/raw/<name>/). Only covers
meetings you hosted. Times in the export are in your profile's timezone.

Options:
  min_minutes  calls shorter than this are skipped (default 5); so are
               calls alone
"""

import csv
import glob
from datetime import datetime, timedelta

from ..blocks import TZ
from . import Source


class ZoomExport(Source):
    def calls(self):
        min_minutes = self.opts.get("min_minutes", 5)
        seen, out = set(), []
        for f in sorted(glob.glob(self.raw("*.csv"))):
            with open(f, newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    try:
                        s = datetime.strptime(r["Start time"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=TZ)
                        e = datetime.strptime(r["End time"], "%m/%d/%Y %I:%M:%S %p").replace(tzinfo=TZ)
                        n = int(r["Participants"])
                    except (KeyError, ValueError):
                        continue
                    if n < 2 or e - s < timedelta(minutes=min_minutes) or s in seen:
                        continue
                    seen.add(s)
                    out.append(dict(start=s, end=e, topic=r.get("Topic", ""), participants=n))
        return out
