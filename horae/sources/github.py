"""GitHub activity of a user: commits, PRs and issues opened, merges, reviews
and comments, with their titles.

Collected via the gh CLI (search + GraphQL; the events API only reaches back
~300 events) into data/raw/<name>/<login>-FROM_TO.jsonl.gz, one object per
line with keys ts, kind, repo, number, title, url (and sha for commits).

Records: `work`, type = the kind (commit, pr_opened, pr_review, ...), text =
the title, subject repo and topic (#number). The AI step sees titles by
default (llm = "full").

Options:
  login  the GitHub user
"""

import glob
import gzip
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, UTC

from ..blocks import parse_ts
from ..ingest import Record, Subject
from . import Source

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


def gh(*args, input=None):
    res = subprocess.run(["gh", *args], input=input, capture_output=True,
                         text=True)
    if res.returncode:
        sys.exit(f"gh {args[:2]} failed: {res.stderr or res.stdout}")
    return json.loads(res.stdout)


def weeks(start, end):
    d = start
    while d <= end:
        yield d, min(d + timedelta(days=6), end)
        d += timedelta(days=7)


def search_items(login, start, end):
    seen = {}
    for a, b in weeks(start, end):
        q = f"involves:{login} updated:{a}..{b}"
        after = None
        while True:
            args = ["api", "graphql", "-f", f"query={QUERY}", "-f", f"q={q}"]
            if after:
                args += ["-f", f"after={after}"]
            res = gh(*args)["data"]["search"]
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


def direct_commits(login, start, end):
    # commits on default branches that may not belong to any PR
    for a, b in weeks(start, end):
        page = 1
        while True:
            res = gh("api", "-X", "GET", "search/commits",
                     "-f", f"q=author:{login} author-date:{a}..{b}",
                     "-f", "per_page=100", "-f", f"page={page}")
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
        for f in sorted(glob.glob(self.raw("*.jsonl.gz"))):
            for line in gzip.open(f, "rt"):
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

    def fetch(self, frm, to):
        login = self.opts["login"]
        start, end = date.fromisoformat(frm), date.fromisoformat(to)
        lo, hi = start.isoformat(), (end + timedelta(days=1)).isoformat()
        events, shas = [], set()
        for n in search_items(login, start, end):
            for e in item_events(n, login):
                events.append(e)
                shas.add(e.get("sha"))
        for e in direct_commits(login, start, end):
            if e["sha"] not in shas:
                events.append(e)
                shas.add(e["sha"])
        # normalise timestamps to UTC ISO strings and keep only the requested range
        for e in events:
            t = datetime.fromisoformat(e["ts"].replace("Z", "+00:00"))
            e["ts"] = t.astimezone(UTC).isoformat()
        events = sorted((e for e in events if lo <= e["ts"][:10] < hi),
                        key=lambda e: e["ts"])
        os.makedirs(self.raw(), exist_ok=True)
        out = self.raw(f"{login}-{frm}_{to}.jsonl.gz")
        with gzip.open(out, "wt") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        print(out, len(events), "events")
