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

import importlib
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from importlib.metadata import entry_points

from .. import ingest
from ..config import settings


class Source:
    """Base class of a source. Override any of:

      fetch(frm, to)  collect data for a date range (ISO dates; CLI: python -m
                      horae collect NAME FROM TO). Either return records,
                      which horae validates and stores (blobs
                      "records/<name>"), or save native snapshots with
                      self.raw.write() yourself and return None.
      convert()       records derived from local data (the native snapshots
                      in self.raw, a file you keep) whenever they are read.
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

    @cached_property
    def raw(self):
        """This source's native snapshots (horae.storage.Blobs): names(),
        text(), lines(), write()."""
        from ..storage import Blobs
        return Blobs(f"raw/{self.name}")

    @cached_property
    def collected(self):
        """This source's collected records, one blob per run."""
        from ..storage import Blobs
        return Blobs(f"records/{self.name}")

    def record_files(self):
        """(name, text) of the stored record files, oldest first (newer ones
        override records with the same id)."""
        c = self.collected
        names = [n for n in c.names() if n.endswith((".jsonl", ".jsonl.gz"))]
        return [(f"{c.ns}/{n}", c.text(n)) for n in names]

    def stored(self):
        out = []
        for where, text in self.record_files():
            out += ingest.parse_lines(text.splitlines(), where=where)
        return out

    def store(self, recs, frm, to):
        recs = [ingest.parse(r) for r in recs]  # all valid before anything is written
        out = self.collected.write(f"{frm}_{to}.jsonl.gz",
                                   "".join(ingest.dump(r) + "\n" for r in recs))
        return out, len(recs)

    def collect(self, frm, to):
        recs = self.fetch(frm, to)
        if recs is not None:
            out, n = self.store(recs, frm, to)
            print(out, n, "records")
        save_cursor(self.name, to)

    # --- files from locations (horae/locations.py) -------------------------------

    def locations(self, default=None):
        """{key: Location} from the options: `locations` (a table of key =
        location) and/or `location` (one, under the key of the `key` option,
        default ""); `default` (a spec) if neither is set."""
        from ..locations import Location
        specs = dict(self.opts.get("locations", {}))
        if "location" in self.opts:
            specs[self.opts.get("key", "")] = self.opts["location"]
        if not specs and default:
            specs[self.opts.get("key", "")] = default
        return {k: Location(v) for k, v in specs.items()}

    def changes(self, key, location, pattern="*"):
        """The files of `location` matching `pattern` that are new or changed
        since the last run (by size and mtime / ETag), as a Changes: iterate
        it for their relative paths, read them with location.open(), store
        what you made of them, then call commit() so the next run skips
        them. Without commit() they are handed out again."""
        return Changes(self, key, location, pattern)


class Changes:
    """New and changed files of one location (Source.changes)."""

    def __init__(self, source, key, location, pattern):
        from .. import storage
        self.store, self.source, self.key, self.location = storage.load(), source.name, key, location
        self.listing = location.files(pattern)
        seen = (self.store.get_doc("locations", self.source)[0] or {}).get(key, {})
        old = seen.get("files", {}) if seen.get("url") == location.url else {}
        self.files = [rel for rel, sig in self.listing.items() if old.get(rel) != sig]

    def __iter__(self):
        return iter(self.files)

    def __len__(self):
        return len(self.files)

    def commit(self):
        """Remember the listing: these files count as read."""
        doc = self.store.get_doc("locations", self.source)[0] or {}
        doc[self.key] = dict(url=self.location.url, files=self.listing,
                             at=datetime.now(UTC).isoformat(timespec="seconds"))
        self.store.put_doc("locations", self.source, doc)


# --- cursors: how far each source has been collected ------------------------------

def cursors():
    from .. import storage
    return storage.load().get_doc("records", "cursors")[0] or {}


def save_cursor(name, to):
    c = cursors()
    prev = c.get(name, {}).get("through")
    c[name] = dict(through=max(to, prev) if prev else to,
                   at=datetime.now(UTC).isoformat(timespec="seconds"))
    from .. import storage
    storage.load().put_doc("records", "cursors", c)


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
    "garmin": "horae.sources.garmin:Garmin",
    "notes": "horae.sources.notes:Notes",
    "command": "horae.sources.command:Command",
    "jsonl": "horae.sources.command:Folder",
}

ENTRY_POINTS = "horae.sources"


def plugins():
    """Source types registered by installed packages: {name: entry point}."""
    return {ep.name: ep for ep in entry_points(group=ENTRY_POINTS)}


def lookup(typ, types, group, what):
    """The class for a type name: built-in (`types`), registered under the
    entry point `group`, or "package.module:Class"."""
    if typ in types:
        typ = types[typ]
    elif ":" not in typ:
        eps = {ep.name: ep for ep in entry_points(group=group)}
        if typ not in eps:
            known = sorted(set(types) | set(eps))
            raise ValueError(f"unknown {what} type '{typ}' (known: {', '.join(known)}; "
                             f"or use \"package.module:Class\")")
        return eps[typ].load()
    mod, cls = typ.split(":")
    return getattr(importlib.import_module(mod), cls)


def resolve(typ):
    """The class for a source type: built-in, registered plugin or module path."""
    return lookup(typ, TYPES, ENTRY_POINTS, "source")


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
