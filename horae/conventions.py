"""Structured booking conventions: rules for how time is booked that both
the deterministic passes and the AI step follow.

They live in config/conventions.toml (optional; template:
config/conventions.example.toml) next to the free-text description in
config/ai-conventions.md, which only the AI step reads. Without the file
everything behaves as before. The file is validated when loaded; mistakes
raise ConventionsError naming the file and the key.

  [blocks]            lengths of suggested blocks, in hours
  [tasks]             defaults for every project (and lists not in projects.toml)
  [projects.<id>]     per project of projects.toml: granularity and task naming
  [[meetings]]        default tasks for meeting titles

Granularity of tasks within a project:

  project  all work on one task, `task`
  repo     one task per repository, named by `name` (default "{repo}")
  issue    one task per issue, PR or task directory (a record's topic),
           named by `name` (default "{repo} {topic}")
  stream   work streams the AI picks (the default); `name`, if given, is how
           new tasks are named

Names are templates with the placeholders {repo} (bare repository name),
{topic} and {project} (the project's name).
"""

import os
import string
import tomllib
from fnmatch import fnmatch
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .config import Projects, path

FILE = "conventions.toml"
FIELDS = {"repo", "topic", "project"}
DEFAULT_NAME = {"repo": "{repo}", "issue": "{repo} {topic}"}


class ConventionsError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _placeholders(tpl):
    return {f for _, f, _, _ in string.Formatter().parse(tpl) if f is not None}


class BlockRules(_Strict):
    min_hours: float = Field(1.0, gt=0)        # shorter work blocks are folded into neighbours
    max_hours: float = Field(2.5, gt=0)        # suggested work blocks are split above this
    merge_max_hours: float = Field(5.0, gt=0)  # tidy joins same-task blocks up to this

    @model_validator(mode="after")
    def _check(self):
        for k in ("min_hours", "max_hours", "merge_max_hours"):
            if getattr(self, k) * 2 != int(getattr(self, k) * 2):
                raise ValueError(f"{k} must be a multiple of 0.5 (the half-hour grid)")
        if not self.min_hours <= self.max_hours <= self.merge_max_hours:
            raise ValueError("expected min_hours <= max_hours <= merge_max_hours")
        return self


class TaskRules(_Strict):
    granularity: Literal["project", "repo", "issue", "stream"] | None = None
    name: str | None = None   # template for task names
    task: str | None = None   # the one task, for granularity "project"

    @model_validator(mode="after")
    def _check(self):
        if self.name is not None:
            try:
                used = _placeholders(self.name)
            except ValueError as e:
                raise ValueError(f"name {self.name!r}: {e}") from None
            if used - FIELDS:
                raise ValueError(f"name {self.name!r}: unknown placeholder(s) "
                                 f"{', '.join(sorted(used - FIELDS))}; "
                                 f"allowed: {', '.join(sorted(FIELDS))}")
        return self


class MeetingRule(_Strict):
    title: str                  # shell-style glob, case-insensitive
    task: str
    project: str | None = None  # restricts the rule to (or puts the meeting in) this project


class Rules(_Strict):
    """Effective task rules of one project (defaults merged in)."""
    granularity: str
    name: str | None
    task: str | None


