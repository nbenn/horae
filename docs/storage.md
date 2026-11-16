# Storage

Everything horae keeps goes through **one store**: raw data from the sources,
collected records, the booking history, suggestions, week drafts and
feedback. The rest of horae never builds a file path under `data/` (a test
checks this). That way the same code runs on plain files, a SQLite file or
a PostgreSQL server, and the concurrency and versioning rules below hold
whichever store you use.

```toml
[storage]
type = "json"        # "json" | "sqlite" | "postgres", a name registered under
                     # the entry point group "horae.storage", or "package.module:Class"
```

| | `json` (default) | `sqlite` | `postgres` |
|---|---|---|---|
| where | files under `data/` | one file, `data/horae.sqlite` | a schema in a PostgreSQL database |
| options | `path`, `keep` | `path`, `keep` | `dsn` or `dsn_secret`, `schema`, `keep` |
| edit by hand | yes, files are plain JSON / Markdown | no | no (but documents are `jsonb`, so you can query them with SQL) |
| several processes, one machine | yes (lock file) | yes (WAL, transactions) | yes |
| several devices | via a synced folder, with care | no (no network shares) | yes |
| extra dependency | none | none (stdlib) | `pip install 'horae[postgres]'` |

## What is stored, and who writes it

The store holds two kinds of things. **Documents** are JSON objects, named by
a *kind* and a *key*. Each stored version has a *revision*. **Blobs** are
bytes, named by a *namespace* and a *name*: snapshots exactly as a source
fetched them, record files, the notes file.

```mermaid
flowchart TB
  APIs["sources: GitHub, calendar, agents,<br/>ActivityWatch, commands"]
  TT["time tracker (ClickUp)"]
  You(["you"])

  APIs -- "collect: fetch()" --> RAW
  APIs -- "collect: fetch() returns records" --> REC
  TT -- "collect backend" --> HIST
  You -- "edit" --> NOTES

  subgraph blobs["blobs in the store (bytes)"]
    RAW["raw/&lt;source&gt;/…<br/>native snapshots"]
    REC["records/&lt;source&gt;/…<br/>collected records"]
    NOTES["notes.md"]
    HIST["raw/clickup/entries.json<br/>booking history"]
  end

  RAW & REC & NOTES -- "convert, harmonize" --> TL["timeline<br/>(in memory, never stored)"]
  TL --> SP["suggestion pass"]
  HIST -- "past bookings" --> SP

  subgraph docs["documents in the store (JSON, with revisions)"]
    SUG["suggestions/&lt;monday&gt;"]
    DRAFT["drafts/&lt;monday&gt;<br/>+ earlier versions"]
    FB["feedback/&lt;monday&gt;"]
    CUR["records/cursors"]
    LOC["locations/&lt;source&gt;"]
  end

  SP -- "horae suggest" --> SUG
  SP -- "first open, Regenerate" --> DRAFT
  App["web app, AI, Tidy"] <-- "read, write with rev" --> DRAFT
  DRAFT -- "sign-off (entries go to the time tracker)" --> FB
```

