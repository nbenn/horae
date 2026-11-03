"""Data sources: where the raw signals come from.

A source is configured as a table under `[sources.<name>]` in horae.toml with
a `type` (a built-in name from TYPES, or "package.module:Class" for a source
living elsewhere) plus its own options. Sources are consulted in the order
they are configured. Each provides any of the signals of `Source`; raw
snapshots go to data/raw/<name>/.
"""

import importlib

from ..config import data_dir, settings


class Source:
    """Base class of a data source; every signal defaults to nothing.

    Signals:
      evidence(projects)   hints about what was worked on, as dicts with
                           t (aware datetime), project (id from projects.toml
                           or None), repo (or None) and source (this name),
                           plus whatever `describe` needs
      describe(events)     what the AI step may see of this source's evidence
                           within one block (events sorted by time); a dict
                           merged into the block's entry. Sources whose
                           details must stay local return {}.
      meetings()           planned meetings: start, end (aware datetimes),
                           all_day, summary, busy, my_status, status
      calls()              calls with their actual times: start, end, topic,
                           participants
      presence(lo, hi, gap) when the desktop was in use within [lo, hi):
                           dict(covered=(first, last), sessions=[(s, e)]) with
                           sessions joined across breaks up to `gap`, or None
                           without data
      notes()              dated free-text notes: start, end (dates), time
                           ("HH:MM" or None), text
      collect(frm, to)     refresh the raw snapshot for a date range (CLI:
                           python -m horae collect NAME FROM TO)
    """

    def __init__(self, name, **opts):
        self.name = name
        self.opts = opts

    def raw(self, *parts):
        return data_dir("raw", self.name, *parts)

    def evidence(self, projects):
        return []

    def describe(self, events):
        return {}

    def meetings(self):
        return []

    def calls(self):
        return []

    def presence(self, lo, hi, gap):
        return None

    def notes(self):
        return []

    def collect(self, frm, to):
        raise NotImplementedError(f"source '{self.name}' has nothing to collect")


TYPES = {
    "claude": "horae.sources.claude:ClaudeCode",
    "github": "horae.sources.github:GitHub",
    "gcal": "horae.sources.gcal:GoogleCalendar",
    "zoom": "horae.sources.zoom:ZoomExport",
    "activitywatch": "horae.sources.activitywatch:ActivityWatch",
    "notes": "horae.sources.notes:Notes",
}


def instantiate(spec, *args, **kw):
    mod, cls = spec.split(":")
    return getattr(importlib.import_module(mod), cls)(*args, **kw)


def load():
    """The configured sources, in configuration order."""
    out = []
    for name, opts in settings().get("sources", {}).items():
        opts = dict(opts)
        typ = opts.pop("type", name)
        out.append(instantiate(TYPES.get(typ, typ), name, **opts))
    return out
