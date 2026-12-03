"""Sleep and sports activities from the Garmin Connect Personal API: times
you were definitely not working.

`collect` asks the API for the nights and activities in the range and keeps
only their times (and the activity type) in raw/<name>/ in the store
({sleep,activities}-FROM_TO.jsonl.gz): no heart rate, location or scores ever
reach horae. Records: `absence` intervals, type "sleep" or the activity type
("running", "road_biking", ...). The suggestions carve them out and drop
evidence during them; the app draws them in the bar left of each day.

Auth: a personal API key (Garmin Connect -> Account -> Personal API Key) is
exchanged for an access token on every run.

Options:
  api_key_secret  name of the secret holding the API key
  url             the API (default https://personal.connectapi.garmin.com)
  sleep           whether nights count (default true)
  activities      activity types that count (default: all)
  exclude         activity types that don't, e.g. ["walking"] (default none)
  min_minutes     shorter activities are skipped (default 15)
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta

from ..ingest import Record
from ..secrets import require
from . import Source

API = "https://personal.connectapi.garmin.com"
TOKEN = "/personalapitoken-service/personal-api/personal-api-key/token"
SLEEP = "/sleep-service/sleep/dailySleepSummariesByDate"
ACTIVITIES = "/activitylist-service/activities/search/activities"
CHUNK = 31   # days per sleep request
PAGE = 100   # activities per request


class GarminError(RuntimeError):
    pass


def _ms(x):
    return datetime.fromtimestamp(x / 1000, UTC)


def nights(rows):
    """Minimal sleep rows (id, start, end in UTC) from sleep summaries."""
    out = []
    for r in rows or []:
        s, e = r.get("sleepStartTimestampGMT"), r.get("sleepEndTimestampGMT")
        if s and e and e > s:
            out.append(dict(id=str(r.get("id") or s), start=_ms(s).isoformat(), end=_ms(e).isoformat()))
    return out


def activities(rows):
    """Minimal activity rows (id, type, start, end in UTC) from the activity
    list."""
    out = []
    for r in rows or []:
        try:
            s = datetime.strptime(r["startTimeGMT"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
            dur = float(r.get("elapsedDuration") or r["duration"])
        except (KeyError, TypeError, ValueError):
            continue
        typ = (r.get("activityType") or {}).get("typeKey") or "activity"
        out.append(dict(id=str(r["activityId"]), type=typ, start=s.isoformat(),
                        end=(s + timedelta(seconds=dur)).isoformat()))
    return out


class Garmin(Source):
    roles = {"absence"}

    # --- the API --------------------------------------------------------------

    @property
    def url(self):
        return self.opts.get("url", API).rstrip("/")

    def _open(self, req):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            # only the status: the body may echo the request
            raise GarminError(f"Garmin API {req.get_method()} {urllib.parse.urlsplit(req.full_url).path}: "
                              f"HTTP {e.code}") from None

    def token(self):
        """A 24 h access token for the API key (the endpoint returns a bare
        JWT)."""
        key = require(self.opts["api_key_secret"])
        _, body = self._open(urllib.request.Request(
            self.url + TOKEN, method="POST", headers={"Authorization": f"ApiKey {key}"}))
        return body.decode().strip().strip('"')

    def get(self, token, path, params):
        status, body = self._open(urllib.request.Request(
            f"{self.url}{path}?{urllib.parse.urlencode(params)}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}))
        return json.loads(body) if status != 204 and body else None

    # --- collect --------------------------------------------------------------

    def fetch(self, frm, to):
        start, end = date.fromisoformat(frm), date.fromisoformat(to)
        tok = self.token()
        sleep = []
        a = start
        while a <= end:
            b = min(end, a + timedelta(days=CHUNK - 1))
            sleep += nights(self.get(tok, SLEEP, dict(startDate=a.isoformat(), endDate=b.isoformat())))
            a = b + timedelta(days=1)
        acts, offset = [], 0
        while True:
            page = self.get(tok, ACTIVITIES, dict(startDate=frm, endDate=to, start=offset, limit=PAGE,
                                                  sortOrder="asc")) or []
            acts += activities(page)
            if len(page) < PAGE:
                break
            offset += PAGE
        for kind, rows in (("sleep", sleep), ("activities", acts)):
            out = self.raw.write(f"{kind}-{frm}_{to}.jsonl.gz", "".join(json.dumps(r) + "\n" for r in rows))
            print(f"{out}: {len(rows)} {kind}")

    # --- records --------------------------------------------------------------

    def _rows(self, kind):
        """Rows of all snapshots of `kind`, one per id (the newest wins)."""
        rows = {}
        for _, line in self.raw.lines(f"{kind}-*.jsonl.gz"):
            r = json.loads(line)
            rows[r["id"]] = r
        return rows.values()

    def convert(self):
        out = []
        if self.opts.get("sleep", True):
            for r in self._rows("sleep"):
                out.append(Record(id=f"garmin:sleep:{r['id']}", start=r["start"], end=r["end"],
                                  type="sleep", role="absence"))
        only, exclude = self.opts.get("activities"), set(self.opts.get("exclude", ()))
        least = timedelta(minutes=self.opts.get("min_minutes", 15))
        for r in self._rows("activities"):
            if (only is not None and r["type"] not in only) or r["type"] in exclude:
                continue
            rec = Record(id=f"garmin:activity:{r['id']}", start=r["start"], end=r["end"],
                         type=r["type"], role="absence")
            if rec.end - rec.start >= least:
                out.append(rec)
        return out
