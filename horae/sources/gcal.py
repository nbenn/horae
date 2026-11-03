"""Google Calendar via the calendar's secret iCal URL.

Collecting expands recurring events into data/raw/<name>/FROM_TO.jsonl.gz,
one object per line with keys start, end, all_day, summary, status, busy,
my_status, organizer_domain, attendee_domains, n_attendees, video. Needs the
packages icalendar and recurring-ical-events.

Options:
  email         your address, to find your own response to invitations
  url_keychain  Keychain service holding the secret iCal URL
"""

import glob
import gzip
import json
import os
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta

from ..blocks import TZ
from ..config import keychain
from . import Source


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


class GoogleCalendar(Source):
    def meetings(self):
        seen, evs = set(), []
        for f in sorted(glob.glob(self.raw("*.jsonl.gz"))):
            for line in gzip.open(f, "rt"):
                e = json.loads(line)
                key = (e["start"], e["summary"])
                if key in seen:
                    continue
                seen.add(key)
                evs.append(dict(e, start=datetime.fromisoformat(e["start"]),
                                end=datetime.fromisoformat(e["end"])))
        return evs

    def collect(self, frm, to):
        import icalendar
        import recurring_ical_events
        url = keychain(self.opts["url_keychain"])
        start, end = date.fromisoformat(frm), date.fromisoformat(to)
        cal = icalendar.Calendar.from_ical(urllib.request.urlopen(url).read())
        evs = recurring_ical_events.of(cal).between(start, end + timedelta(days=1))
        me = self.opts["email"].lower()
        rows = sorted((convert(e, me) for e in evs), key=lambda r: r["start"])
        os.makedirs(self.raw(), exist_ok=True)
        out = self.raw(f"{frm}_{to}.jsonl.gz")
        with gzip.open(out, "wt") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        print(out, len(rows), "events")
