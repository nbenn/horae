"""ClickUp (API v2) as billing backend.

The history snapshot is the raw API time entries of the user, in
data/raw/clickup/entries.json.

Options:
  team            workspace (team) id
  user            your user id
  token_keychain  Keychain service holding the personal API token. The token
                  has full account access: never print, log or commit it.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from ..blocks import TZ, dt
from ..config import keychain
from . import Backend

API = "https://api.clickup.com/api/v2"


def ms(t):
    return int(dt(t).timestamp() * 1000)


class ClickUp(Backend):
    name = "clickup"

    def __init__(self, **opts):
        super().__init__(**opts)
        self.team, self.user = str(opts["team"]), str(opts["user"])
        self._tasks = {}

    def call(self, method, path, body=None):
        token = keychain(self.opts.get("token_keychain", "clickup-api-token"))
        if not token:
            raise RuntimeError("ClickUp token not found in the Keychain")
        req = urllib.request.Request(
            API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": token, "Content-Type": "application/json"})
        try:
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"ClickUp {method} {path}: {e.code} {e.read().decode()}")

    def _entries(self, lo_ms, hi_ms, tags=False):
        return self.call("GET", f"/team/{self.team}/time_entries?start_date={lo_ms}"
                         f"&end_date={hi_ms}&assignee={self.user}"
                         f"{'&include_task_tags=true' if tags else ''}"
                         "&include_location_names=true")["data"]

    def _raw_history(self):
        with open(self.raw("entries.json")) as f:
            return json.load(f)

    def history(self):
        out = []
        for e in self._raw_history():
            s = datetime.fromtimestamp(int(e["start"]) / 1000, TZ)
            loc = e.get("task_location") or {}
            t = e.get("task") or {}
            out.append(dict(start=s, end=s + timedelta(
                milliseconds=int(e["duration"])), task_id=t.get("id"),
                task=t.get("name"), list_id=loc.get("list_id"),
                list_name=loc.get("list_name")))
        return out

    def existing(self, lo, hi):
        out = []
        for e in self._entries(ms(lo), ms(hi)):
            s = datetime.fromtimestamp(int(e["start"]) / 1000, timezone.utc)
            out.append(dict(
                id=e["id"], start=s.isoformat(),
                end=(s + timedelta(milliseconds=int(e["duration"]))).isoformat(),
                task=(e.get("task") or {}).get("name"),
                list=(e.get("task_location") or {}).get("list_name")))
        return out

    def tasks(self, list_id):
        """Recently booked tasks first, then open tasks from the API. Cached
        per process."""
        if list_id in self._tasks:
            return self._tasks[list_id]
        last = {}
        for h in self.history():
            if h["list_id"] == list_id and h["task_id"]:
                if h["task_id"] not in last or h["start"] > last[h["task_id"]][0]:
                    last[h["task_id"]] = (h["start"], h["task"])
        out = [dict(id=k, name=v[1], recent=True)
               for k, v in sorted(last.items(), key=lambda x: -x[1][0].timestamp())]
        seen = set(last)
        try:
            for page in range(5):
                res = self.call("GET", f"/list/{list_id}/task?page={page}"
                                "&order_by=updated&include_closed=true&subtasks=true")
                for t in res["tasks"]:
                    if t["id"] not in seen:
                        out.append(dict(id=t["id"], name=t["name"], recent=False))
                        seen.add(t["id"])
                if res.get("last_page", True):
                    break
        except Exception as e:  # history alone is still useful
            print("task fetch failed:", e, file=sys.stderr)
        self._tasks[list_id] = out
        return out

    def resolve(self, kind, ref):
        ref = ref.strip().rstrip("/")
        if kind == "task":
            m = re.search(r"/t/(?:\d+/)?([a-z0-9]+)$", ref) or re.fullmatch(r"#?([a-z0-9]+)", ref)
            t = self.call("GET", f"/task/{m.group(1) if m else ref}")
            return dict(id=t["id"], name=t["name"], list_id=t["list"]["id"],
                        list_name=t["list"]["name"])
        m = re.search(r"/li/(\d+)", ref) or re.search(r"(\d{6,})", ref)
        lst = self.call("GET", f"/list/{m.group(1) if m else ref}")
        return dict(list_id=lst["id"], name=lst["name"])

    def create_task(self, list_id, name):
        t = self.call("POST", f"/list/{list_id}/task",
                      dict(name=name, assignees=[int(self.user)]))
        self._tasks.pop(list_id, None)
        return t["id"]

    def create_entry(self, start, end, task_id):
        res = self.call("POST", f"/team/{self.team}/time_entries", dict(
            start=ms(start), duration=ms(end) - ms(start),
            tid=task_id, billable=False, description="",
            assignee=int(self.user)))
        return str(res["data"]["id"])

    def collect(self, frm, to):
        start, end = date.fromisoformat(frm), date.fromisoformat(to)
        day_ms = lambda d: ms(datetime.combine(d, datetime.min.time(), TZ))
        entries, d = [], start
        # the API returns at most one month per request
        while d <= end:
            nxt = min(d + timedelta(days=28), end + timedelta(days=1))
            entries += self._entries(day_ms(d), day_ms(nxt), tags=True)
            d = nxt
        os.makedirs(self.raw(), exist_ok=True)
        with open(self.raw("entries.json"), "w") as f:
            json.dump(entries, f)
        print(self.raw("entries.json"), len(entries), "entries")
