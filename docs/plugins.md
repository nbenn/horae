# Writing a data stream plugin

A plugin turns whatever it reads (an API, a log file, an export) into
**documents**: JSON objects, one per event, in the format defined by
`horae/ingest.py` (schema version 1). horae does the rest: it validates and
stores them, removes duplicates, maps them to billing projects via
`config/projects.toml`, turns them into suggested time blocks and decides
what the AI step may see.

`python -m horae schema` prints the JSON Schema of a document, for plugins
written in other languages.

## Documents

Every document has a `kind`. Times are ISO 8601 with a UTC offset
(`2026-03-03T09:00:00+01:00` or `...Z`); times without one are rejected, as
are unknown fields.

| kind       | fields                                                                 | used for |
|------------|------------------------------------------------------------------------|----------|
| `evidence` | `t`; optional `repo`, `workspace`, `project`, `label`                  | when you worked and on what |
| `meeting`  | `start`, `end`, `summary`; optional `all_day`, `busy`, `my_status`, `status` | meetings, mapped by title |
| `call`     | `start`, `end`; optional `topic`, `participants`                       | actual times of meetings, calls not in the calendar |
| `presence` | `start`, `end`; optional `active` (default true)                       | desk sessions that bound work time |
| `note`     | `start` (date); optional `end` (date), `time` ("HH:MM"), `text`        | days off, cancellations, notes for the reviewer |

All kinds may also carry:

- `v`: the schema version (default: current).
- `id`: a stable identifier. Of documents with the same kind and id, the one
  read last wins, so a later collection can move a meeting. Without an id,
  documents with identical content (same moments, whatever the offset) count
  once, so overlapping collections are harmless.
- `data`: free payload for your own use. It is stored, but **never sent to an
  LLM**.
- `llm`: `"none"`, `"summary"` or `"full"`. It can only lower the level set
  for the source.

Examples:

```json
{"kind": "evidence", "t": "2026-03-03T09:12:00+01:00", "repo": "acme/parser", "label": "edit src/lexer.rs"}
{"kind": "meeting", "id": "evt-42", "start": "2026-03-03T14:00:00+01:00", "end": "2026-03-03T14:45:00+01:00", "summary": "ACME sync"}
{"kind": "presence", "start": "2026-03-03T08:58:00Z", "end": "2026-03-03T11:30:00Z"}
{"kind": "note", "start": "2026-03-09", "end": "2026-03-13", "text": "vacation"}
```

### Project mapping

For evidence, an explicit `project` (an id from `projects.toml`) wins.
Otherwise `repo` (`owner/name` or a bare name) is matched against the projects'
`repos` patterns, then `workspace` against `workspaces`. A meeting's `summary`
is matched against `calendar` patterns and past bookings of the same title.
Evidence without a project still counts as working time; the block is flagged.

### Privacy

The `llm` option of a source (in `horae.toml`) sets what the AI step sees of
its evidence within a block:

- `none`: nothing;
- `summary` (default): the number of events, and which repos and workspaces;
- `full`: also the labels, with their times.

A document's own `llm` can only lower that. `data` is never sent. Meetings,
calls and notes are handled like the built-in calendar and notes sources.
Presence never reaches the AI step.

### Versioning

Documents are stored as emitted, including `v`. When the format changes,
`SCHEMA_VERSION` goes up and `ingest.MIGRATIONS` gets a function from each old
version to the next one. Stored documents are migrated when they are read, so
raw data never has to be rewritten. Documents from a newer version than horae
knows are rejected.

## An external command (any language)

```toml
[sources.editor]
type = "command"
command = ["my-collector", "--since", "{from}", "--until", "{to}"]
llm = "full"
timeout = 600          # seconds, the default
```

`python -m horae collect editor 2026-03-01 2026-03-31` runs the command with
`{from}` and `{to}` replaced by the dates, reads JSON Lines from its stdout
(blank lines are skipped) and stores them as
`data/raw/editor/2026-03-01_2026-03-31.jsonl.gz`. If the command exits non-zero
or any line is invalid, nothing is stored, and the error names the line. Its
stderr is shown on failure.

A collector can be as small as a shell script:

```sh
#!/bin/sh
# zsh history (with EXTENDED_HISTORY) -> evidence; BSD/macOS date
grep -h '^: ' ~/.zsh_history | while IFS=: read -r _ ts rest; do
  printf '{"kind":"evidence","t":"%s","label":"shell command"}\n' \
    "$(date -u -r "${ts# }" +%Y-%m-%dT%H:%M:%SZ)"
done
```

## Files dropped into a folder

```toml
[sources.inbox]
type = "jsonl"
path = "data/inbox"    # default: data/raw/inbox/
```

Reads every `*.jsonl` and `*.jsonl.gz` file in the folder, so other tools can
push into it and manual exports can be dropped there. There is nothing to
collect.

## A Python class

Subclass `horae.sources.stream.StreamSource` and implement either hook:

- `fetch(frm, to)`: documents for a date range (ISO date strings), called by
  `collect`. They are validated and stored like the command's output.
- `read()`: documents derived from local files when they are read, instead of
  the stored ones. The built-in `zoom` (CSV exports) and `notes` (Markdown)
  sources work this way.

Documents may be dicts or the models from `horae.ingest`
(`Evidence`, `Meeting`, `Call`, `Presence`, `Note`). Options from
`horae.toml` are in `self.opts`, and `self.raw()` is the source's folder under
`data/raw/`.

```python
from horae.ingest import Evidence
from horae.sources.stream import StreamSource


class Editor(StreamSource):
    def fetch(self, frm, to):
        for t, path in my_api(self.opts["url"], frm, to):
            yield Evidence(t=t, repo=repo_of(path), label=path)
```

Reference it as `type = "mypackage.editor:Editor"`, or register it so it can be
used by name. In the plugin's `pyproject.toml`:

```toml
[project.entry-points."horae.sources"]
editor = "mypackage.editor:Editor"
```

After `pip install`, `type = "editor"` works.

For anything the ingest format can't express (for example the drill-down into
desktop activity), a source can still implement the signals of
`horae.sources.Source` directly.
