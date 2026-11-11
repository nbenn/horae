"""Sources built on the ingest format (horae/ingest.py, docs/plugins.md).

A `StreamSource` only produces documents; horae stores them, removes
duplicates, maps evidence to projects, turns the documents into the signals
of `Source` and decides what the AI step sees. Two hooks:

  fetch(frm, to)  documents for a date range (ISO dates), called by
                  `python -m horae collect`; they are validated and stored as
                  data/raw/<name>/<frm>_<to>.jsonl.gz
  read()          documents derived from local files at read time; by default
                  the stored ones

Built-in types:
  command  runs an external program (any language) that prints documents as
           JSON Lines on stdout:
             command = ["my-collector", "--since", "{from}", "--until", "{to}"]
           ({from} and {to} are replaced by the range's dates)
  jsonl    reads *.jsonl / *.jsonl.gz files dropped into a folder (`path`,
           default data/raw/<name>/), e.g. manual exports or files other
           tools push into it; nothing to collect

Common options:
  llm  what the AI step may see of this source's evidence: "none", "summary"
       (default: number of events, repos and workspaces) or "full" (also the
       labels). `data` payloads are never sent; a document's own `llm` can
       only lower the level.
"""

import glob
import gzip
import os
import subprocess
from collections import Counter
from datetime import timedelta

from .. import ingest
from ..blocks import TZ
from . import Source

MAX_LABELS = 25


def _open(path):
    return gzip.open(path, "rt", encoding="utf-8") if path.endswith(".gz") else open(path, encoding="utf-8")


def merge(intervals, gap=timedelta(0)):
    out = []
    for s, e in sorted(intervals):
        if out and s - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


class StreamSource(Source):
    def __init__(self, name, **opts):
        super().__init__(name, **opts)
        self.llm = opts.get("llm", "summary")
        if self.llm not in ingest.LLM_LEVELS:
            raise ValueError(f"source '{name}': llm must be one of {', '.join(ingest.LLM_LEVELS)}")
        self._docs = None

    # --- hooks for plugins --------------------------------------------------

    def fetch(self, frm, to):
        raise NotImplementedError(f"source '{self.name}' has nothing to collect")

    def read(self):
        return self.stored()

    # --- storage --------------------------------------------------------------

    def files(self):
        """Stored snapshots, oldest first (so newer documents with the same
        id override older ones)."""
        d = self.raw()
        fs = glob.glob(os.path.join(d, "*.jsonl")) + glob.glob(os.path.join(d, "*.jsonl.gz"))
        return sorted(fs, key=lambda f: (os.path.getmtime(f), f))

    def stored(self):
        out = []
        for f in self.files():
            with _open(f) as fh:
                out += ingest.parse_lines(fh, where=f)
        return out

    def store(self, docs, frm, to):
        docs = [ingest.parse(d) for d in docs]  # all valid before anything is written
        os.makedirs(self.raw(), exist_ok=True)
        out = self.raw(f"{frm}_{to}.jsonl.gz")
        tmp = out + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            for d in docs:
                f.write(ingest.dump(d) + "\n")
        os.replace(tmp, out)
        return out, len(docs)

    def collect(self, frm, to):
        out, n = self.store(self.fetch(frm, to), frm, to)
        print(out, n, "documents")

    def documents(self):
        """All documents, validated and deduplicated (cached per instance;
        sources are loaded afresh for every pass)."""
        if self._docs is None:
            seen = {}
            for d in self.read():
                d = ingest.parse(d)
                k = d.key()
                seen.pop(k, None)   # re-insert: a later duplicate wins and keeps its place
                seen[k] = d
            self._docs = list(seen.values())
        return self._docs

    def of(self, kind):
        return [d for d in self.documents() if d.kind == kind]

    # --- signals --------------------------------------------------------------

    def evidence(self, projects):
        out = []
        for d in self.of("evidence"):
            if d.project:
                pid = d.project
            else:
                pid = (projects.repo(d.repo) if d.repo else None) or \
                    (projects.workspace(d.workspace) if d.workspace else None)
            level = min(self.llm, d.llm or self.llm, key=ingest.LLM_LEVELS.index)
            out.append(dict(t=d.t.astimezone(TZ), source=self.name, project=pid,
                            repo=d.repo.split("/")[-1] if d.repo else None,
                            workspace=d.workspace, label=d.label, llm=level))
        return out

    def describe(self, events):
        """Centrally enforced privacy: level "none" shows nothing, "summary"
        counts and where, "full" also the labels."""
        evs = [e for e in events if e.get("llm", "none") != "none"]
        if not evs:
            return {}
        repos = Counter(e["repo"] for e in evs if e.get("repo"))
        spaces = Counter(e["workspace"] for e in evs if e.get("workspace"))
        out = dict(n_events=len(evs), repos=[r for r, _ in repos.most_common(6)],
                   workspaces=[w for w, _ in spaces.most_common(6)])
        labels, seen = [], set()
        for e in evs:
            if e["llm"] == "full" and e.get("label") and e["label"] not in seen:
                seen.add(e["label"])
                labels.append(f"{e['t']:%H:%M} {' '.join(e['label'].split())[:240]}")
        if labels:
            out["labels"] = labels[:MAX_LABELS]
            out["n_labels"] = len(labels)
        return {self.name: {k: v for k, v in out.items() if v}}

    def meetings(self):
        return [dict(start=d.start.astimezone(TZ), end=d.end.astimezone(TZ), summary=d.summary,
                     all_day=d.all_day, busy=d.busy, my_status=d.my_status, status=d.status)
                for d in self.of("meeting")]

    def calls(self):
        return [dict(start=d.start.astimezone(TZ), end=d.end.astimezone(TZ), topic=d.topic,
                     participants=d.participants)
                for d in self.of("call")]

    def notes(self):
        return [dict(start=d.start, end=d.end, time=d.time, text=d.text) for d in self.of("note")]

    def presence(self, lo, hi, gap):
        ps = [d for d in self.of("presence") if d.end > lo and d.start < hi]
        if not ps:
            return None
        covered = (max(min(d.start for d in ps), lo), min(max(d.end for d in ps), hi))
        active = [(max(d.start, lo), min(d.end, hi)) for d in ps if d.active]
        return dict(covered=covered, sessions=merge([x for x in active if x[1] > x[0]], gap))


class CommandSource(StreamSource):
    """An external collector: `command` prints documents as JSON Lines."""

    def fetch(self, frm, to):
        cmd = self.opts.get("command")
        if not cmd or not isinstance(cmd, list):
            raise ValueError(f"source '{self.name}': `command` must be a list, "
                             f'e.g. ["my-collector", "{{from}}", "{{to}}"]')
        argv = [str(a).replace("{from}", frm).replace("{to}", to) for a in cmd]
        res = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                             timeout=self.opts.get("timeout", 600))
        if res.returncode:
            err = res.stderr.strip().splitlines()[-5:]
            raise RuntimeError(f"source '{self.name}': {argv[0]} exited with {res.returncode}"
                               + (":\n" + "\n".join(err) if err else ""))
        return ingest.parse_lines(res.stdout.splitlines(), where=f"output of {argv[0]}")


class JsonlSource(StreamSource):
    """Documents in *.jsonl(.gz) files in a folder (`path`)."""

    def raw(self, *parts):
        p = self.opts.get("path")
        return os.path.join(p, *parts) if p else super().raw(*parts)

    def collect(self, frm, to):
        raise NotImplementedError(f"source '{self.name}' reads files dropped into {self.raw()}")
