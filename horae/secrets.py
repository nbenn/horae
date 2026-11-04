"""Where tokens and keys come from.

Code asks for a secret by name (`get`, or `require` if it can't go on without
it); the names are set by the options ending in `_secret` in horae.toml.
Configured under `[secrets]` with a `type` (a built-in name from TYPES, or
"package.module:Class"); the default is `keychain` on macOS, else `env`.

  keychain  the macOS Keychain, the name being the service
  command   any secret manager with a CLI; `command` is run without a shell,
            with {name} replaced, and prints the secret. A failing command
            counts as the secret missing.
  env       the environment variable HORAE_SECRET_<NAME>, upper-cased with
            dashes as underscores (`prefix` to change that). Meant for
            containers and CI: subprocesses inherit it.

Never print, log or commit a secret, and keep them out of error messages.
"""

import os
import shlex
import subprocess
import sys
from functools import cache

from .config import settings
from .sources import instantiate


class Secrets:
    """Base class of a secret provider: `get(name)` -> str, None if missing."""

    def __init__(self, **opts):
        self.opts = opts

    def get(self, name):
        raise NotImplementedError


class Env(Secrets):
    def __init__(self, prefix="HORAE_SECRET_", **opts):
        super().__init__(**opts)
        self.prefix = prefix

    def get(self, name):
        return os.environ.get(self.prefix + name.upper().replace("-", "_")) or None


class Command(Secrets):
    def __init__(self, command, **opts):
        super().__init__(**opts)
        self.command = shlex.split(command) if isinstance(command, str) else command

    def get(self, name):
        argv = [arg.replace("{name}", name) for arg in self.command]
        try:
            res = subprocess.run(argv, capture_output=True, text=True)
        except FileNotFoundError:
            raise RuntimeError(f"secrets: command {argv[0]!r} not found") from None
        return (res.stdout.strip() or None) if res.returncode == 0 else None


class Keychain(Command):
    def __init__(self, **opts):
        super().__init__(["security", "find-generic-password", "-s", "{name}", "-w"], **opts)


TYPES = {"keychain": "horae.secrets:Keychain",
         "command": "horae.secrets:Command",
         "env": "horae.secrets:Env"}


@cache
def load():
    opts = dict(settings().get("secrets", {}))
    typ = opts.pop("type", "keychain" if sys.platform == "darwin" else "env")
    return instantiate(TYPES.get(typ, typ), **opts)


def get(name):
    """The secret called `name`, None if missing."""
    return load().get(name)


def require(name):
    """The secret called `name`; raises if missing."""
    value = get(name)
    if not value:
        raise RuntimeError(f"secret {name!r} not found ({type(load()).__name__} provider)")
    return value
