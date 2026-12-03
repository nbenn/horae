"""The ingest format: the record, the one representation every source plugin
converts its native data into (docs/ingest.md).

A record says when (`start`/`end`, or `day`/`until` for whole days), what kind
of thing in the source's own words (`type`), what it means for your time
(`role`, from a fixed list), what it was about (`subject`, the keys project
mapping uses) and what may leave the machine (`text`, `llm`). Everything else
is local payload (`data`). `python -m horae schema` prints the JSON Schema.

Versioning: records are stored as emitted, with `v`. When the schema changes,
SCHEMA_VERSION goes up and MIGRATIONS gets a function turning a record (a
dict) of the previous version into the next one; stored records are migrated
when read.
"""

import json
from datetime import UTC, date
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

SCHEMA_VERSION = 2

# version -> function migrating a record (a dict) of that version to version + 1
MIGRATIONS = {
    # 2: `absence` records may also be intervals (sleep, sports): nothing to change
    1: lambda obj: obj,
}

Llm = Literal["none", "summary", "full"]
LLM_LEVELS = ("none", "summary", "full")
Role = Literal["work", "scheduled", "attended", "presence", "context", "absence", "booked",
               "annotation"]


def lower(*levels):
    """The most restrictive of the given privacy levels (None is ignored)."""
    return min((x for x in levels if x), key=LLM_LEVELS.index)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Subject(Strict):
    """What a record was about; the keys projects.toml patterns match."""
    project: str | None = None       # an explicit project id from projects.toml
    repo: str | None = None          # "owner/name" or a bare name   -> `repos`
    workspace: str | None = None     # a dev machine / VM name        -> `workspaces`
    title: str | None = None         # a meeting or call title        -> `titles`
    domains: list[str] = Field(default_factory=list)  # who attends   -> `domains`
    topic: str | None = None         # finer than a project: an issue, a branch, a task directory


class NoAttrs(Strict):
    pass


class ScheduledAttrs(Strict):
    all_day: bool = False
    busy: bool = True
    response: Literal["accepted", "declined", "tentative", "none"] | None = None
    status: Literal["confirmed", "tentative", "cancelled"] | None = None


class AttendedAttrs(Strict):
    participants: int | None = None


class PresenceAttrs(Strict):
    state: Literal["active", "idle"]


class ContextAttrs(Strict):
    app: str | None = None


class BookedAttrs(Strict):
    hours: float | None = None


ATTRS = dict(work=NoAttrs, scheduled=ScheduledAttrs, attended=AttendedAttrs,
             presence=PresenceAttrs, context=ContextAttrs, absence=NoAttrs,
             booked=BookedAttrs, annotation=NoAttrs)

# which time shapes a role allows: point (start), interval (start+end), days
SHAPES = dict(work={"point", "interval"}, scheduled={"interval", "days"},
              attended={"interval"}, presence={"interval"}, context={"interval"},
              absence={"days", "interval"}, booked={"interval"},
              annotation={"point", "interval", "days"})


class Record(Strict):
    v: int = SCHEMA_VERSION
    id: str | None = None
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    day: date | None = None
    until: date | None = None
    type: str = Field(min_length=1)
    role: Role
    subject: Subject = Field(default_factory=Subject)
    attrs: dict[str, Any] = Field(default_factory=dict)
    text: str | None = None
    llm: Llm | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self):
        if (self.start is None) == (self.day is None):
            raise ValueError("give either start (a timestamp) or day (a date)")
        if self.end is not None and self.start is None:
            raise ValueError("end needs start")
        if self.until is not None and self.day is None:
            raise ValueError("until needs day")
        if self.end is not None and self.end < self.start:
            raise ValueError("end is before start")
        if self.until is not None and self.until < self.day:
            raise ValueError("until is before day")
        if self.day is not None and self.until is None:
            self.until = self.day
        shape = self.shape
        if shape not in SHAPES[self.role]:
            raise ValueError(f"a {self.role} record needs {' or '.join(sorted(SHAPES[self.role]))} "
                             f"times, not {shape}")
        self.attrs = ATTRS[self.role].model_validate(self.attrs).model_dump()
        return self

    @property
    def shape(self):
        if self.day is not None:
            return "days"
        return "interval" if self.end is not None else "point"

    def key(self):
        """Identity within a source: the id, else the whole content with times
        in UTC (the same moment written with different offsets is the same
        record)."""
        if self.id is not None:
            return ("id", self.id)
        d = self.model_dump(exclude={"v"})
        for k in ("start", "end"):
            if d[k] is not None:
                d[k] = d[k].astimezone(UTC).isoformat()
        return ("content", json.dumps(d, sort_keys=True, default=str))


ADAPTER = TypeAdapter(Record)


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
    """A validated record from a dict (a Record is returned as is)."""
    if isinstance(obj, Record):
        return obj
    if not isinstance(obj, dict):
        raise IngestError(f"expected a JSON object, got {type(obj).__name__}")
    try:
        return Record.model_validate(migrate(dict(obj)))
    except ValueError as e:
        raise IngestError(str(e)) from None


def parse_lines(lines, where="input"):
    """Validated records from JSON Lines; blank lines are skipped. Errors name
    the line."""
    out = []
    for i, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            out.append(parse(json.loads(line)))
        except (json.JSONDecodeError, IngestError) as e:
            raise IngestError(f"{where}, line {i}: {e}") from None
    return out


def dump(rec):
    """One JSON line for a record, with its version, without empty fields."""
    d = rec.model_dump(mode="json", exclude_none=True)
    if rec.until == rec.day:
        d.pop("until", None)
    for k in ("subject", "attrs", "data"):
        if k == "subject":
            d[k] = {a: b for a, b in d[k].items() if b not in (None, [])}
        if k == "attrs":
            defaults = ATTRS[rec.role].model_fields
            d[k] = {a: b for a, b in d[k].items() if b != defaults[a].default}
        if not d.get(k):
            d.pop(k, None)
    return json.dumps(d, ensure_ascii=False)


def schema():
    """JSON Schema of a record."""
    return ADAPTER.json_schema()
