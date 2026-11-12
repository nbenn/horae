"""Storage: everything horae keeps goes through a Store. No other module builds
paths under data/.

A store holds two kinds of things:

  documents  JSON objects by kind and key: drafts/<monday>,
             feedback/<monday>, suggestions/<monday>, records/cursors.
             Every stored version has a revision (an opaque string); a write
             can require the revision the caller read (optimistic
             concurrency: it fails with Conflict if someone else wrote in
             between). Earlier versions of drafts are kept.
  blobs      bytes by namespace and name: native source snapshots
             ("raw/<source>"), collected records ("records/<source>"), the
             notes file ("", "notes.md").

The draft format (schema version, migrations, invariants) is horae.drafts'
business; a store only keeps what it is given.

Configured under `[storage]` in horae.toml with a `type`: a built-in name
from TYPES, a name registered by an installed package under the entry point
group "horae.storage", or "package.module:Class"; other keys are passed to
the class.
"""

import fnmatch
import gzip
import threading

from ..config import settings
from ..sources import lookup


class Conflict(RuntimeError):
    """The stored document changed since the caller read it."""


ANY = object()  # put(..., expect=ANY): write whatever is stored


class Store:
    """Base class of a store. Implement the primitives:

    Documents (`kind` and `key` are plain names; `rev` an opaque string)
      get_doc(kind, key, rev=None) -> (doc, rev), (None, None) if missing;
                          with `rev`, that earlier version
      put_doc(kind, key, doc, expect=ANY) -> new rev. `expect` is the rev the
                          caller read (None: must not exist yet); Conflict if
                          the stored one differs. Kinds in `history` keep
                          their earlier versions (at most `keep`).
      delete_doc(kind, key)          with its earlier versions
      doc_keys(kind) -> sorted keys
      doc_revisions(kind, key) -> [dict(rev, saved)], newest (current) first
    Blobs (`ns` a namespace like "raw/github"; "" for top-level files)
      blob_names(ns, pattern="*") -> names matching a glob, oldest write first
      read_blob(ns, name) -> bytes or None
      write_blob(ns, name, data)
      delete_blob(ns, name)

    The week methods below (read, write, list_weeks, ...) are built on them.
    """

    history = ("drafts",)

    def __init__(self, keep=50, **opts):
        self.keep = keep
        self.opts = opts

    # --- primitives -----------------------------------------------------------

    def get_doc(self, kind, key, rev=None):
        raise NotImplementedError

    def put_doc(self, kind, key, doc, expect=ANY):
        raise NotImplementedError

    def delete_doc(self, kind, key):
        raise NotImplementedError

    def doc_keys(self, kind):
        raise NotImplementedError

    def doc_revisions(self, kind, key):
        raise NotImplementedError

    def blob_names(self, ns, pattern="*"):
        raise NotImplementedError

    def read_blob(self, ns, name):
        raise NotImplementedError

    def write_blob(self, ns, name, data):
        raise NotImplementedError

    def delete_blob(self, ns, name):
        raise NotImplementedError

    # --- weeks ----------------------------------------------------------------

    def read(self, monday, rev=None):
        """A week's draft with its revision as "rev", or None."""
        d, r = self.get_doc("drafts", str(monday), rev)
        return None if d is None else dict(d, rev=r)

    def write(self, monday, draft):
        """Store a draft; fails with Conflict unless its "rev" (None or
        missing for a new one) is the stored revision. Returns the new rev."""
        body = {k: v for k, v in draft.items() if k != "rev"}
        return self.put_doc("drafts", str(monday), body, expect=draft.get("rev"))

    def list_weeks(self):
        return self.doc_keys("drafts")

    def versions(self, monday):
        return self.doc_revisions("drafts", str(monday))

    def delete(self, monday):
        self.delete_doc("drafts", str(monday))

    def write_feedback(self, monday, record):
        self.put_doc("feedback", str(monday), record)


class Blobs:
    """The blobs of one namespace, with text helpers: names ending in .gz are
    compressed on write and decompressed by `text`."""

    def __init__(self, ns, store=None):
        self.ns = ns
        self._store = store

    @property
    def store(self):
        return self._store or load()

    def names(self, pattern="*"):
        return self.store.blob_names(self.ns, pattern)

    def read(self, name):
        return self.store.read_blob(self.ns, name)

    def text(self, name, encoding="utf-8"):
        data = self.read(name)
        if data is None:
            return None
        if name.endswith(".gz"):
            data = gzip.decompress(data)
        return data.decode(encoding)

    def lines(self, pattern):
        """(name, line) of all blobs matching `pattern`, in name order."""
        for name in sorted(self.names(pattern)):
            for line in self.text(name).splitlines():
                yield name, line

    def write(self, name, data):
        """Store `data`: str is encoded (and gzipped for .gz names), bytes
        are stored as they are."""
        if isinstance(data, str):
            data = data.encode()
            if name.endswith(".gz"):
                data = gzip.compress(data)
        self.store.write_blob(self.ns, name, data)
        return f"{self.ns}/{name}" if self.ns else name

    def delete(self, name):
        self.store.delete_blob(self.ns, name)


def matching(names, pattern):
    return [n for n in names if fnmatch.fnmatchcase(n, pattern)]


TYPES = {"json": "horae.storage.jsonfiles:JsonFiles",
         "sqlite": "horae.storage.sqlite:SQLite",
         "postgres": "horae.storage.postgres:Postgres"}
ENTRY_POINTS = "horae.storage"


def make(**opts):
    """A store from its options, `type` included."""
    typ = opts.pop("type", "json")
    return lookup(typ, TYPES, ENTRY_POINTS, "storage")(**opts)


_active = None
_init = threading.Lock()


def load():
    """The configured store (one per process)."""
    global _active
    with _init:
        if _active is None:
            _active = make(**settings().get("storage", {"type": "json"}))
        return _active


def use(store):
    """Make `store` the one load() returns (tests, tools)."""
    global _active
    with _init:
        _active = store
