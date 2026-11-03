"""Collect Google Calendar events from the secret iCal URL for a date range.

Recurring events are expanded. Emits one JSON object per line with keys start,
end, all_day, summary, status, busy, my_status, organizer_domain,
attendee_domains, n_attendees, video. The URL is read from the macOS Keychain
(service `google-calendar-ical-url`).

Usage: .venv/bin/python collectors/gcal.py ME@DOMAIN FROM TO OUT.jsonl.gz
       (FROM/TO as YYYY-MM-DD, inclusive)
"""

import gzip
import json
import subprocess
import sys
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

TZ = ZoneInfo("Europe/Zurich")


def ical_url():
    return subprocess.check_output(
        ["security", "find-generic-password", "-s", "google-calendar-ical-url",
         "-w"], text=True).strip()


def email(x):
    return str(x).removeprefix("mailto:").lower()


def as_dt(x):
    if isinstance(x, datetime):
        return x.astimezone(TZ) if x.tzinfo else x.replace(tzinfo=TZ)
    return datetime.combine(x, datetime.min.time(), TZ)


def convert(ev, me):
    start, end = ev.get("DTSTART").dt, ev.get("DTEND")
    end = end.dt if end else start
    all_day = not isinstance(start, datetime)
    attendees = ev.get("ATTENDEE") or []
    if not isinstance(attendees, list):
        attendees = [attendees]
    mine = [a for a in attendees if email(a) == me]
    others = [email(a) for a in attendees if email(a) != me]
    organizer = email(ev.get("ORGANIZER", ""))
    desc = str(ev.get("DESCRIPTION", ""))
    return dict(
        start=as_dt(start).isoformat(), end=as_dt(end).isoformat(),
        all_day=all_day, summary=str(ev.get("SUMMARY", "")),
        status=str(ev.get("STATUS", "")).lower() or None,
        busy=str(ev.get("TRANSP", "OPAQUE")) == "OPAQUE",
        my_status=mine[0].params.get("PARTSTAT", "").lower() if mine else None,
        organizer_domain=organizer.split("@")[-1] if "@" in organizer else None,
        attendee_domains=dict(Counter(a.split("@")[-1] for a in others)),
        n_attendees=len(attendees),
        video=bool(ev.get("X-GOOGLE-CONFERENCE")) or "meet.google.com" in desc
        or "zoom.us" in desc or "teams.microsoft.com" in desc,
    )


def main(me, start, end, out):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    cal = icalendar.Calendar.from_ical(urllib.request.urlopen(ical_url()).read())
    evs = recurring_ical_events.of(cal).between(start, end + timedelta(days=1))
    rows = sorted((convert(e, me.lower()) for e in evs), key=lambda r: r["start"])
    with gzip.open(out, "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    print(len(rows), "events")


if __name__ == "__main__":
    main(*sys.argv[1:])
