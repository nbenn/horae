"""Plain files under the data directory, readable and editable by hand.

  <kind>/<key>.json                documents (drafts/2026-03-02.json, ...)
  <kind>/.history/<key>/<rev>.json earlier versions of drafts
  <ns>/<name>                      blobs (raw/github/..., notes.md)

The revision of a document is a hash of its file, so files written by hand or
by an older version have one too. Writes are atomic (temp file + rename) and
serialized across processes by a lock file (.lock), so two server processes
on the same folder don't overwrite each other's changes unnoticed.

Options:
  path  the folder (default: `data_dir` of the config, "data")
  keep  earlier versions kept per draft (default 50)
"""

import contextlib
import hashlib
import json
import os
import threading
from datetime import UTC, datetime

from ..config import data_dir
from . import ANY, Conflict, Store, matching

try:
    import fcntl
except ImportError:  # Windows: only serialized within the process
    fcntl = None


def rev_of(data):
    return hashlib.sha256(data).hexdigest()[:16]


def _read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _mtime(path):
    return datetime.fromtimestamp(os.path.getmtime(path), UTC).isoformat(timespec="seconds")


class JsonFiles(Store):
    def __init__(self, path=None, **opts):
        super().__init__(**opts)
        self.root = path or data_dir()
        self._thread_lock = threading.Lock()

    @contextlib.contextmanager
    def _lock(self):
        with self._thread_lock:
            if fcntl is None:
                yield
                return
            os.makedirs(self.root, exist_ok=True)
            with open(os.path.join(self.root, ".lock"), "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(f, fcntl.LOCK_UN)

    def _doc(self, kind, key):
        return os.path.join(self.root, kind, f"{key}.json")

    def _hist(self, kind, key, *parts):
        return os.path.join(self.root, kind, ".history", key, *parts)

    # --- documents ------------------------------------------------------------

    def get_doc(self, kind, key, rev=None):
        data = _read(self._doc(kind, key))
        if rev is not None and (data is None or rev_of(data) != rev):
            data = _read(self._hist(kind, key, f"{rev}.json"))
        if data is None:
            return None, None
        return json.loads(data), rev_of(data)

    def put_doc(self, kind, key, doc, expect=ANY):
        data = json.dumps(doc, indent=1, ensure_ascii=False).encode()
        p = self._doc(kind, key)
        with self._lock():
            old = _read(p)
            cur = rev_of(old) if old is not None else None
            if expect is not ANY and expect != cur:
                raise Conflict(f"{kind}/{key} was changed elsewhere (revision {cur}, "
                               f"expected {expect})")
            if old is not None and kind in self.history and old != data:
                _write(self._hist(kind, key, f"{cur}.json"), old)
                self._prune(kind, key)
            _write(p, data)
        return rev_of(data)

    def _prune(self, kind, key):
        d = self._hist(kind, key)
        fs = sorted((os.path.join(d, f) for f in os.listdir(d)), key=os.path.getmtime)
        for f in fs[:max(0, len(fs) - self.keep)]:
            os.remove(f)

    def delete_doc(self, kind, key):
        with self._lock():
            with contextlib.suppress(FileNotFoundError):
                os.remove(self._doc(kind, key))
            d = self._hist(kind, key)
            if os.path.isdir(d):
                for f in os.listdir(d):
                    os.remove(os.path.join(d, f))
                os.rmdir(d)

    def doc_keys(self, kind):
        d = os.path.join(self.root, kind)
        if not os.path.isdir(d):
            return []
        return sorted(f[:-5] for f in os.listdir(d)
                      if f.endswith(".json") and os.path.isfile(os.path.join(d, f)))

    def doc_revisions(self, kind, key):
        p = self._doc(kind, key)
        out = []
        if os.path.exists(p):
            out.append(dict(rev=rev_of(_read(p)), saved=_mtime(p)))
        d = self._hist(kind, key)
        if os.path.isdir(d):
            fs = sorted((os.path.join(d, f) for f in os.listdir(d)),
                        key=os.path.getmtime, reverse=True)
            out += [dict(rev=os.path.basename(f)[:-5], saved=_mtime(f)) for f in fs]
        return out

    # --- blobs ----------------------------------------------------------------

    def _blob(self, ns, name):
        return os.path.join(self.root, ns, name)

    def blob_names(self, ns, pattern="*"):
        d = os.path.join(self.root, ns)
        if not os.path.isdir(d):
            return []
        fs = [f for f in os.listdir(d) if not f.startswith(".") and not f.endswith(".tmp")
              and os.path.isfile(os.path.join(d, f))]
        fs = matching(fs, pattern)
        return sorted(fs, key=lambda f: (os.path.getmtime(os.path.join(d, f)), f))

    def read_blob(self, ns, name):
        return _read(self._blob(ns, name))

    def write_blob(self, ns, name, data):
        _write(self._blob(ns, name), data)

    def delete_blob(self, ns, name):
        with contextlib.suppress(FileNotFoundError):
            os.remove(self._blob(ns, name))
