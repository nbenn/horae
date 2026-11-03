"""Claude Code transcripts: the user's prompts to coding agents, with the
directory they ran in.

Transcripts live in ~/.claude/projects on the machines the agents run on.
`claude_extract.py` runs there (over ssh) and writes a compact event stream,
saved as data/raw/<name>/<workspace>-<date>.jsonl.gz; the workspace part maps
to projects via their `workspaces` patterns.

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
from . import Source

MAX_PROMPTS = 25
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

    def evidence(self, projects):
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
                evs.append(dict(t=parse_ts(e["timestamp"]), cwd=e.get("cwd"),
                                session=e.get("sessionId"), ws=ws, source=self.name,
                                human=e["type"] == "user" and bool(e.get("text"))
                                and not e.get("isSidechain"),
                                text=e.get("text")))
        # repo from cwd; sessions started in the projects root borrow the
        # dominant repo of the session
        for e in evs:
            e["repo"] = self.repo_of(e["cwd"])
        by_session = defaultdict(Counter)
        for e in evs:
            if e["repo"]:
                by_session[e["session"]][e["repo"]] += 1
        for e in evs:
            if not e["repo"] and by_session[e["session"]]:
                e["repo"] = by_session[e["session"]].most_common(1)[0][0]
            e["project"] = projects.repo(e["repo"]) or projects.workspace(e["ws"])
        return evs

    def describe(self, events):
        prompts, seen = [], set()
        dirs = Counter()
        for ev in events:
            if ev.get("cwd"):
                dirs[task_dir(ev["cwd"]) or ev["repo"]] += 1
            txt = prompt_text(ev["text"]) if ev["human"] else None
            if txt and txt not in seen:
                seen.add(txt)
                where = task_dir(ev["cwd"]) or ev["repo"] or "~/projects"
                prompts.append(f"{ev['t']:%H:%M} [{where}] {txt}")
        return dict(prompts=prompts[:MAX_PROMPTS], n_prompts=len(prompts),
                    dirs=[d for d, _ in dirs.most_common(6) if d])

    def collect(self, frm, to):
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
