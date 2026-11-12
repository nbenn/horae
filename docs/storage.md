# Storage

Everything horae keeps goes through one store, configured under `[storage]`
in `horae.toml`. No other module builds paths under `data/`.

```toml
[storage]
type = "json"        # or "sqlite", a name registered under the entry point
                     # group "horae.storage", or "package.module:Class"
# path = "data"      # json: the folder; sqlite: the database file
                     # (default data/horae.sqlite)
# keep = 50          # earlier versions kept per week's draft
```

## What is stored

A store holds **documents** (JSON objects by kind and key) and **blobs**
(bytes by namespace and name):

| what | where | written by |
|---|---|---|
| week drafts | document `drafts/<monday>` | the web app, the passes |
| feedback on submission | document `feedback/<monday>` | sign-off |
| suggestions | document `suggestions/<monday>` | `python -m horae suggest` |
| collection cursors | document `records/cursors` | `collect` |
| native snapshots | blobs `raw/<source>/…` | each source's `fetch` |
| booking history | blob `raw/<backend>/entries.json` | `collect backend` |
| collected records | blobs `records/<source>/<from>_<to>.jsonl.gz` | `collect` |
| notes | blob `notes.md` (unless the notes source has a `path`) | you |

The JSON store maps these one to one onto files under `data/`
(`data/drafts/2026-03-02.json`, `data/raw/github/…`, `data/notes.md`), so
they stay readable and editable by hand. The SQLite store keeps them in one
file; there, point the notes source at a file of your own (`path = …`) to
keep editing notes by hand.

## Revisions and conflicts

Every stored version of a document has a revision. A draft is only written
if it is based on the stored revision, otherwise the write fails
(`storage.Conflict`): two server processes, or the app open on two devices
sharing a store, can't silently overwrite each other's changes. The app
sends the revision it last saw with each edit and reloads the week when the
server answers 409.

Earlier versions of each week's draft are kept (`keep`, default 50):

```sh
python -m horae drafts                         # stored weeks
python -m horae drafts 2026-03-02              # versions, newest first
python -m horae drafts 2026-03-02 --restore REV
python -m horae drafts 2026-03-02 --delete     # created anew when next opened
```

Restoring keeps submitted blocks and locked days of the current version as
they are.

## Schema versions

Drafts carry a `schema` version. Older drafts are migrated when read
(`drafts.MIGRATIONS`) and stored again; a draft newer than the running horae
is refused. Version 2 renamed a submitted block's `clickup_id` to `entry_id`.

## Writing a store

Subclass `horae.storage.Store` and implement its primitives: `get_doc`,
`put_doc` (with the `expect` revision check, atomically), `delete_doc`,
`doc_keys`, `doc_revisions`, and `blob_names`, `read_blob`, `write_blob`,
`delete_blob`. Everything else (weeks, versions, the text helpers sources
use) is built on them. `tests/test_storage.py` shows the contract; the test
suite runs once per built-in store.

Scope so far: one person, possibly on several devices sharing a store. No
encryption at rest: raw snapshots contain prompts and window titles, so keep
the store somewhere only you can read.
