"""Data sources: plugins that convert their native data into records
(horae/ingest.py, docs/ingest.md). Everything after that (storage, dedupe,
project mapping, reconciliation across sources, privacy) is done once, in
horae/timeline.py.

A source is configured as a table under `[sources.<name>]` in horae.toml with
a `type` plus its own options. The type is a built-in name from TYPES, a name
registered by an installed package under the entry point group
"horae.sources" (`pip install horae-foo` makes `type = "foo"` available), or
"package.module:Class". Sources are consulted in configuration order (the
first one wins when two report the same record). Writing one: docs/plugins.md.

Common options:
  llm  what the AI step may see of this source's records: "none", "summary"
       or "full" (default: the class's `default_llm`)
"""

import glob
import gzip
import importlib
import json
import os
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import entry_points

from .. import ingest
from ..config import data_dir, settings


def _open(path):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


class Source:
    """Base class of a source. Override any of:

      fetch(frm, to)  collect data for a date range (ISO dates; CLI: python -m
                      horae collect NAME FROM TO). Either return records,
                      which horae validates and stores in
                      data/records/<name>/, or save native snapshots under
                      self.raw() yourself and return None.
      convert()       records derived from local data (the native snapshots
                      in self.raw(), a file you keep) whenever they are read.
      records(lo, hi, roles)
                      all records, for sources that read a live API: may
                      restrict to those overlapping [lo, hi) and to `roles`
                      (a set, or None for all). Default: stored + converted.
    """

    default_llm = "summary"
    roles = None  # the roles this source produces (a set), None if unknown

    def __init__(self, name, **opts):
        self.name = name
        self.opts = opts
        self.llm = opts.get("llm", self.default_llm)
        if self.llm not in ingest.LLM_LEVELS:
            raise ValueError(f"source '{name}': llm must be one of {', '.join(ingest.LLM_LEVELS)}")

    # --- hooks ----------------------------------------------------------------

    def fetch(self, frm, to):
        raise NotImplementedError(f"source '{self.name}' has nothing to collect")

    def convert(self):
        return []

    def records(self, lo=None, hi=None, roles=None):
        return [*self.stored(), *self.convert()]

    # --- storage --------------------------------------------------------------

    def raw(self, *parts):
        """Folder for this source's native snapshots."""
        return data_dir("raw", self.name, *parts)

    def store_dir(self, *parts):
        """Folder for this source's collected records."""
        return data_dir("records", self.name, *parts)

    def files(self):
        """Stored record files, oldest first (newer ones override records with
        the same id)."""
        d = self.store_dir()
        fs = glob.glob(os.path.join(d, "*.jsonl")) + glob.glob(os.path.join(d, "*.jsonl.gz"))
        return sorted(fs, key=lambda f: (os.path.getmtime(f), f))

    def stored(self):
        out = []
        for f in self.files():
            with _open(f) as fh:
                out += ingest.parse_lines(fh, where=f)
        return out

    def store(self, recs, frm, to):
        recs = [ingest.parse(r) for r in recs]  # all valid before anything is written
        os.makedirs(self.store_dir(), exist_ok=True)
        out = self.store_dir(f"{frm}_{to}.jsonl.gz")
        tmp = out + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            for r in recs:
                f.write(ingest.dump(r) + "\n")
        os.replace(tmp, out)
        return out, len(recs)

    def collect(self, frm, to):
        recs = self.fetch(frm, to)
        if recs is not None:
            out, n = self.store(recs, frm, to)
            print(out, n, "records")
        save_cursor(self.name, to)


# --- cursors: how far each source has been collected ------------------------------

def cursor_path():
    return data_dir("records", "cursors.json")


def cursors():
    try:
        with open(cursor_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_cursor(name, to):
    c = cursors()
    prev = c.get(name, {}).get("through")
    c[name] = dict(through=max(to, prev) if prev else to,
                   at=datetime.now(UTC).isoformat(timespec="seconds"))
    os.makedirs(os.path.dirname(cursor_path()), exist_ok=True)
    tmp = cursor_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(c, f, indent=1)
    os.replace(tmp, cursor_path())


def since(name, overlap_days=2, default_days=30):
    """Start date for collecting `name` from its cursor: a little before where
    the last run ended (dedupe makes the overlap safe), else `default_days`
    back."""
    c = cursors().get(name)
    if c:
        return date.fromisoformat(c["through"]) - timedelta(days=overlap_days)
    return date.today() - timedelta(days=default_days)


# --- registry ---------------------------------------------------------------------

TYPES = {
    "claude": "horae.sources.claude:ClaudeCode",
    "github": "horae.sources.github:GitHub",
    "gcal": "horae.sources.gcal:GoogleCalendar",
    "zoom": "horae.sources.zoom:ZoomExport",
    "activitywatch": "horae.sources.activitywatch:ActivityWatch",
    "notes": "horae.sources.notes:Notes",
    "command": "horae.sources.command:Command",
    "jsonl": "horae.sources.command:Folder",
}

ENTRY_POINTS = "horae.sources"


def plugins():
    """Source types registered by installed packages: {name: entry point}."""
    return {ep.name: ep for ep in entry_points(group=ENTRY_POINTS)}


def resolve(typ):
    """The class for a source type: built-in, registered plugin or module path."""
    if typ in TYPES:
        typ = TYPES[typ]
    elif ":" not in typ:
        eps = plugins()
        if typ not in eps:
            known = sorted(set(TYPES) | set(eps))
            raise ValueError(f"unknown source type '{typ}' (known: {', '.join(known)}; "
                             f"or use \"package.module:Class\")")
        return eps[typ].load()
    mod, cls = typ.split(":")
    return getattr(importlib.import_module(mod), cls)


def instantiate(spec, *args, **kw):
    return resolve(spec)(*args, **kw)


def load():
    """The configured sources, in configuration order."""
    out = []
    for name, opts in settings().get("sources", {}).items():
        opts = dict(opts)
        typ = opts.pop("type", name)
        out.append(instantiate(typ, name, **opts))
    return out
