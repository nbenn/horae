"""Desktop activity from a local ActivityWatch server.

Two streams: AFK status (when the desktop was in use) and the active window
(app and title). The AFK stream feeds the suggestions; window titles stay
local: `describe` gives the AI step nothing, and they are only shown in the
app's drill-down.

Reads the live server and falls back to snapshots in data/raw/<name>/ when it
isn't running; `collect` writes them ({afk,window}-FROM_TO.jsonl.gz).

Options:
  url  the server's API (default http://127.0.0.1:5600/api/0)
"""

import glob
import gzip
import json
import os
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from . import Source

KINDS = dict(afk="afkstatus", window="currentwindow")


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def merge(intervals, gap=timedelta(0)):
    out = []
    for s, e in sorted(intervals):
        if out and s - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


class ActivityWatch(Source):
    def _get(self, path):
        url = self.opts.get("url", "http://127.0.0.1:5600/api/0")
        with urllib.request.urlopen(url + path, timeout=10) as r:
            return json.load(r)

    def _bucket(self, kind):
        """Id of the bucket of type `kind` (afkstatus, currentwindow)."""
        buckets = self._get("/buckets/")
        ids = [k for k, v in buckets.items() if v["type"] == kind]
        return max(ids, key=lambda k: buckets[k].get("last_updated") or "") if ids else None

    def _live(self, stream, start, end):
        b = self._bucket(KINDS[stream])
        if not b:
            return []
        q = urllib.parse.urlencode(dict(start=start.isoformat(), end=end.isoformat(), limit=-1))
        out = []
        for e in self._get(f"/buckets/{urllib.parse.quote(b)}/events?{q}"):
            s = _ts(e["timestamp"])
            out.append(dict(start=s, end=s + timedelta(seconds=e["duration"]), **e["data"]))
        return out

    def _snapshot(self, stream, start, end):
        seen, out = set(), []
        for f in sorted(glob.glob(self.raw(f"{stream}-*.jsonl.gz"))):
            for line in gzip.open(f, "rt"):
                e = json.loads(line)
                key = (e["start"], e["end"], e.get("status"), e.get("app"), e.get("title"))
                if key in seen:
                    continue
                seen.add(key)
                e.update(start=_ts(e["start"]), end=_ts(e["end"]))
                if e["end"] > start and e["start"] < end:
                    out.append(e)
        return out

    def events(self, stream, start, end):
        """Raw events of `stream` ("afk" or "window") overlapping [start, end)."""
        try:
            return self._live(stream, start, end)
        except OSError:
            return self._snapshot(stream, start, end)

    def active(self, start, end, gap=timedelta(0)):
        """Merged intervals in [start, end) when the desktop was in use, joining
        those at most `gap` apart. The AFK bucket holds overlapping duplicates,
        hence the merge."""
        iv = [(max(e["start"], start), min(e["end"], end))
              for e in self.events("afk", start, end) if e.get("status") == "not-afk"]
        return [(s, e) for s, e in merge([x for x in iv if x[1] > x[0]], gap)]

    def coverage(self, start, end):
        """(first, last) moment in [start, end) the AFK watcher reported
        anything, else None. Outside it, the absence of activity means nothing."""
        ev = self.events("afk", start, end)
        if not ev:
            return None
        return max(min(e["start"] for e in ev), start), min(max(e["end"] for e in ev), end)

    def presence(self, lo, hi, gap):
        try:
            cov = self.coverage(lo, hi)
            if not cov:
                return None
            return dict(covered=cov, sessions=self.active(lo, hi, gap))
        except Exception:
            return None

    def detail(self, start, end):
        """Time per app and window title in [start, end), plus active seconds.
        For the local UI only."""
        apps = {}
        for e in self.events("window", start, end):
            sec = (min(e["end"], end) - max(e["start"], start)).total_seconds()
            if sec <= 0:
                continue
            a = apps.setdefault(e.get("app") or "?", dict(seconds=0, titles={}))
            a["seconds"] += sec
            t = e.get("title") or ""
            a["titles"][t] = a["titles"].get(t, 0) + sec
        act = sum((e - s).total_seconds() for s, e in self.active(start, end))
        return dict(
            active_seconds=round(act),
            apps=[dict(app=k, seconds=round(v["seconds"]),
                       titles=[dict(title=t, seconds=round(s)) for t, s in
                               sorted(v["titles"].items(), key=lambda x: -x[1])[:15]])
                  for k, v in sorted(apps.items(), key=lambda x: -x[1]["seconds"])])

    def collect(self, frm, to):
        start = datetime.combine(date.fromisoformat(frm), datetime.min.time()).astimezone()
        end = datetime.combine(date.fromisoformat(to) + timedelta(days=1),
                               datetime.min.time()).astimezone()
        os.makedirs(self.raw(), exist_ok=True)
        for stream in KINDS:
            evs = self._live(stream, start, end)
            path = self.raw(f"{stream}-{frm}_{to}.jsonl.gz")
            with gzip.open(path, "wt") as f:
                for e in evs:
                    f.write(json.dumps(dict(e, start=e["start"].astimezone(timezone.utc).isoformat(),
                                            end=e["end"].astimezone(timezone.utc).isoformat())) + "\n")
            print(f"{path}: {len(evs)} events")
