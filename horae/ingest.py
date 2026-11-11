"""The ingest format: documents a data stream plugin emits.

A plugin turns whatever it reads into a stream of documents, one JSON object
per line (JSON Lines). Each has a `kind`; horae validates them with the
models below, stores them under data/raw/<source>/, removes duplicates, maps
them to projects via projects.toml and feeds them to the suggestion pass. See
docs/plugins.md for how to write a plugin; `python -m horae schema` prints the
JSON Schema of a document.

Kinds:
  evidence  a moment that shows what was worked on (an edit, a commit, a
            prompt to an agent, a command run)
  meeting   a planned meeting (calendar event)
  call      a call with its actual times
  presence  an interval in which the desktop was in use (active) or watched
            but idle (active = false)
  note      a dated free-text note or correction; overrides collected data

Times are ISO 8601 with a UTC offset ("2026-03-03T09:00:00+01:00" or
"...Z"); naive times are rejected. Every document may carry
  v     the schema version (default: the current one, SCHEMA_VERSION)
  id    a stable identifier; of several documents with the same kind and id,
        the one read last wins (later collections override earlier ones).
        Without an id, documents identical in content count once.
  data  free payload. It stays local: horae never passes it to an LLM.
  llm   how much the AI step may see of it ("none", "summary", "full"); can
        only restrict the level set for the source in horae.toml.

Versioning: documents are stored as emitted, with their version. When the
schema changes, SCHEMA_VERSION goes up and MIGRATIONS gets a function that
turns a document of the previous version into the next one; stored documents
are migrated when read, so raw data never has to be rewritten.
"""

import json
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

SCHEMA_VERSION = 1

# version -> function migrating a document (a dict) of that version to version + 1
MIGRATIONS = {}

Llm = Literal["none", "summary", "full"]
LLM_LEVELS = ("none", "summary", "full")


class Doc(BaseModel):
    model_config = ConfigDict(extra="forbid")

    v: int = SCHEMA_VERSION
    id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    llm: Llm | None = None

    def key(self):
        """Identity for deduplication: kind and id, else the whole content
        with times in UTC (the same moment written with different offsets is
        the same document)."""
        if self.id is not None:
            return (self.kind, "id", self.id)
        d = self.model_dump(exclude={"v"})
        for k, x in d.items():
            if isinstance(x, datetime):
                d[k] = x.astimezone(UTC).isoformat()
        return (self.kind, "content", json.dumps(d, sort_keys=True, default=str))


class Interval(Doc):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def _ordered(self):
        if self.end < self.start:
            raise ValueError("end is before start")
        return self


class Evidence(Doc):
    """What was worked on at time `t`. Project mapping: an explicit `project`
    (an id from projects.toml) wins, else `repo` ("owner/name" or a bare
    name) is matched against the projects' `repos` patterns, else `workspace`
    against `workspaces`. `label` is a one-line description (a commit
    message, a prompt, a file name), shown to the AI step at level "full"."""
    kind: Literal["evidence"] = "evidence"
    t: AwareDatetime
    repo: str | None = None
    workspace: str | None = None
    project: str | None = None
    label: str | None = None


class Meeting(Interval):
    """A planned meeting. `summary` (its title) is matched against the
    projects' `calendar` patterns and past bookings of the same title."""
    kind: Literal["meeting"] = "meeting"
    summary: str
    all_day: bool = False
    busy: bool = True
    my_status: str | None = None     # accepted, declined, tentative, ...
    status: str | None = None        # confirmed, cancelled, ...


class Call(Interval):
    """A call with its actual times; replaces the times of a meeting it
    overlaps by at least half, else becomes a meeting of its own."""
    kind: Literal["call"] = "call"
    topic: str = ""
    participants: int = 2


class Presence(Interval):
    """Desktop use. The span covered by a source's presence documents on a
    day is taken as watched: active intervals there are desk sessions, the
    rest counts as away."""
    kind: Literal["presence"] = "presence"
    active: bool = True


class Note(Doc):
    """A dated note for the days `start`..`end` (inclusive; default: just
    `start`), optionally at a time ("HH:MM"). Notes like "vacation" or "day
    off" without a time mark days off; "... cancelled" at a meeting's start
    time cancels it."""
    kind: Literal["note"] = "note"
    start: date
    end: date | None = None
    time: Annotated[str, Field(pattern=r"^\d{1,2}:\d{2}$")] | None = None
    text: str

    @model_validator(mode="after")
    def _ordered(self):
        if self.end is None:
            self.end = self.start
        if self.end < self.start:
            raise ValueError("end is before start")
        return self


Document = Annotated[Evidence | Meeting | Call | Presence | Note, Field(discriminator="kind")]
ADAPTER = TypeAdapter(Document)
KINDS = {m.model_fields["kind"].default: m for m in (Evidence, Meeting, Call, Presence, Note)}


class IngestError(ValueError):
    pass


def migrate(obj):
    v = obj.get("v", SCHEMA_VERSION)
    if not isinstance(v, int) or v > SCHEMA_VERSION or v < 1:
        raise IngestError(f"unsupported schema version {v!r} (this horae reads up to {SCHEMA_VERSION})")
    while v < SCHEMA_VERSION:
        obj = MIGRATIONS[v](obj)
        v += 1
        obj["v"] = v
    return obj


def parse(obj):
    """A validated document from a dict (or a model, returned as is)."""
    if isinstance(obj, Doc):
        return obj
    if not isinstance(obj, dict):
        raise IngestError(f"expected a JSON object, got {type(obj).__name__}")
    try:
        return ADAPTER.validate_python(migrate(dict(obj)))
    except ValueError as e:
        raise IngestError(str(e)) from None


def parse_lines(lines, where="input"):
    """Validated documents from JSON Lines; blank lines are skipped. Errors
    name the line."""
    out = []
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            out.append(parse(json.loads(line)))
        except (json.JSONDecodeError, IngestError) as e:
            raise IngestError(f"{where}, line {i}: {e}") from None
    return out


def dump(doc):
    """One JSON line for a document (with its version, without empty fields)."""
    d = doc.model_dump(mode="json", exclude_none=True)
    if not d.get("data"):
        d.pop("data", None)
    return json.dumps(d, ensure_ascii=False)


def schema():
    """JSON Schema of a document."""
    return ADAPTER.json_schema()
