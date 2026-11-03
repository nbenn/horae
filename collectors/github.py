"""Collect timestamped GitHub activity of a user for a date range.

Emits one JSON object per line with keys ts, kind, repo, number, title, url
(and sha for commits). Uses the gh CLI for authentication.

Usage: python3 collectors/github.py LOGIN FROM TO OUT.jsonl.gz
       (FROM/TO as YYYY-MM-DD, inclusive)
"""

import gzip
import json
import subprocess
import sys
from datetime import date, timedelta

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


def main(login, start, end, out):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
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
    from datetime import datetime, timezone
    for e in events:
        t = datetime.fromisoformat(e["ts"].replace("Z", "+00:00"))
        e["ts"] = t.astimezone(timezone.utc).isoformat()
    events = sorted((e for e in events if lo <= e["ts"][:10] < hi),
                    key=lambda e: e["ts"])
    with gzip.open(out, "wt") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    print(len(events), "events")


if __name__ == "__main__":
    main(*sys.argv[1:])
