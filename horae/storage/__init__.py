"""Draft storage: one draft per week, plus feedback records on submission.

Configured under `[storage]` in horae.toml with a `type` (a built-in name from
TYPES, or "package.module:Class"). The rules a draft must satisfy are checked
above this layer (horae.drafts), whatever the backend.
"""

from functools import cache

from ..config import settings
from ..sources import instantiate


class Store:
    """Base class of a draft store. Weeks are keyed by their Monday (ISO).

      read(monday) -> dict or None
      write(monday, draft)
      write_feedback(monday, record)   suggested vs. submitted blocks
    """

    def __init__(self, **opts):
        self.opts = opts

    def read(self, monday):
        raise NotImplementedError

    def write(self, monday, draft):
        raise NotImplementedError

    def write_feedback(self, monday, record):
        raise NotImplementedError


TYPES = {"json": "horae.storage.jsonfiles:JsonFiles"}


@cache
def load():
    opts = dict(settings().get("storage", {"type": "json"}))
    typ = opts.pop("type", "json")
    return instantiate(TYPES.get(typ, typ), **opts)
