"""Billing backends: where time entries end up, and where the project/task
structure and booking history come from.

Configured under `[backend]` in horae.toml with a `type` (a built-in name
from TYPES, or "package.module:Class") plus its own options.
"""

from functools import cache, cached_property

from ..config import settings
from ..sources import instantiate


class Backend:
    """Base class of a billing backend.

    Projects are "lists" (the unit billed to a client), each with tasks.

    Reading:
      history()            past entries from the last collected snapshot:
                           dicts with start, end (aware datetimes), task_id,
                           task, list_id, list_name
      existing(lo, hi)     entries already booked in [lo, hi), live: id, start,
                           end (ISO), task, list
      tasks(list_id)       tasks to choose from: id, name, recent (booked lately)
      resolve(kind, ref)   a "task" or "list" from a pasted id or URL
    Writing (only on the user's sign-off):
      create_task(list_id, name) -> task id
      create_entry(start, end, task_id) -> entry id   (ISO times)
    Snapshot:
      collect(frm, to)     refresh the history snapshot
    """

    name = "backend"

    def __init__(self, **opts):
        self.opts = opts

    @cached_property
    def raw(self):
        """Snapshots of this backend (horae.storage.Blobs)."""
        from ..storage import Blobs
        return Blobs(f"raw/{self.name}")

    def history(self):
        return []

    def existing(self, lo, hi):
        return []

    def tasks(self, list_id):
        return []

    def resolve(self, kind, ref):
        raise NotImplementedError

    def create_task(self, list_id, name):
        raise NotImplementedError

    def create_entry(self, start, end, task_id):
        raise NotImplementedError

    def collect(self, frm, to):
        raise NotImplementedError


TYPES = {"clickup": "horae.backends.clickup:ClickUp"}


@cache
def load():
    opts = dict(settings()["backend"])
    typ = opts.pop("type")
    return instantiate(TYPES.get(typ, typ), **opts)
