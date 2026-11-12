"""PostgreSQL (needs `pip install 'horae[postgres]'`, i.e. psycopg 3): the same
tables as the SQLite store, in a schema of their own, so one database can
hold several horae stores. Documents are `jsonb`, so drafts can be queried
with SQL; blobs are `bytea`. Revisions and the blob write order come from
sequences. A write takes a transaction-level advisory lock on its document,
so concurrent writers (processes, devices) queue up and a stale one gets
Conflict.

Options:
  dsn         libpq connection string or URL without a password (the password
              from ~/.pgpass or PGPASSWORD), e.g. "host=db.example dbname=horae"
  dsn_secret  instead: name of the secret holding the full connection string
  schema      the schema holding the tables (default "horae"; created if
              missing)
  keep        earlier versions kept per draft (default 50)
"""

import contextlib
import re
import threading

from . import ANY, Conflict, Store, matching

TABLES = """
create schema if not exists {s};
create table if not exists {s}.docs (
  kind text, key text, rev bigint not null, saved timestamptz not null default now(),
  body jsonb not null, primary key (kind, key));
create table if not exists {s}.history (
  kind text, key text, rev bigint, saved timestamptz not null, body jsonb not null,
  primary key (kind, key, rev));
create table if not exists {s}.blobs (
  ns text, name text, seq bigint not null, body bytea not null, primary key (ns, name));
create sequence if not exists {s}.rev_seq;
create sequence if not exists {s}.blob_seq;
"""


class Postgres(Store):
    def __init__(self, dsn=None, dsn_secret=None, schema="horae", **opts):
        super().__init__(**opts)
        try:
            import psycopg
            from psycopg.types.json import Jsonb
        except ImportError:
            raise RuntimeError("the postgres store needs psycopg: pip install 'horae[postgres]'") from None
        self._pg, self._jsonb = psycopg, Jsonb
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
            raise ValueError(f"postgres store: schema must be a plain lowercase name, not {schema!r}")
        self.schema = schema
        if dsn_secret:
            from ..secrets import require
            self._dsn = lambda: require(dsn_secret)
        elif dsn is not None:
            self._dsn = lambda: dsn
        else:
            raise ValueError("postgres store: set `dsn` or `dsn_secret`")
        self._local = threading.local()
        with self._tx() as cur:
            cur.execute("select pg_advisory_xact_lock(hashtextextended('horae-schema', 0))")
            cur.execute(TABLES.format(s=schema))

    @contextlib.contextmanager
    def _tx(self):
        """A cursor in a transaction on this thread's connection (a new one if
        there is none or it broke)."""
        c = getattr(self._local, "conn", None)
        if c is None or c.closed or c.broken:
            c = self._local.conn = self._pg.connect(self._dsn(), autocommit=True)
        with c.transaction(), c.cursor() as cur:
            yield cur

    def _t(self, table):
        return f"{self.schema}.{table}"

    # --- documents ------------------------------------------------------------

    def get_doc(self, kind, key, rev=None):
        with self._tx() as cur:
            row = cur.execute(f"select body, rev from {self._t('docs')} where kind = %s and key = %s",
                              (kind, key)).fetchone()
            if rev is not None and (row is None or str(row[1]) != str(rev)):
                if not str(rev).isdigit():
                    return None, None
                row = cur.execute(f"select body, rev from {self._t('history')} where kind = %s "
                                  "and key = %s and rev = %s", (kind, key, int(rev))).fetchone()
        return (row[0], str(row[1])) if row else (None, None)

    def put_doc(self, kind, key, doc, expect=ANY):
        body = self._jsonb(doc)
        with self._tx() as cur:
            cur.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"{self.schema}/{kind}/{key}",))
            old = cur.execute(f"select rev, body = %s from {self._t('docs')} "
                              "where kind = %s and key = %s", (body, kind, key)).fetchone()
            cur_rev = str(old[0]) if old else None
            if expect is not ANY and (None if expect is None else str(expect)) != cur_rev:
                raise Conflict(f"{kind}/{key} was changed elsewhere (revision {cur_rev}, "
                               f"expected {expect})")
            if old and old[1]:
                return cur_rev  # unchanged
            if old and kind in self.history:
                cur.execute(f"insert into {self._t('history')} select kind, key, rev, saved, body "
                            f"from {self._t('docs')} where kind = %s and key = %s "
                            "on conflict do nothing", (kind, key))
                cur.execute(f"delete from {self._t('history')} where kind = %s and key = %s "
                            f"and rev not in (select rev from {self._t('history')} where kind = %s "
                            "and key = %s order by rev desc limit %s)",
                            (kind, key, kind, key, self.keep))
            rev = cur.execute(f"select nextval('{self.schema}.rev_seq')").fetchone()[0]
            cur.execute(f"insert into {self._t('docs')} (kind, key, rev, body) values (%s, %s, %s, %s) "
                        "on conflict (kind, key) do update set rev = excluded.rev, "
                        "saved = now(), body = excluded.body", (kind, key, rev, body))
        return str(rev)

    def delete_doc(self, kind, key):
        with self._tx() as cur:
            for t in ("docs", "history"):
                cur.execute(f"delete from {self._t(t)} where kind = %s and key = %s", (kind, key))

    def doc_keys(self, kind):
        with self._tx() as cur:
            return [r[0] for r in cur.execute(
                f"select key from {self._t('docs')} where kind = %s order by key", (kind,))]

    def doc_revisions(self, kind, key):
        with self._tx() as cur:
            rows = cur.execute(
                f"select rev, saved from {self._t('docs')} where kind = %s and key = %s union all "
                f"select rev, saved from {self._t('history')} where kind = %s and key = %s "
                "order by rev desc", (kind, key, kind, key)).fetchall()
        return [dict(rev=str(r), saved=s.isoformat(timespec="seconds")) for r, s in rows]

    # --- blobs ----------------------------------------------------------------

    def blob_names(self, ns, pattern="*"):
        with self._tx() as cur:
            names = [r[0] for r in cur.execute(
                f"select name from {self._t('blobs')} where ns = %s order by seq", (ns,))]
        return matching(names, pattern)

    def read_blob(self, ns, name):
        with self._tx() as cur:
            row = cur.execute(f"select body from {self._t('blobs')} where ns = %s and name = %s",
                              (ns, name)).fetchone()
        return bytes(row[0]) if row else None

    def write_blob(self, ns, name, data):
        with self._tx() as cur:
            cur.execute(f"insert into {self._t('blobs')} values (%s, %s, "
                        f"nextval('{self.schema}.blob_seq'), %s) on conflict (ns, name) do update "
                        "set seq = excluded.seq, body = excluded.body", (ns, name, data))

    def delete_blob(self, ns, name):
        with self._tx() as cur:
            cur.execute(f"delete from {self._t('blobs')} where ns = %s and name = %s", (ns, name))

    def drop(self):
        """Remove the schema with everything in it (tests)."""
        with self._tx() as cur:
            cur.execute(f"drop schema {self.schema} cascade")
