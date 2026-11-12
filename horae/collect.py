"""Ingestion runs: refresh the data of sources (and the backend's booking
history), from the CLI (python -m horae collect), the web app's Refresh
button or a scheduled job.

Without dates, each target is collected from its cursor (where its last run
ended, minus a little overlap; deduplication makes that safe) to today.
Sources that only read local files (notes, Zoom exports, folders) have
nothing to collect: they are read whenever the timeline is built.
"""

from datetime import date

from . import backends, sources


def targets():
    out = {s.name: s for s in sources.load()}
    out["backend"] = backends.load()
    return out


def run(name="all", frm=None, to=None, progress=lambda name, done, total: None):
    """Collect `name` (a source, "backend" or "all"). Returns one dict per
    target: name, state ("done", "skipped": nothing to collect, "error"),
    range or error. With "all", a failing target doesn't stop the others."""
    ts = targets()
    if name != "all" and name not in ts:
        raise KeyError(f"unknown source '{name}'; configured: {', '.join(ts)}")
    names = list(ts) if name == "all" else [name]
    out = []
    for i, n in enumerate(names):
        progress(n, i, len(names))
        a = frm or sources.since(n).isoformat()
        b = to or date.today().isoformat()
        try:
            ts[n].collect(a, b)
            if not isinstance(ts[n], sources.Source):
                sources.save_cursor(n, b)
            out.append(dict(name=n, state="done", range=[a, b]))
        except NotImplementedError as e:
            out.append(dict(name=n, state="skipped", reason=str(e)))
        except Exception as e:  # report and go on with the others
            out.append(dict(name=n, state="error", error=f"{type(e).__name__}: {e}"))
    progress(None, len(names), len(names))
    return out