The timeline is never stored: it is rebuilt from the blobs whenever it's
needed, so an improved converter applies to old data without collecting it
again. Each collect run also moves that source's cursor in `records/cursors`;
sources reading files from [locations](plugins.md#files-from-locations) also
remember which files they have read, in `locations/<source>`.

| item | kind / key or namespace / name | JSON store file |
|---|---|---|
| week draft | document `drafts` / `2026-03-02` | `data/drafts/2026-03-02.json` |
| its earlier versions | (history of the above) | `data/drafts/.history/2026-03-02/<rev>.json` |
| feedback on sign-off | document `feedback` / `<monday>` | `data/feedback/<monday>.json` |
| suggestion pass output | document `suggestions` / `<monday>` | `data/suggestions/<monday>.json` |
| collection cursors | document `records` / `cursors` | `data/records/cursors.json` |
| files read per location | document `locations` / `<source>` | `data/locations/<source>.json` |
| native snapshots | blobs `raw/<source>` / any name | `data/raw/<source>/<name>` |
| booking history | blob `raw/clickup` / `entries.json` | `data/raw/clickup/entries.json` |
| collected records | blobs `records/<source>` / `<from>_<to>.jsonl.gz` | `data/records/<source>/…` |
| notes | blob `""` / `notes.md` | `data/notes.md` |

Blob names ending in `.gz` are gzip-compressed. Sources read and write them
through `self.raw` (see [Writing a plugin](plugins.md)), which compresses and
decompresses for them.

## The documents

A **draft** is a week: the current blocks, what the passes suggested, and
per-day metadata. **Feedback** is written on sign-off and keeps the
suggestion next to what you submitted, so rules can be derived from your
edits later. **Cursors** record how far each source has been collected.

```mermaid
classDiagram
  direction LR
  class Draft {
    monday: date
    schema: int
    blocks: Block[]
    days: Day[]
    suggested: Block[]
    suggested_ai: Block[]
    locked_days: date[]
    created, updated, submitted: datetime
    ai_summary: str
  }
  class Block {
    id: str
    start, end: datetime
    kind: "work" | "meeting"
    list_id: str
    task_id: str
    task, title, why: str
    repos: str[]
    entry_id: str  (set once submitted)
    task_source: "user" | "ai" | null
  }
  class Day {
    date: date
    off: str
    flags: str[]
    activity: [start, end][]
  }
  class Feedback {
    monday: date
    submitted: datetime
    suggested, suggested_ai, final: Block[]
  }
  class Cursors {
    &lt;source&gt;: through, at
  }
  Draft "1" *-- "many" Block : blocks, suggested, suggested_ai
  Draft "1" *-- "7" Day
  Feedback ..> Draft : snapshot at sign-off
```

A block with an `entry_id`, or a block on a locked day, is **frozen**: no edit,
pass or restore changes it. The store doesn't enforce this; `horae.drafts`
does, on every write, along with the rule that blocks never overlap. Every
read and write of a draft goes through `horae.drafts`, whatever the store.

### Schema versions and migrations

Drafts carry `schema`. When a draft is read, `horae.drafts` brings it up to
date, repairs it if it breaks an invariant, and stores the result as a new
revision (the old one stays in the history):

```mermaid
flowchart LR
  A["store.read(monday)"] --> B{"schema &lt; SCHEMA?"}
  B -- yes --> C["apply MIGRATIONS[v], v+1, …"]
  B -- no --> D
  C --> D{"overlaps or<br/>broken blocks?"}
  D -- yes --> E["resolve_overlaps,<br/>flag 'repaired: …'"]
  D -- no --> F{"changed?"}
  E --> F
  F -- yes --> G["save: new revision"]
  F -- no --> H["return draft"]
  G --> H
  B -- "schema &gt; SCHEMA" --> X["refuse: update horae"]
```

| version | change |
|---|---|
| 1 | (no `schema` field) |
| 2 | a submitted block's `clickup_id` is now `entry_id` |

A format change bumps `drafts.SCHEMA` and adds a function to
`drafts.MIGRATIONS`. Stored records (the `records/` blobs) have their own
version and migrations in `horae.ingest`, described in
[Ingest pipeline](ingest.md).

## Revisions and conflicts

Every write of a document creates a revision. A draft is only written if it
is based on the **revision that is stored right now**; otherwise the write
fails with `storage.Conflict`. This is optimistic concurrency: nobody holds
a lock while editing, and a stale write is refused, not merged. Two server
processes, or the app open on a laptop and a desktop sharing a Postgres
store, can't silently overwrite each other.

The app sends the revision it last saw with every edit. Saves from one window
are chained, so each one is based on the one before:

```mermaid
sequenceDiagram
  participant L as Laptop (app)
  participant S as horae server
  participant DB as Store
  participant D as Desktop (app)
  L->>S: GET week
  S->>DB: get drafts/2026-03-02
  DB-->>S: draft, rev 41
  S-->>L: draft (rev 41)
  D->>S: GET week
  S-->>D: draft (rev 41)
  L->>S: PUT blocks, rev 41
  S->>DB: put, expect 41
  DB-->>S: ok, rev 42 (41 kept in history)
  S-->>L: draft (rev 42)
  D->>S: PUT blocks, rev 41
  S->>DB: put, expect 41
  DB-->>S: Conflict (stored is 42)
  S-->>D: 409 changed elsewhere
  D->>S: GET week
  S-->>D: draft (rev 42)
  Note over D: shows the current version, the stale edit is dropped
```

How each store makes "check the revision, then write" atomic:

- **json**: an exclusive `flock` on `data/.lock` around the check and an
  atomic rename. The revision is a hash of the file's bytes, so a file you
  edited by hand gets a new revision too.
- **sqlite**: `BEGIN IMMEDIATE`, so writers queue up. Revisions come from a
  counter and are never reused.
- **postgres**: a transaction-level advisory lock on the document, then the
  check and the upsert. Revisions come from a sequence.

The server-side steps (AI, Tidy, lock, submit) read and write within one
process lock, so they never conflict with themselves. The AI step reads the
draft again after the model answers, so edits made meanwhile are kept.

### Earlier versions

The previous versions of each week's draft are kept (`keep`, default 50).
Other documents keep only their current version.

```sh
python -m horae drafts                         # stored weeks
python -m horae drafts 2026-03-02              # its versions, newest (current) first
python -m horae drafts 2026-03-02 --restore REV
python -m horae drafts 2026-03-02 --delete     # created anew when next opened
```

Restoring writes the old version as a new revision. Blocks that are frozen
now (submitted, or on a locked day) stay as they are, so a restore can never
undo a submission.

## The SQL stores

SQLite and PostgreSQL use the same three tables. In PostgreSQL they live in
their own schema (`schema`, default `horae`), so one database can hold
several stores, and documents are `jsonb`, so you can query them:

```mermaid
erDiagram
  docs {
    text kind PK
    text key PK
    bigint rev "from a counter or sequence"
    timestamp saved
    json body "jsonb in PostgreSQL"
  }
  history {
    text kind PK
    text key PK
    bigint rev PK
    timestamp saved
    json body
  }
  blobs {
    text ns PK
    text name PK
    bigint seq "write order"
    bytes body "bytea / blob"
  }
  docs ||--o{ history : "earlier versions (drafts only, at most keep)"
```

```sql
-- hours per project in the current drafts (PostgreSQL)
select b->>'list_id' as list,
       sum(extract(epoch from (b->>'end')::timestamptz - (b->>'start')::timestamptz)) / 3600 as hours
from horae.docs, jsonb_array_elements(body->'blocks') as b
where kind = 'drafts'
group by 1 order by 2 desc;
```

PostgreSQL connection settings:

```toml
[storage]
type = "postgres"
dsn = "host=db.example dbname=horae user=me"   # password from ~/.pgpass or PGPASSWORD
# dsn_secret = "horae-postgres"   # or the whole connection string from the secrets provider
# schema = "horae"
```

Keep the password out of `horae.toml`: use `~/.pgpass`, `PGPASSWORD`, or
`dsn_secret`, which reads the connection string from the configured secrets
provider (Keychain, a secret manager's CLI or an environment variable).

## Notes

With the JSON store, notes are `data/notes.md`, as before. With a SQL store,
notes live in the database. To keep editing them in your editor, give the
notes source a file of its own:

```toml
[sources.notes]
type = "notes"
path = "~/horae-notes.md"
```

## Writing a store

Subclass `horae.storage.Store` and implement its primitives. Everything else
(weeks, versions, the text and gzip helpers sources use) is built on them:

```mermaid
classDiagram
  class Store {
    +get_doc(kind, key, rev=None) (doc, rev)
    +put_doc(kind, key, doc, expect=ANY) rev
    +delete_doc(kind, key)
    +doc_keys(kind) list
    +doc_revisions(kind, key) list
    +blob_names(ns, pattern) list
    +read_blob(ns, name) bytes
    +write_blob(ns, name, data)
    +delete_blob(ns, name)
  }
  class Blobs {
    +names(pattern)
    +text(name) / lines(pattern)
    +write(name, str or bytes)
  }
  Store <|-- JsonFiles
  Store <|-- SQLite
  Store <|-- Postgres
  Blobs --> Store : one namespace of
```

The contract:

- `put_doc` with `expect` must check and write atomically: raise `Conflict`
  unless the stored revision equals `expect` (`None`: the document must not
  exist yet). `expect=ANY` skips the check.
- Revisions are opaque strings, and a new write must never get a revision an
  earlier version had.
- Kinds listed in `Store.history` (drafts) keep their earlier versions, at
  most `keep`. `get_doc(..., rev=…)` returns one of them.
- `blob_names` returns names oldest write first: newer record files override
  older ones.

Register the class as `type = "mypackage.store:MyStore"`, or by name under
the entry point group `horae.storage`. `tests/test_storage.py` shows the
contract in code. The test suite runs once per built-in store, and once more
against PostgreSQL when `HORAE_TEST_POSTGRES` holds a connection string (CI
does this).

## Scope

- One person, possibly on several devices sharing a store. Several people
  sharing one store isn't designed for yet; with PostgreSQL, give each
  person their own `schema`.
- No encryption at rest. Raw snapshots contain prompts and window titles:
  keep the store somewhere only you can read.
- There's no command yet to copy everything from one store to another.
