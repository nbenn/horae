"""Generic sources for plugins outside this repository.

command  runs an external program (any language) that prints records as JSON
         Lines on stdout for a date range:
           command = ["my-collector", "--since", "{from}", "--until", "{to}"]
         ({from} and {to} are replaced by ISO dates). Nothing is stored if it
         exits non-zero or any line is invalid. Options: command, timeout
         (seconds, default 600).
jsonl    reads *.jsonl / *.jsonl.gz files of records dropped or pushed into a
         folder (`path`, default data/records/<name>/), whenever the timeline
         is built; nothing to collect.
"""

import os
import subprocess

from .. import ingest
from . import Source


class Command(Source):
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


class Folder(Source):
    def store_dir(self, *parts):
        p = self.opts.get("path")
        return os.path.join(p, *parts) if p else super().store_dir(*parts)

    def collect(self, frm, to):
        raise NotImplementedError(f"source '{self.name}' reads files dropped into {self.store_dir()}")
