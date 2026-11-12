"""A small synthetic world for the tests: config and raw data for the week of
Monday 2026-03-02 (plus booking history the week before), in a temp dir.

The config is written in pytest_configure, before any horae module is
imported, because the timezone and settings are read at import time. The
billing backend is tests.fakes.FakeBackend: it reads history like ClickUp but
never touches the network or the Keychain.
"""

import csv
import gzip
import json
import os
import shutil
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

TZ = ZoneInfo("Europe/Zurich")
ROOT = tempfile.mkdtemp(prefix="horae-tests-")
CONFIG = os.path.join(ROOT, "config")
DATA = os.path.join(ROOT, "data")
MONDAY = "2026-03-02"
COLLECTOR = os.path.join(ROOT, "collector.sh")


def at(day, hm):
    """Aware datetime on 2026-03-<day> at "HH:MM" local time."""
    h, m = map(int, hm.split(":"))
    return datetime(2026, 3, day, h, m, tzinfo=TZ) if day > 0 else \
        datetime(2026, 2, 28 + day, h, m, tzinfo=TZ)


def iso(t):
    return t.isoformat()


def write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def write_config():
    os.makedirs(CONFIG, exist_ok=True)
    with open(os.path.join(CONFIG, "horae.toml"), "w") as f:
        f.write(f'''
timezone = "Europe/Zurich"
data_dir = "{DATA}"

[backend]
type = "tests.fakes:FakeBackend"
team = "1"
user = "2"

[storage]
type = "json"

[secrets]
type = "env"

[sources.claude]
type = "claude"
root = "/work"

[sources.github]
type = "github"
login = "octocat"

[sources.gcal]
type = "gcal"
email = "me@example.com"
url_secret = "unused"

[sources.zoom]
type = "zoom"

[sources.activitywatch]
type = "activitywatch"
url = "http://127.0.0.1:9/api/0"   # nothing listens: snapshots are used

[sources.notes]
type = "notes"

# an external collector (a shell script): nothing is stored until a test
# runs `collect` for it (tests/test_ingest.py)
[sources.editor]
type = "command"
command = ["sh", "{COLLECTOR}", "{{from}}", "{{to}}"]
llm = "full"
''')
    with open(os.path.join(CONFIG, "projects.toml"), "w") as f:
        f.write('''
[projects.acme]
name = "ACME"
list = "L1"
repos = ["acme/*"]
workspaces = ["dev"]
calendar = ["ACME *"]
task_hint = "Meetings"

[projects.internal]
name = "Internal"
list = "L2"
titles = ["Team *"]
domains = ["partner.example"]
''')


def write_collector():
    """An external collector in shell: editing Wed 09:00-10:50 every 10
    minutes in acme/api, a meeting 13:00-14:00, and a commit GitHub also
    reports (same id). The date range ends up in each record's local payload."""
    with open(COLLECTOR, "w") as f:
        f.write('''#!/bin/sh
for h in 09 10; do for m in 00 10 20 30 40 50; do
  printf '{"start":"2026-03-04T%s:%s:00+01:00","type":"edit","role":"work",\
"subject":{"repo":"acme/api"},"text":"edit handlers.py",\
"data":{"range":"%s..%s","secret":"local only"}}\\n' $h $m "$1" "$2"
done; done
echo '{"start":"2026-03-04T13:00:00+01:00","end":"2026-03-04T14:00:00+01:00",'\\
'"type":"event","role":"scheduled","subject":{"title":"ACME planning"}}'
echo '{"id":"commit:acme/parser:a","start":"2026-03-03T10:40:00+01:00","type":"commit",'\\
'"role":"work","subject":{"repo":"acme/parser"},"text":"seen locally"}'
echo ''
''')


