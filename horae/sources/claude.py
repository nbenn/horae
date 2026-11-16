"""Claude Code transcripts: the user's prompts to coding agents, with the
directory they ran in.

Transcripts are read from one or more locations (horae/locations.py) with the
~/.claude/projects layout: a local folder (the default, when horae runs where
the agents run), sftp://host/~/.claude/projects for another machine, an S3
bucket and so on. Fetching reads the transcripts that are new or changed
since the last run and stores their compact event stream
(claude_extract.py) as raw/<name>/<workspace>-<timestamp>.jsonl.gz (one per run); the
workspace (the location's key) maps to projects via their `workspaces`
patterns.

Records: `work`, type `prompt` (your prompts, with their text) or `agent`;
subject repo (from the working directory), workspace, topic (the task
directory). The AI step sees prompts by default (llm = "full").

Options:
  root       directory holding the repositories on those machines; the first
             path component below it is taken as the repo name
  locations  {workspace = location} to read from; or
  location   one location (default "~/.claude/projects"), with
  key        its workspace (default "local")
  hosts      older form: {workspace = "ssh host"}, read over sftp from
             ~/.claude/projects there
"""

import io
import json
import re
from collections import Counter, defaultdict
from datetime import datetime

from ..blocks import parse_ts
from ..ingest import Record, Subject
from . import Source
from .claude_extract import extract

DEFAULT = "~/.claude/projects"


def prompt_text(text):
    """Readable form of a user prompt; slash commands become '/cmd args'."""
    if not text:
        return None
    m = re.search(r"<command-name>(.*?)</command-name>", text)
    if m:
        args = re.search(r"<command-args>(.*?)(</command-args>|$)", text, re.S)
        return f"{m.group(1)} {args.group(1).strip() if args else ''}".strip()
    if text.startswith("<"):
        return None
    return " ".join(text.split())[:240]


def task_dir(cwd):
    m = re.search(r"\.tasks/([^/]+)", cwd or "")
    return m.group(1) if m else None


class ClaudeCode(Source):
    default_llm = "full"
    roles = {"work"}

    def repo_of(self, cwd):
        if not cwd:
            return None
        root = re.escape(self.opts.get("root", "").rstrip("/"))
        p = re.sub(rf"^{root}/?", "", cwd)
        m = re.match(r"\.tasks/[^/]+/worktrees/([^/]+)", p)
        if m:
            return re.sub(r"-(trial|merge)$", "", m.group(1))
        if not p or p.startswith("."):
            return None
        return p.split("/")[0]

    def convert(self):
        """One `work` record per user or agent turn: type `prompt` for your
        prompts (with their text), `agent` for the rest. Snapshots overlap and
        are deduplicated here; sessions started in the projects root borrow
        the session's dominant repo."""
        seen, evs = set(), []
        for f, line in self.raw.lines("*.jsonl.gz"):
            e = json.loads(line)
            ws = e.get("ws") or f.split("-")[0]  # older snapshots: from the name
            if not e.get("timestamp") or e["type"] not in ("user", "assistant"):
                continue
            key = (e.get("sessionId"), e["timestamp"], e["type"])
            if key in seen:
                continue
            seen.add(key)
            human = e["type"] == "user" and bool(e.get("text")) and not e.get("isSidechain")
            evs.append(dict(e, ws=ws, human=human, repo=self.repo_of(e.get("cwd"))))
        by_session = defaultdict(Counter)
        for e in evs:
            if e["repo"]:
                by_session[e.get("sessionId")][e["repo"]] += 1
        for e in evs:
            repo = e["repo"] or (by_session[e.get("sessionId")].most_common(1)[0][0]
                                 if by_session[e.get("sessionId")] else None)
            text = prompt_text(e.get("text")) if e["human"] else None
            yield Record(id=f"claude:{e.get('sessionId')}:{e['timestamp']}:{e['type']}",
                         start=parse_ts(e["timestamp"]), type="prompt" if text else "agent",
                         role="work", text=text,
                         subject=Subject(repo=repo, workspace=e["ws"], topic=task_dir(e.get("cwd"))),
                         data=dict(session=e.get("sessionId"), cwd=e.get("cwd")))

    def locations(self, default=None):
        locs = {ws: f"sftp://{host}/~/.claude/projects" for ws, host in self.opts.get("hosts", {}).items()}
        locs.update(self.opts.get("locations", {}))
        if "location" in self.opts or not locs:
            locs[self.opts.get("key", "local")] = self.opts.get("location", DEFAULT)
        from ..locations import Location
        return {ws: Location(spec) for ws, spec in locs.items()}

    def fetch(self, frm, to):
        """Extract the transcripts that are new or changed since the last run
        (the range is not needed: changed transcripts are extracted in full
        and the overlap is deduplicated on reading)."""
        stamp = datetime.now().strftime("%Y-%m-%dT%H%M%S")
        for ws, loc in self.locations().items():
            todo = self.changes(ws, loc, "*.jsonl")
            if not todo:
                print(f"{self.name}/{ws}: no new transcripts")
                continue
            out = []
            for rel in todo:
                with loc.open(rel) as f:
                    lines = io.TextIOWrapper(f, encoding="utf-8", errors="replace")
                    out += [json.dumps(dict(r, ws=ws)) + "\n" for r in extract(lines, rel)]
            taken, n = set(self.raw.names(f"{ws}-{stamp}*")), ""
            while f"{ws}-{stamp}{n}.jsonl.gz" in taken:  # a run in the same second
                n = f".{int(n[1:] or 0) + 1}"
            print(self.raw.write(f"{ws}-{stamp}{n}.jsonl.gz", "".join(out)),
                  f"({len(todo)} transcripts, {len(out)} events)")
            todo.commit()
