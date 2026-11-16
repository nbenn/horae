# Writing a source plugin

A source plugin reads data in its own format (an API, a log file, an export)
and converts it into **records**, the one representation horae works with.
Storage, deduplication, project mapping, reconciliation with other sources and
privacy are done by horae, the same way for every source. The record and the
pipeline are described in [ingest.md](ingest.md); this page covers how to get
records into it.

`python -m horae schema` prints the JSON Schema of a record.

## A record, briefly

```json
{"start": "2026-03-03T09:12:00+01:00", "type": "edit", "role": "work",
 "subject": {"repo": "acme/parser", "topic": "#7"}, "text": "edit src/lexer.rs",
 "data": {"path": "/home/me/acme/parser/src/lexer.rs"}}
```

- **when**: `start` (with a UTC offset) and optionally `end`; or `day` and
  optionally `until` for whole days.
- **`type`**: your own word for the thing.
- **`role`**: what it says about the user's time: `work`, `scheduled`,
  `attended`, `presence`, `context`, `absence`, `booked` or `annotation`
  ([Roles](ingest.md#roles)). The only decision you have to make.
- **`subject`**: `repo`, `workspace`, `title`, `domains`, `topic`, or an
  explicit `project`; these map the record to a billing project.
- **`attrs`**: the few typed fields a role defines (e.g. `state` for
  `presence`, `response` for `scheduled`).
- **`text`**: a one-line description; the only free text that may reach the AI
  step, and only at `llm = "full"`.
- **`data`**: anything else. Stored, never sent to an LLM.
- **`id`** (optional): stable identifier. Re-collected records with the same
  id replace older ones; ids in the shared namespaces (`commit:<owner/repo>:<sha>`,
  `issue:…`, `event:<iCal UID>:…`) also dedupe across sources. Without an
  id, identical records count once.

Unknown fields, times without an offset and roles with the wrong time shape
(an `attended` record without an end, say) are rejected.

## An external command (any language)

```toml
[sources.editor]
type = "command"
command = ["my-collector", "--since", "{from}", "--until", "{to}"]
llm = "full"            # what the AI step may see; default "summary"
timeout = 600           # seconds, the default
```

`python -m horae collect editor` runs the command for the range since the last
run (or `collect editor 2026-03-01 2026-03-31` for a given one), with `{from}`
and `{to}` replaced by ISO dates. It reads JSON Lines from stdout (blank lines
are skipped) and stores them in
`records/editor/<from>_<to>.jsonl.gz` in the store (for the JSON store under `data/`). If the command exits non-zero or any
line is invalid, nothing is stored and the error names the line; the last
lines of stderr are shown. The web app's "Refresh data" runs it too.

A collector can be a few lines of shell:

```sh
#!/bin/sh
# git commits of the repositories below ~/src, as work records
for d in ~/src/*/.git; do
  repo=$(basename "$(dirname "$d")")
  git -C "$d/.." log --author="$(git config user.email)" --since="$1" --until="$2 23:59" \
    --format="%H %aI %s" | while read -r sha t msg; do
    printf '{"id":"git:%s:%s","start":"%s","type":"commit","role":"work","subject":{"repo":"%s"},"text":%s}\n' \
      "$repo" "$sha" "$t" "$repo" "$(printf '%s' "$msg" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read()))')"
  done
done
```

## Files dropped into a folder

```toml
[sources.inbox]
type = "jsonl"
path = "data/inbox"    # default: records/inbox/ in the store
```

Every `*.jsonl` and `*.jsonl.gz` file in the folder is read whenever the
timeline is built, so other tools can push records into it and manual exports
can be dropped there. There is nothing to collect.

## A Python class

Subclass `horae.sources.Source`. Options from `horae.toml` are in `self.opts`;
`self.raw` holds the source's native snapshots in the store
(`horae.storage.Blobs`, see [Storage](storage.md)): `names(pattern)`,
`text(name)`, `lines(pattern)` and `write(name, text_or_bytes)`; names ending
in `.gz` are compressed. Don't write files under `data/` yourself, so the
source works with any store. Implement one of:

- `fetch(frm, to)`: return records for a date range; horae validates and
  stores them, like a command's output.
- `fetch(frm, to)` saving native data with `self.raw.write()` (returning None),
  plus `convert()` yielding records from it whenever they are read. Improving
  the conversion then needs no re-fetch. The built-in sources work this way.
- `convert()` alone, for local files you read as they are (the built-in
  `notes` and `zoom` sources).
- `records(lo, hi, roles)`, for data read live (the built-in `activitywatch`
  queries its local server for the requested range).

Records can be dicts or `horae.ingest.Record` instances. Set `roles` (the set
of roles you produce) so horae can skip your source when it doesn't need them,
and `default_llm` if `"summary"` isn't right.

```python
from horae.ingest import Record, Subject
from horae.sources import Source


class Editor(Source):
    roles = {"work"}

    def fetch(self, frm, to):
        for t, path, repo in my_api(self.opts["url"], frm, to):
            yield Record(start=t, type="edit", role="work", subject=Subject(repo=repo),
                         text=path.rsplit("/", 1)[-1], data=dict(path=path))
```

Reference it as `type = "mypackage.editor:Editor"`, or register it by name in
the plugin's `pyproject.toml`:

```toml
[project.entry-points."horae.sources"]
editor = "mypackage.editor:Editor"
```

After `pip install`, `type = "editor"` works.

## Files from locations

A source that reads files (exports, logs, transcripts) shouldn't care where
they are. `horae.locations.Location` hides that: a plain path is the default
and needs nothing extra; other places are URLs, read through
[fsspec](https://filesystem-spec.readthedocs.io/) with the protocol's
dependencies as optional extras.

| location | extra |
|---|---|
| `~/exports`, `/mnt/exports` (a folder, or a volume mounted read-only into a container), `file:///…` | none |
| `sftp://host/~/exports`: `host` may be an alias from `~/.ssh/config` (HostName, User, Port, IdentityFile, ProxyCommand); keys from the ssh agent or `~/.ssh`; unknown host keys are refused unless `StrictHostKeyChecking` is off for the host | `pip install 'horae[sftp]'` |
| `s3://bucket/prefix`: credentials as usual for AWS, or from secrets | `pip install 'horae[s3]'` |
| `https://host/dir/` (a directory index) | `pip install 'horae[http]'` |
| `ftp://…`, `memory://…`, anything else fsspec knows | `pip install 'horae[remote]'` |

In `horae.toml` a location is that string, or a table with fsspec `options`
and `secrets` (option name = name of a secret, read from the configured
[secrets provider](https://github.com/nbenn/horae/blob/main/horae/secrets.py)).
Credentials never go into the URL; one with a password is refused.

```toml
[sources.exports]
type = "mypackage.exports:Exports"
location = "~/exports"            # one location, under the key "" (or `key`)

# or several, by key:
[sources.exports.locations]
laptop = "~/exports"
server = "sftp://backup/~/exports"
bucket = { url = "s3://acme-exports/horae", options = { endpoint_url = "https://s3.example" },
           secrets = { key = "s3-key-id", secret = "s3-secret-key" } }
```

In the source, `self.locations(default=...)` returns `{key: Location}` from
those options. `self.changes(key, location, pattern)` lists the files
matching `pattern` (a glob on the path relative to the location; `*` also
matches `/`) that are new or changed since the last run, by size and
modification time or ETag. Read each with `location.open(rel)` (a binary file
object), store what you made of them, then call `commit()`: the listing is
saved (document `locations/<source>` in the store) and the next run skips
those files. Without `commit()`, for example after an error, they are handed
out again.

```python
import io

from horae.sources import Source


class Exports(Source):
    roles = {"work"}

    def fetch(self, frm, to):
        for key, loc in self.locations(default="~/exports").items():
            todo = self.changes(key, loc, "*.csv")
            for rel in todo:
                with loc.open(rel) as f:
                    self.raw.write(f"{key}-{rel.replace('/', '_')}", f.read())
            todo.commit()

    def convert(self):
        for name, line in self.raw.lines("*.csv"):
            ...
```

The built-in `claude` source works this way: transcripts in the
`~/.claude/projects` layout, from `locations` keyed by workspace (default the
local `~/.claude/projects`), reduced to a compact event stream while fetching.

## Checking a plugin

```sh
python -m horae collect editor 2026-03-01 2026-03-07
python -m horae suggest 2026-03-02          # the week's blocks, with flags
python -m horae ai 2026-03-02 --dump        # what the AI step would see
```