def write_data():
    raw = os.path.join(DATA, "raw")
    # agent prompts: Tue 09:00-11:00 in the parser repo, every 5 minutes
    rows = []
    t = at(3, "09:00")
    while t < at(3, "11:00"):
        rows.append(dict(type="user", timestamp=iso(t), sessionId="s1",
                         cwd="/work/parser/src", text=f"fix the parser at {t:%H:%M}"))
        rows.append(dict(type="assistant", timestamp=iso(t + timedelta(minutes=1)),
                         sessionId="s1", cwd="/work/parser/src", tools=["Edit"]))
        t += timedelta(minutes=5)
    rows.append(dict(type="user", timestamp=iso(at(3, "10:02")), sessionId="s1",
                     cwd="/work/parser", text="<command-name>/review</command-name>"
                     "<command-args>pr 7</command-args>"))
    write_jsonl(os.path.join(raw, "claude", "dev-2026-03-06.jsonl.gz"), rows)
    # GitHub: commits Tue, and Thu at 10:00 and 20:00
    gh = [dict(ts=iso(at(3, "10:40")), kind="commit", repo="acme/parser", number=7,
               title="Recover from errors", url="u1", sha="a"),
          dict(ts=iso(at(3, "10:41")), kind="commit", repo="acme/parser", number=7,
               title="Recover from errors", url="u1", sha="b"),
          dict(ts=iso(at(5, "10:00")), kind="pr_opened", repo="acme/api", number=3,
               title="API v2", url="u2"),
          dict(ts=iso(at(5, "20:00")), kind="commit", repo="acme/api", number=3,
               title="late agent commit", url="u2", sha="c")]
    write_jsonl(os.path.join(raw, "github", "octocat-2026-02-23_2026-03-08.jsonl.gz"), gh)
    # calendar: a weekly ACME sync (booked last week), a team meeting, vacation Fri
    cal = []
    for day in (-4, 3):  # Tue 2026-02-24 and Tue 2026-03-03
        cal.append(dict(start=iso(at(day, "14:00")), end=iso(at(day, "14:45")),
                        all_day=False, summary="ACME sync", status="confirmed",
                        busy=True, my_status="accepted"))
    cal.append(dict(start=iso(at(4, "11:00")), end=iso(at(4, "11:30")), all_day=False,
                    summary="Team weekly", status="confirmed", busy=True, my_status="accepted"))
    cal.append(dict(start="2026-03-06T00:00:00+01:00", end="2026-03-07T00:00:00+01:00",
                    all_day=True, summary="Vacation (OOO)", status="confirmed", busy=True,
                    my_status=None))
    write_jsonl(os.path.join(raw, "gcal", "2026-02-01_2026-03-31.jsonl.gz"), cal)
    # Zoom: a call Wed not in the calendar, a solo call and a short one
    os.makedirs(os.path.join(raw, "zoom"), exist_ok=True)
    with open(os.path.join(raw, "zoom", "usage.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Topic", "Start time", "End time", "Participants"])
        w.writerow(["Pairing", "03/04/2026 04:05:00 PM", "03/04/2026 04:50:00 PM", "2"])
        w.writerow(["Alone", "03/04/2026 08:00:00 AM", "03/04/2026 09:00:00 AM", "1"])
        w.writerow(["Blip", "03/04/2026 06:00:00 PM", "03/04/2026 06:02:00 PM", "3"])
    # ActivityWatch snapshot: Thu watched 08:00-22:00, desk use 09:30-11:30
    # (with a 5 minute break) and 14:00-16:00 (no evidence)
    afk = [dict(start=iso(at(5, "08:00")), end=iso(at(5, "22:00")), status="afk"),
           dict(start=iso(at(5, "09:30")), end=iso(at(5, "10:30")), status="not-afk"),
           dict(start=iso(at(5, "10:35")), end=iso(at(5, "11:30")), status="not-afk"),
           dict(start=iso(at(5, "14:00")), end=iso(at(5, "16:00")), status="not-afk")]
    write_jsonl(os.path.join(raw, "activitywatch", "afk-2026-03-02_2026-03-08.jsonl.gz"), afk)
    win = [dict(start=iso(at(5, "09:30")), end=iso(at(5, "10:30")), app="Editor", title="api.py"),
           dict(start=iso(at(5, "10:35")), end=iso(at(5, "11:00")), app="Browser", title="Docs"),
           dict(start=iso(at(5, "11:00")), end=iso(at(5, "11:30")), app="Editor", title="api.py")]
    write_jsonl(os.path.join(raw, "activitywatch", "window-2026-03-02_2026-03-08.jsonl.gz"), win)
    # booking history (ClickUp's raw format)
    def entry(eid, s, e, tid, name, lst, lname):
        return dict(id=eid, start=str(int(s.timestamp() * 1000)),
                    duration=str(int((e - s).total_seconds() * 1000)),
                    task=dict(id=tid, name=name),
                    task_location=dict(list_id=lst, list_name=lname))
    hist = [entry("h1", at(-4, "14:00"), at(-4, "14:45"), "T2", "Meetings", "L1", "ACME list"),
            entry("h2", at(-3, "09:00"), at(-3, "12:00"), "T1", "parser", "L1", "ACME list"),
            entry("h3", at(-2, "09:00"), at(-2, "10:00"), "T3", "Admin", "L3", "Admin list")]
    os.makedirs(os.path.join(raw, "clickup"), exist_ok=True)
    with open(os.path.join(raw, "clickup", "entries.json"), "w") as f:
        json.dump(hist, f)
    with open(os.path.join(DATA, "notes.md"), "w") as f:
        f.write("# Notes\n\n- 2026-01-01: before the heading, ignored\n\n## Notes\n\n"
                "- 2026-03-04: worked offline on slides\n"
                "- 2026-03-04 11:00: Team weekly cancelled\n"
                "- 2026-03-07: day off\n")


def pytest_configure(config):
    write_config()
    write_collector()
    write_data()
    os.environ["HORAE_CONFIG"] = CONFIG


def pytest_unconfigure(config):
    shutil.rmtree(ROOT, ignore_errors=True)


@pytest.fixture
def clean_drafts():
    """No drafts or feedback before (and after) the test."""
    for d in ("drafts", "feedback"):
        shutil.rmtree(os.path.join(DATA, d), ignore_errors=True)
    yield
    for d in ("drafts", "feedback"):
        shutil.rmtree(os.path.join(DATA, d), ignore_errors=True)
