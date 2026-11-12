"""One SQLite database file (stdlib sqlite3, WAL mode): documents, earlier
versions of drafts and blobs in three tables. Revisions come from a counter,
so they never repeat, also after a document was deleted. Safe for several
processes on one machine; not for a network share.

Options:
  path  the database file (default: horae.sqlite in the data directory)
  keep  earlier versions kept per draft (default 50)
"""

import contextlib
import json
import os
import sqlite3
from datetime import UTC, datetime

from ..config import data_dir
from . import ANY, Conflict, Store, matching

SCHEMA = """
create table if not exists docs (
  kind text, key text, rev integer, saved text, body text, primary key (kind, key));
create table if not exists history (
  kind text, key text, rev integer, saved text, body text, primary key (kind, key, rev));
create table if not exists blobs (
  ns text, name text, seq integer, body blob, primary key (ns, name));
create table if not exists counters (name text primary key, value integer);
"""


def _now():
    return datetime.now(UTC).isoformat(timespec="seconds")


class SQLite(Store):
    def __init__(self, path=None, **opts):
        super().__init__(**opts)
        self.path = path or data_dir("horae.sqlite")
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with self._db() as db:
            db.execute("pragma journal_mode=wal")
            db.executescript(SCHEMA)

    @contextlib.contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            if write:
                db.execute("begin immediate")  # writers queue up here
            yield db
            if write:
                db.execute("commit")
        except BaseException:
            if write and db.in_transaction:
                db.execute("rollback")
            raise
        finally:
            db.close()

    def _next(self, db, name):
        db.execute("insert into counters values (?, 1) on conflict (name) "
                   "do update set value = value + 1", (name,))
        return db.execute("select value from counters where name = ?", (name,)).fetchone()[0]

    # --- documents ------------------------------------------------------------

    def get_doc(self, kind, key, rev=None):
        with self._db() as db:
            row = db.execute("select body, rev from docs where kind = ? and key = ?",
                             (kind, key)).fetchone()
            if rev is not None and (row is None or str(row[1]) != str(rev)):
                if not str(rev).isdigit():
                    return None, None
                row = db.execute("select body, rev from history where kind = ? and key = ? "
                                 "and rev = ?", (kind, key, int(rev))).fetchone()
        return (json.loads(row[0]), str(row[1])) if row else (None, None)

    def put_doc(self, kind, key, doc, expect=ANY):
        body = json.dumps(doc, ensure_ascii=False)
        with self._db(write=True) as db:
            old = db.execute("select body, rev, saved from docs where kind = ? and key = ?",
                             (kind, key)).fetchone()
            cur = str(old[1]) if old else None
            if expect is not ANY and (None if expect is None else str(expect)) != cur:
                raise Conflict(f"{kind}/{key} was changed elsewhere (revision {cur}, "
                               f"expected {expect})")
            if old and old[0] == body:
                return cur
            if old and kind in self.history:
                db.execute("insert or replace into history values (?, ?, ?, ?, ?)",
                           (kind, key, old[1], old[2], old[0]))
                db.execute("delete from history where kind = ? and key = ? and rev not in "
                           "(select rev from history where kind = ? and key = ? "
                           "order by rev desc limit ?)", (kind, key, kind, key, self.keep))
            rev = self._next(db, "rev")
            db.execute("insert or replace into docs values (?, ?, ?, ?, ?)",
                       (kind, key, rev, _now(), body))
        return str(rev)

    def delete_doc(self, kind, key):
        with self._db(write=True) as db:
            db.execute("delete from docs where kind = ? and key = ?", (kind, key))
            db.execute("delete from history where kind = ? and key = ?", (kind, key))

    def doc_keys(self, kind):
        with self._db() as db:
            return [r[0] for r in db.execute(
                "select key from docs where kind = ? order by key", (kind,))]

    def doc_revisions(self, kind, key):
        with self._db() as db:
            rows = db.execute(
                "select rev, saved from docs where kind = ? and key = ? union all "
                "select rev, saved from history where kind = ? and key = ? order by rev desc",
                (kind, key, kind, key)).fetchall()
        return [dict(rev=str(r), saved=s) for r, s in rows]

    # --- blobs ----------------------------------------------------------------

    def blob_names(self, ns, pattern="*"):
        with self._db() as db:
            names = [r[0] for r in db.execute(
                "select name from blobs where ns = ? order by seq", (ns,))]
        return matching(names, pattern)

    def read_blob(self, ns, name):
        with self._db() as db:
            row = db.execute("select body from blobs where ns = ? and name = ?",
                             (ns, name)).fetchone()
        return bytes(row[0]) if row else None

    def write_blob(self, ns, name, data):
        with self._db(write=True) as db:
            db.execute("insert or replace into blobs values (?, ?, ?, ?)",
                       (ns, name, self._next(db, "blob"), sqlite3.Binary(data)))

    def delete_blob(self, ns, name):
        with self._db(write=True) as db:
            db.execute("delete from blobs where ns = ? and name = ?", (ns, name))
