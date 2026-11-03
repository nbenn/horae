"""Settings and the project mapping.

Personal configuration lives in git-ignored files in `config/` (or the
directory named by HORAE_CONFIG); the repository only carries the
`*.example.*` templates:

  horae.toml        timezone, billing backend, storage, AI, data sources
  projects.toml     activity signals -> billing projects (lists)
  ai-conventions.md how you book time, passed to the AI step (optional;
                    template: horae/ai/conventions.md)
"""

import os
import subprocess
import tomllib
from fnmatch import fnmatch
from functools import cache
from zoneinfo import ZoneInfo

CONFIG_DIR = os.environ.get("HORAE_CONFIG", "config")


def path(name):
    return os.path.join(CONFIG_DIR, name)


@cache
def settings():
    p = path("horae.toml")
    if not os.path.exists(p):
        raise RuntimeError(f"{p} not found; copy config/horae.example.toml and adapt it")
    with open(p, "rb") as f:
        return tomllib.load(f)


def data_dir(*parts):
    return os.path.join(settings().get("data_dir", "data"), *parts)


@cache
def tz():
    return ZoneInfo(settings().get("timezone", "UTC"))


def keychain(service):
    """A secret from the macOS Keychain, None if missing."""
    try:
        return subprocess.check_output(
            ["security", "find-generic-password", "-s", service, "-w"],
            text=True, stderr=subprocess.DEVNULL).strip()
    except subprocess.CalledProcessError:
        return None


class Projects:
    """Billing projects and the patterns mapping activity to them.

    Each project has a `name`, the billing backend's `list` id and pattern
    lists (shell-style globs, case-insensitive) per signal: `repos`,
    `workspaces`, `calendar`; optionally a `task_hint` for meetings."""

    def __init__(self, file=None):
        with open(file or path("projects.toml"), "rb") as f:
            self.p = tomllib.load(f)["projects"]

    def _match(self, key, value):
        value = value.lower()
        for pid, p in self.p.items():
            for pat in p.get(key, []):
                pat = pat.lower()
                if fnmatch(value, pat):
                    return pid
                # bare repo names (from agent cwds) against owner/name patterns
                if (key == "repos" and "/" not in value and "/" in pat
                        and pat.split("/")[-1] != "*"
                        and fnmatch(value, pat.split("/")[-1])):
                    return pid
        return None

    def repo(self, repo):
        return self._match("repos", repo) if repo else None

    def workspace(self, ws):
        return self._match("workspaces", ws)

    def calendar(self, title):
        return self._match("calendar", title)

    def list_id(self, pid):
        return self.p[pid]["list"] if pid in self.p else None

    def by_list(self, list_id):
        return next((k for k, v in self.p.items() if v["list"] == list_id), None)
