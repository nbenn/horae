"""Claude Code transcripts: the user's prompts to coding agents, with the
directory they ran in.

Transcripts live in ~/.claude/projects on the machines the agents run on.
`claude_extract.py` runs there (over ssh) and writes a compact event stream,
saved as data/raw/<name>/<workspace>-<date>.jsonl.gz; the workspace part maps
to projects via their `workspaces` patterns.

Records: `work`, type `prompt` (your prompts, with their text) or `agent`;
subject repo (from the working directory), workspace, topic (the task
directory). The AI step sees prompts by default (llm = "full").

Options:
  root   directory holding the repositories on those machines; the first
         path component below it is taken as the repo name
  hosts  {workspace = "ssh host"} to collect from
"""

import glob
import gzip
import json
import os
import re
import subprocess
import tempfile
from collections import Counter, defaultdict
from datetime import date

from ..blocks import parse_ts
from ..ingest import Record, Subject
from . import Source

EXTRACT = os.path.join(os.path.dirname(__file__), "claude_extract.py")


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
        for f in sorted(glob.glob(self.raw("*.jsonl.gz"))):
            ws = os.path.basename(f).split("-")[0]
            for line in gzip.open(f, "rt"):
                e = json.loads(line)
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

    def fetch(self, frm, to):
        """Extract all transcripts of each host (the range is not needed:
        snapshots overlap and are deduplicated on reading)."""
        os.makedirs(self.raw(), exist_ok=True)
        for ws, host in self.opts.get("hosts", {}).items():
            remote = f"/tmp/horae-claude-{ws}.jsonl.gz"
            with open(EXTRACT) as f:
                subprocess.run(["ssh", host, "python3", "-", remote], stdin=f, check=True)
            out = self.raw(f"{ws}-{date.today()}.jsonl.gz")
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(["scp", "-q", f"{host}:{remote}", f"{tmp}/x"], check=True)
                os.replace(f"{tmp}/x", out)
            print(out)
