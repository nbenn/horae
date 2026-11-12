"""Desktop activity from a local ActivityWatch server.

Two streams: AFK status (when the desktop was in use) becomes `presence`
records, the active window (app and title) `context` records. Presence feeds
the suggestions; window titles stay local: `context` records are only shown
in the app's drill-down and never reach the AI step (and llm defaults to
"none" here).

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
from datetime import date, datetime, timedelta, UTC

from ..ingest import Record
from . import Source

KINDS = dict(afk="afkstatus", window="currentwindow")


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class ActivityWatch(Source):
    default_llm = "none"
    roles = {"presence", "context"}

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
                if (end is None or e["start"] < end) and (start is None or e["end"] > start):
                    out.append(e)
        return out

    def events(self, stream, start, end):
        """Raw events of `stream` ("afk" or "window") overlapping [start, end):
        from the live server, else the snapshots."""
        if start is not None and end is not None:
            try:
                return self._live(stream, start, end)
            except (OSError, ValueError):
                pass
        return self._snapshot(stream, start, end)

    def records(self, lo=None, hi=None, roles=None):
        """AFK events become `presence` records (state active or idle), window
        events `context` records (attrs app, text = the window title)."""
        out = []
        if roles is None or "presence" in roles:
            for e in self.events("afk", lo, hi):
                out.append(Record(start=e["start"], end=e["end"], type="afk", role="presence",
                                  attrs=dict(state="active" if e.get("status") == "not-afk" else "idle")))
        if roles is None or "context" in roles:
            for e in self.events("window", lo, hi):
                out.append(Record(start=e["start"], end=e["end"], type="window", role="context",
                                  attrs=dict(app=e.get("app")), text=e.get("title") or None))
        return out

    def fetch(self, frm, to):
        start = datetime.combine(date.fromisoformat(frm), datetime.min.time()).astimezone()
        end = datetime.combine(date.fromisoformat(to) + timedelta(days=1),
                               datetime.min.time()).astimezone()
        os.makedirs(self.raw(), exist_ok=True)
        for stream in KINDS:
            evs = self._live(stream, start, end)
            path = self.raw(f"{stream}-{frm}_{to}.jsonl.gz")
            with gzip.open(path, "wt") as f:
                for e in evs:
                    f.write(json.dumps(dict(e, start=e["start"].astimezone(UTC).isoformat(),
                                            end=e["end"].astimezone(UTC).isoformat())) + "\n")
            print(f"{path}: {len(evs)} events")
