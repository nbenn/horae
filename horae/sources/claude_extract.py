"""Compact event stream from Claude Code transcripts in ~/.claude/projects.

Runs on the machine the agents run on (standalone, stdlib only):
  python3 claude_extract.py OUT.jsonl.gz
Keeps timestamps, session, cwd, branch, prompts (truncated to 300 chars) and
tool names; drops everything else.
"""

import glob
import gzip
import json
import os
import sys

ROOT = os.path.expanduser("~/.claude/projects")
KEEP = ("type", "timestamp", "sessionId", "cwd", "gitBranch", "isSidechain", "agentId")


def text_of(content):
    if isinstance(content, str):
        return dict(text=content[:300])
    if isinstance(content, list):
        txt = [b.get("text", "") for b in content
               if isinstance(b, dict) and b.get("type") == "text"]
        return dict(text=" ".join(txt)[:300]) if txt else dict(tool_result=True)
    return {}


def record(x, f):
    t = x.get("type")
    if t not in ("user", "assistant", "custom-title", "pr-link", "system"):
        return None
    r = {k: x.get(k) for k in KEEP}
    r["file"] = os.path.relpath(f, ROOT)
    if t == "custom-title":
        r["title"] = x.get("customTitle") or x.get("title")
    if t == "pr-link":
        r["pr"] = {k: v for k, v in x.items() if k not in r}
    if t == "user":
        r.update(text_of(x.get("message", {}).get("content")))
    if t == "assistant":
        c = x.get("message", {}).get("content") or []
        r["tools"] = [b.get("name") for b in c if isinstance(b, dict) and b.get("type") == "tool_use"]
    return r


def main(out):
    with gzip.open(out, "wt") as fh:
        for f in glob.glob(os.path.join(ROOT, "**", "*.jsonl"), recursive=True):
            for line in open(f, errors="replace"):
                try:
                    x = json.loads(line)
                except ValueError:
                    continue
                r = record(x, f)
                if r:
                    fh.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