class Conventions(_Strict):
    blocks: BlockRules = Field(default_factory=BlockRules)
    tasks: TaskRules = Field(default_factory=TaskRules)
    projects: dict[str, TaskRules] = Field(default_factory=dict)
    meetings: list[MeetingRule] = Field(default_factory=list)

    # --- lookups -----------------------------------------------------------

    def rules(self, pid=None):
        """Effective task rules for project `pid` (None: lists not in
        projects.toml)."""
        own = self.projects.get(pid) if pid else None
        g = (own and own.granularity) or self.tasks.granularity or "stream"
        name = own and own.name
        # the default name only fits projects of the default granularity
        if not name and g == (self.tasks.granularity or "stream"):
            name = self.tasks.name
        name = name or DEFAULT_NAME.get(g)
        task = (own and own.task) or self.tasks.task
        return Rules(granularity=g, name=name, task=task)

    def meeting(self, title, pid=None):
        """The first meeting rule matching `title` (and, if the meeting has a
        project already, that project), else None."""
        if not title:
            return None
        for r in self.meetings:
            if fnmatch(title.lower(), r.title.lower()) and (
                    r.project is None or pid is None or r.project == pid):
                return r
        return None

    def task_for(self, pid, repos=(), topics=(), project_name=None):
        """The task name the rules fix for a work block of project `pid`
        with these repos and topics (dominant first), or None if they leave
        it open (granularity "stream", or nothing to name it by)."""
        r = self.rules(pid)
        if r.granularity == "project":
            return r.task
        if r.granularity == "repo":
            return render(r.name, repo=first(repos), project=project_name)
        if r.granularity == "issue":
            return render(r.name, repo=first(repos), topic=first(topics), project=project_name)
        return None

    def new_name(self, pid, repo=None, topic=None, project_name=None):
        """How a new task for this work is named under a "stream" rule: the
        template if everything it needs is known, else the repo name."""
        r = self.rules(pid)
        return (render(r.name, repo=repo, topic=topic, project=project_name)
                if r.name else None) or repo

    def determined(self, block, projects, list_name=None):
        """(task name, reason) the rules fix for a block that has a list,
        else None."""
        lst = block.get("list_id")
        if not lst:
            return None
        pid = projects.by_list(lst)
        pname = projects.p[pid]["name"] if pid else list_name
        if block.get("kind") == "meeting":
            r = self.meeting(block.get("title"), pid)
            return (r.task, f"booking convention for meetings '{r.title}'") if r else None
        name = self.task_for(pid, block.get("repos") or (), block.get("topics") or (), pname)
        if not name:
            return None
        return name, f"booking convention: {GRAN_TEXT[self.rules(pid).granularity]}"

    # --- for the AI step ---------------------------------------------------------

    def prompt(self, projects, names=None):
        """The rules as text for the system prompt ("" without any)."""
        names = names or {}
        out = []

        def describe(r):
            if r.granularity == "project":
                return f"all work on the one task \"{r.task}\""
            text = GRAN_TEXT[r.granularity]
            if r.name:
                text += f"; name tasks like \"{r.name}\""
            return text

        default = self.rules(None)
        if self.tasks.model_fields_set:
            out.append(f"- Unless listed below: {describe(default)}.")
        for pid in self.projects:
            p = projects.p[pid]
            out.append(f"- {p['name']} (list_id {p['list']}): {describe(self.rules(pid))}.")
        for m in self.meetings:
            where = f" in {projects.p[m.project]['name']}" if m.project else ""
            out.append(f"- Meetings titled like \"{m.title}\"{where}: task \"{m.task}\".")
        if not out:
            return ""
        return ("Binding rules (placeholders: {repo} the repository, {topic} the issue, "
                "PR or task directory, {project} the project's name). Blocks whose "
                "task these rules fix are not sent to you; for blocks you give a "
                "project, they override your choice:\n" + "\n".join(out) + "\n")


GRAN_TEXT = {"project": "one task for the whole project",
             "repo": "one task per repository",
             "issue": "one task per issue or PR",
             "stream": "one task per work stream"}


def first(xs):
    return next(iter(xs), None) if xs else None


def render(tpl, **fields):
    """`tpl` filled in, or None if it needs a field that isn't known."""
    if not tpl:
        return None
    if any(not fields.get(f) for f in _placeholders(tpl)):
        return None
    return tpl.format(**{k: v or "" for k, v in fields.items()}).strip() or None


def _format(err, where):
    lines = []
    for e in err.errors():
        loc = ".".join(str(x) for x in e["loc"])
        msg = e["msg"].removeprefix("Value error, ")
        if e["type"] == "extra_forbidden":
            msg = "unknown key"
        lines.append(f"{where}: {loc + ': ' if loc else ''}{msg}")
    return "\n".join(lines)


def parse(data, projects, where=FILE):
    """Validate a parsed conventions file against the project mapping."""
    try:
        c = Conventions.model_validate(data)
    except ValidationError as e:
        raise ConventionsError(_format(e, where)) from None
    errs = []
    known = set(projects.p)
    for pid in c.projects:
        if pid not in known:
            errs.append(f"{where}: projects.{pid}: not a project in projects.toml "
                        f"(known: {', '.join(sorted(known)) or 'none'})")
    for i, m in enumerate(c.meetings):
        if m.project and m.project not in known:
            errs.append(f"{where}: meetings.{i}.project: '{m.project}' is not a "
                        "project in projects.toml")
    # the effective rules of every project must be complete
    for pid in [None, *sorted(c.projects)]:
        r = c.rules(pid)
        at = f"projects.{pid}" if pid else "tasks"
        if pid is None and not c.tasks.model_fields_set:
            continue
        if r.granularity == "project" and not r.task:
            errs.append(f"{where}: {at}: granularity \"project\" needs `task`, the one task")
        need = {"repo": "repo", "issue": "topic"}.get(r.granularity)
        if need and need not in _placeholders(r.name or ""):
            errs.append(f"{where}: {at}.name: granularity \"{r.granularity}\" needs "
                        f"{{{need}}} in the name, got {r.name!r}")
        if r.granularity == "repo" and "topic" in _placeholders(r.name or ""):
            errs.append(f"{where}: {at}.name: one task per repo can't be named by "
                        f"{{topic}}, got {r.name!r}")
    if errs:
        raise ConventionsError("\n".join(errs))
    return c


def load(file=None, projects=None):
    """The conventions in config/conventions.toml, or the defaults (no
    rules) without that file."""
    p = file or path(FILE)
    if not os.path.exists(p):
        return Conventions()
    try:
        with open(p, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConventionsError(f"{p}: {e}") from None
    return parse(data, projects or Projects(), where=p)
