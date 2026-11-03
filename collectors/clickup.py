"""Fetch a user's past ClickUp time entries for a date range.

Writes the raw API entries as a JSON array. The token is read from the macOS
Keychain (service `clickup-api-token`).

Usage: python3 collectors/clickup.py FROM TO OUT.json  (FROM/TO as YYYY-MM-DD)
"""

import json
import subprocess
import sys
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TEAM, USER = "1234567", "12345678"
TZ = ZoneInfo("Europe/Zurich")
API = "https://api.clickup.com/api/v2"


def token():
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", "clickup-api-token", "-w"],
        text=True).strip()


def get(path, tok):
    req = urllib.request.Request(API + path, headers={"Authorization": tok})
    return json.load(urllib.request.urlopen(req))


def ms(d):
    return int(datetime.combine(d, datetime.min.time(), TZ).timestamp() * 1000)


def main(start, end, out):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    tok, entries, d = token(), [], start
    # the API returns at most one month per request
    while d <= end:
        nxt = min(d + timedelta(days=28), end + timedelta(days=1))
        entries += get(f"/team/{TEAM}/time_entries?start_date={ms(d)}"
                       f"&end_date={ms(nxt)}&assignee={USER}"
                       "&include_task_tags=true&include_location_names=true",
                       tok)["data"]
        d = nxt
    with open(out, "w") as f:
        json.dump(entries, f)
    print(len(entries), "entries")


if __name__ == "__main__":
    main(*sys.argv[1:])
