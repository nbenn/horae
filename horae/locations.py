"""Locations: where a file-based source reads its files from.

A location is a plain path (the default, no extra dependencies), or a URL
read through fsspec, with the protocol's dependencies as optional extras:

  ~/.claude/projects            a local folder (or a volume mounted read-only
  file:///srv/claude/projects   into a container)
  sftp://host/~/.claude/projects
                                over ssh: `host` may be an alias from
                                ~/.ssh/config (HostName, User, Port,
                                IdentityFile, ProxyCommand are honoured);
                                keys come from the ssh agent or ~/.ssh.
                                pip install 'horae[sftp]'
  s3://bucket/prefix            pip install 'horae[s3]'; credentials as
                                usual for AWS (environment, ~/.aws) or
                                from secrets, see below
  https://host/dir/             a directory index; pip install 'horae[http]'
  ftp://host/dir, memory://...  anything else fsspec knows;
                                pip install 'horae[remote]'

In horae.toml a location is that string, or a table when it needs options:

  { url = "s3://bucket/claude", options = { endpoint_url = "https://..." },
    secrets = { key = "s3-key-id", secret = "s3-secret-key" } }

`options` are passed to the fsspec filesystem; `secrets` maps option names
to names of secrets, read from the configured provider (horae.secrets).
Credentials never go into the URL itself (a password in it is refused).

Sources use locations through Source.locations() and Source.changes()
(horae/sources/__init__.py), which only hand out files that are new or
changed since the last run.
"""

import fnmatch
import os
from urllib.parse import urlsplit

EXTRAS = {"sftp": "sftp", "ssh": "sftp", "s3": "s3", "s3a": "s3", "http": "http", "https": "http"}


def _sig(info):
    """What tells a file changed: size plus ETag, else modification time."""
    for k in ("ETag", "etag", "mtime", "LastModified", "last_modified", "modified", "created"):
        if info.get(k) is not None:
            v = info[k]
            return [info.get("size"), v if isinstance(v, int | float | str) else str(v)]
    return [info.get("size"), None]


class Location:
    """Files below one root: `files(pattern)` lists them, `open(rel)` reads
    one. Paths handed out are relative to the root, with "/" separators."""

    def __init__(self, spec):
        if isinstance(spec, str):
            spec = dict(url=spec)
        spec = dict(spec)
        self.url = spec.pop("url", None) or spec.pop("path", None)
        if not self.url:
            raise ValueError("location: needs a url (or a path)")
        self.options = dict(spec.pop("options", {}))
        self.secrets = dict(spec.pop("secrets", {}))
        if spec:
            raise ValueError(f"location {self.url!r}: unknown keys {', '.join(sorted(spec))}")
        u = urlsplit(self.url)
        self.protocol = u.scheme if len(u.scheme) > 1 else ""  # C:\... is a path
        if u.password:
            raise ValueError(f"location {self.redacted}: put credentials in secrets, not the URL")
        self.local = self.protocol in ("", "file")
        self._fs = None

    @property
    def redacted(self):
        u = urlsplit(self.url)
        return self.url.replace(u.netloc, u.hostname or "") if u.password else self.url

    def __repr__(self):
        return f"Location({self.redacted!r})"

    # --- the filesystem ---------------------------------------------------------

    @property
    def root(self):
        if self.local:
            p = urlsplit(self.url).path if self.protocol == "file" else self.url
            return os.path.abspath(os.path.expanduser(p))
        self.fs  # noqa: B018 (connects, and sets _root)
        return self._root

    @property
    def fs(self):
        if self._fs is None and not self.local:
            self._fs, self._root = self._connect()
        return self._fs

    def _options(self):
        from . import secrets
        opts = dict(self.options)
        for opt, name in self.secrets.items():
            opts[opt] = secrets.require(name)
        return opts

    def _connect(self):
        try:
            import fsspec
        except ImportError:
            extra = EXTRAS.get(self.protocol, "remote")
            raise RuntimeError(f"location {self.redacted} needs fsspec: "
                               f"pip install 'horae[{extra}]'") from None
        if self.protocol in ("sftp", "ssh"):
            return _sftp(self.url, self._options())
        try:
            fs, path = fsspec.core.url_to_fs(self.url, **self._options())
        except ImportError as e:
            extra = EXTRAS.get(self.protocol, "remote")
            raise RuntimeError(f"location {self.redacted}: {e} (pip install 'horae[{extra}]')") from None
        return fs, path.rstrip("/")

    # --- reading ------------------------------------------------------------------

    def files(self, pattern="*"):
        """{relative path: signature} of the files matching `pattern` (a glob
        on the relative path; `*` also matches "/"), in path order."""
        out = {}
        if self.local:
            root = self.root
            for d, dirs, fs in os.walk(root):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                for f in fs:
                    p = os.path.join(d, f)
                    rel = os.path.relpath(p, root).replace(os.sep, "/")
                    if fnmatch.fnmatchcase(rel, pattern):
                        st = os.stat(p)
                        out[rel] = [st.st_size, st.st_mtime_ns]
        else:
            fs, root = self.fs, self.root
            for p, info in fs.find(root, detail=True).items():
                if info.get("type", "file") != "file":
                    continue
                rel = p[len(root):].lstrip("/") if p.startswith(root) else p
                if fnmatch.fnmatchcase(rel, pattern):
                    out[rel] = _sig(info)
        return dict(sorted(out.items()))

    def open(self, rel):
        """A binary file object for `rel` (a path from files())."""
        if self.local:
            return open(os.path.join(self.root, rel), "rb")
        return self.fs.open(f"{self.root}/{rel}", "rb")


