"""GitHub activity of a user: commits, PRs and issues opened, merges, reviews
and comments, with their titles.

Collected over the GitHub API (GraphQL search, plus the REST commit search for
commits outside PRs; the events API only reaches back ~300 events) into
data/raw/<name>/<login>-FROM_TO.jsonl.gz, one object per line with keys ts,
kind, repo, number, title, url (and sha for commits).

Records: `work`, type = the kind (commit, pr_opened, pr_review, ...), text =
the title, subject repo and topic (#number). The AI step sees titles by
default (llm = "full").

Options:
  login         the GitHub user
  token_secret  name of the secret holding an API token. Without one (or if
                the secret is missing), the token of an existing `gh` login
                is used (`gh auth token`) when `gh` is installed. Scopes: a
                classic token with `repo` (`public_repo` if all your work is
                public), authorized for SSO in organizations that enforce it;
                a fine-grained token only finds activity in the repositories
                it can read (Metadata, Contents, Issues, Pull requests: read).
  api_url       REST API root, for GitHub Enterprise Server
                "https://HOST/api/v3" (default "https://api.github.com"); the
                GraphQL endpoint is derived from it.
"""

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta

from ..blocks import parse_ts
from ..ingest import Record, Subject
from ..secrets import get as get_secret
from . import Source

API = "https://api.github.com"

QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 20, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      ... on Issue {
        number title url createdAt author { login }
        repository { nameWithOwner }
        comments(last: 50) { nodes { createdAt author { login } } }
      }
      ... on PullRequest {
        number title url createdAt mergedAt author { login }
        mergedBy { login }
        repository { nameWithOwner }
        comments(last: 50) { nodes { createdAt author { login } } }
        reviews(last: 50) {
          nodes {
            submittedAt state author { login }
            comments(first: 30) { nodes { createdAt author { login } } }
          }
        }
        commits(last: 100) {
          nodes { commit { oid authoredDate committedDate
            authors(first: 5) { nodes { user { login } } } } }
        }
      }
    }
  }
}
"""

RETRIES = 6           # attempts per request on rate limits and server errors
MAX_WAIT = 15 * 60    # give up rather than wait longer than this for a reset
sleep = time.sleep    # replaced in the tests


class GitHubError(RuntimeError):
    pass


def graphql_url(api_url):
    api_url = api_url.rstrip("/")
    if api_url.endswith("/api/v3"):          # GitHub Enterprise Server
        return api_url[:-len("v3")] + "graphql"
    return api_url + "/graphql"


def gh_token(api_url):
    """The token of an existing `gh` login, None without `gh` or a login."""
    if not shutil.which("gh"):
        return None
    args = ["gh", "auth", "token"]
    host = urllib.parse.urlsplit(api_url).hostname
    if host and host != "api.github.com":
        args += ["--hostname", host]
    res = subprocess.run(args, capture_output=True, text=True)
    return (res.stdout.strip() or None) if res.returncode == 0 else None


class Client:
    """Minimal GitHub API client: GraphQL and REST GET, with retries on rate
    limits (primary: wait for the reset; secondary: Retry-After or back off)
    and server errors. Failures raise GitHubError; the token never appears in
    a message."""

    def __init__(self, token, api_url=API):
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.graphql_url = graphql_url(self.api_url)

    def request(self, url, body=None):
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/vnd.github+json",
                   "User-Agent": "horae"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        what = "GraphQL" if body is not None else urllib.parse.urlsplit(url).path
        backoff = 60
        for attempt in range(RETRIES):
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if body is not None else "GET")
            try:
                with urllib.request.urlopen(req, timeout=60) as res:
                    out = json.load(res)
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                wait = self.wait_for(e.code, e.headers, text, backoff)
                if wait is None or attempt == RETRIES - 1:
                    raise GitHubError(f"GitHub {what}: {e.code} {message(text)}") from None
                backoff *= 2
                sleep(wait)
                continue
            except urllib.error.URLError as e:
                raise GitHubError(f"GitHub {what}: {e.reason}") from None
            if body is not None and out.get("errors"):
                errs = out["errors"]
                if any(x.get("type") == "RATE_LIMITED" for x in errs) and attempt < RETRIES - 1:
                    sleep(backoff)
                    backoff *= 2
                    continue
                raise GitHubError("GitHub GraphQL: " + "; ".join(
                    x.get("message", str(x)) for x in errs))
            return out
        raise GitHubError(f"GitHub {what}: still rate limited after {RETRIES} attempts")

    @staticmethod
    def wait_for(code, headers, text, backoff):
        """Seconds to wait before retrying, None if the error is final."""
        if code >= 500:
            return min(backoff, 30)
        if code not in (403, 429):
            return None
        if headers.get("Retry-After"):                     # secondary limit
            return int(headers["Retry-After"])
        if headers.get("X-RateLimit-Remaining") == "0":    # primary limit
            reset = int(headers.get("X-RateLimit-Reset", 0))
            wait = max(reset - time.time(), 0) + 1
            if wait > MAX_WAIT:
                raise GitHubError(f"GitHub: rate limit exhausted until "
                                  f"{datetime.fromtimestamp(reset, UTC):%H:%M} UTC")
            return wait
        if "secondary rate limit" in text.lower() or code == 429:
            return backoff
        return None                                        # e.g. bad scopes

    def graphql(self, query, **variables):
        return self.request(self.graphql_url, dict(query=query, variables=variables))["data"]

    def get(self, path, **params):
        return self.request(f"{self.api_url}/{path.lstrip('/')}?"
                            + urllib.parse.urlencode(params))


def message(text):
    try:
        return json.loads(text).get("message", text)
    except (ValueError, AttributeError):
        return text[:200]


def weeks(start, end):
    d = start
    while d <= end:
        yield d, min(d + timedelta(days=6), end)
        d += timedelta(days=7)


def search_items(api, login, start, end):
    seen = {}
    for a, b in weeks(start, end):
        q = f"involves:{login} updated:{a}..{b}"
        after = None
        while True:
            res = api.graphql(QUERY, q=q, after=after)["search"]
            for n in res["nodes"]:
                if n:
                    seen[n["url"]] = n
            if not res["pageInfo"]["hasNextPage"]:
                break
            after = res["pageInfo"]["endCursor"]
    return seen.values()


def login_of(x):
    return (x or {}).get("login")


def item_events(n, login):
    base = dict(repo=n["repository"]["nameWithOwner"], number=n["number"],
                title=n["title"], url=n["url"])
    pr = n["__typename"] == "PullRequest"
    kind = "pr" if pr else "issue"
    if login_of(n["author"]) == login:
        yield dict(base, ts=n["createdAt"], kind=f"{kind}_opened")
    for c in n["comments"]["nodes"]:
        if login_of(c["author"]) == login:
            yield dict(base, ts=c["createdAt"], kind=f"{kind}_comment")
    if not pr:
        return
    if n.get("mergedAt") and login_of(n.get("mergedBy")) == login:
        yield dict(base, ts=n["mergedAt"], kind="pr_merged")
    for r in n["reviews"]["nodes"]:
        if login_of(r["author"]) != login:
            continue
        if r["submittedAt"]:
            yield dict(base, ts=r["submittedAt"], kind="pr_review",
                       state=r["state"])
        for c in r["comments"]["nodes"]:
            yield dict(base, ts=c["createdAt"], kind="pr_review_comment")
    for c in n["commits"]["nodes"]:
        c = c["commit"]
        authors = {login_of(a["user"]) for a in c["authors"]["nodes"]}
        if login in authors:
            yield dict(base, ts=c["authoredDate"], kind="commit",
                       sha=c["oid"], committed=c["committedDate"])


def direct_commits(api, login, start, end):
    # commits on default branches that may not belong to any PR; the search
    # API returns at most 1000 results (10 pages) per query
    for a, b in weeks(start, end):
        page = 1
        while True:
            res = api.get("search/commits", q=f"author:{login} author-date:{a}..{b}",
                          per_page=100, page=page)
            for c in res["items"]:
                yield dict(ts=c["commit"]["author"]["date"], kind="commit",
                           sha=c["sha"], repo=c["repository"]["full_name"],
                           title=c["commit"]["message"].split("\n")[0],
                           url=c["html_url"], number=None)
            if len(res["items"]) < 100 or page == 10:
                break
            page += 1


class GitHub(Source):
    default_llm = "full"
    roles = {"work"}

    def convert(self):
        """One `work` record per event; ids in the shared `commit:` and
        `issue:` namespaces, so another source reporting the same commit
        counts once."""
        for _, line in self.raw.lines("*.jsonl.gz"):
            e = json.loads(line)
            if e["kind"] == "commit" and e.get("sha"):
                rid = f"commit:{e['repo']}:{e['sha']}"
            else:
                rid = f"issue:{e['repo']}#{e.get('number')}:{e['kind']}:{e['ts']}"
            yield Record(id=rid, start=parse_ts(e["ts"]), type=e["kind"], role="work",
                         text=e.get("title"),
                         subject=Subject(repo=e["repo"],
                                         topic=f"#{e['number']}" if e.get("number") else None),
                         data=dict(url=e.get("url")))

    def client(self):
        api_url = self.opts.get("api_url", API)
        name = self.opts.get("token_secret")
        token = (get_secret(name) if name else None) or gh_token(api_url)
        if not token:
            raise GitHubError(
                f"source '{self.name}': no GitHub token"
                + (f" (secret {name!r} not found" if name else " (no token_secret set")
                + ", and no `gh` login to fall back on)")
        return Client(token, api_url)

    def fetch(self, frm, to):
        login = self.opts["login"]
        api = self.client()
        start, end = date.fromisoformat(frm), date.fromisoformat(to)
        lo, hi = start.isoformat(), (end + timedelta(days=1)).isoformat()
        events, shas = [], set()
        for n in search_items(api, login, start, end):
            for e in item_events(n, login):
                events.append(e)
                shas.add(e.get("sha"))
        for e in direct_commits(api, login, start, end):
            if e["sha"] not in shas:
                events.append(e)
                shas.add(e["sha"])
        # normalise timestamps to UTC ISO strings and keep only the requested range
        for e in events:
            t = datetime.fromisoformat(e["ts"].replace("Z", "+00:00"))
            e["ts"] = t.astimezone(UTC).isoformat()
        events = sorted((e for e in events if lo <= e["ts"][:10] < hi),
                        key=lambda e: e["ts"])
        out = self.raw.write(f"{login}-{frm}_{to}.jsonl.gz",
                             "".join(json.dumps(e) + "\n" for e in events))
        print(out, len(events), "events")