# --- sftp, with ~/.ssh/config ------------------------------------------------------

def _sftp(url, opts):
    """An fsspec SFTP filesystem for `url`, set up like `ssh` would: host
    aliases from ~/.ssh/config, the user's known hosts (unknown host keys
    are refused unless StrictHostKeyChecking is off for the host), "none"
    authentication first (servers behind an authenticating tunnel, such as
    Coder workspaces, accept it), then keys from the agent and ~/.ssh."""
    import getpass

    import paramiko
    from fsspec.implementations.sftp import SFTPFileSystem

    u = urlsplit(url)
    alias = u.hostname
    cfg = paramiko.SSHConfig()
    path = os.path.expanduser("~/.ssh/config")
    if os.path.exists(path):
        cfg = paramiko.SSHConfig.from_path(path)
    h = cfg.lookup(alias)
    host = h.get("hostname", alias)
    port = u.port or int(h.get("port", 22))
    kw = dict(port=port, username=u.username or h.get("user") or getpass.getuser())
    if h.get("identityfile"):
        kw["key_filename"] = [os.path.expanduser(f) for f in h["identityfile"]]
    proxy = h.get("proxycommand")
    proxy = None if not proxy or proxy.lower() == "none" else proxy
    strict = h.get("stricthostkeychecking", "ask").lower()
    known = h.get("userknownhostsfile", "~/.ssh/known_hosts").split()[0]

    class SFTP(SFTPFileSystem):
        def _connect(self):
            c = self.client = paramiko.SSHClient()
            c.load_system_host_keys()
            k = os.path.expanduser(known)
            if k != "/dev/null" and os.path.exists(k):
                c.load_host_keys(k)
            policy = (paramiko.AutoAddPolicy() if strict in ("no", "off", "false", "accept-new")
                      else paramiko.RejectPolicy())
            c.set_missing_host_key_policy(policy)
            args = {k: v for k, v in self.ssh_kwargs.items() if k != "sock"}
            t = c._transport = paramiko.Transport(paramiko.ProxyCommand(proxy) if proxy
                                                  else (self.host, port))  # the policies log through it
            try:
                t.start_client(timeout=args.get("timeout"))
                key, name = t.get_remote_server_key(), self.host if port == 22 else f"[{self.host}]:{port}"
                have = c.get_host_keys().lookup(name)
                if have is None or key.get_name() not in have:
                    policy.missing_host_key(c, name, key)
                elif have[key.get_name()] != key:
                    raise paramiko.BadHostKeyException(name, key, have[key.get_name()])
                t.auth_none(args["username"])
            except paramiko.BadAuthenticationType:  # needs a key or password
                t.close()
                c._transport = None
                c.connect(self.host, sock=paramiko.ProxyCommand(proxy) if proxy else None, **args)
            except BaseException:
                t.close()
                c._transport = None
                raise
            self.ftp = c.open_sftp()

    fs = SFTP(host, skip_instance_cache=True, **kw, **opts)
    p = u.path or "/"
    if p.startswith("/~"):  # relative to the login directory
        p = fs.ftp.normalize(".") + p[2:]
    return fs, p.rstrip("/") or "/"
