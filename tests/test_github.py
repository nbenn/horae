"""The GitHub source against recorded API responses (tests/github_replay.json):
no network, no `gh`."""

import io
import json
import os
import urllib.error
import urllib.parse
from datetime import date

import pytest

from horae.sources import github, instantiate

REPLAY = json.load(open(os.path.join(os.path.dirname(__file__), "github_replay.json")))
NAME = "github-replay"  # its own raw namespace, apart from the shared world's `github`


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(url, code, body, headers=None):
    return urllib.error.HTTPError(url, code, "error", headers or {},
                                  io.BytesIO(json.dumps(body).encode()))


class Replay:
    """Stands in for urllib.request.urlopen: answers from the recording, or
    first raises the queued `errors` (one per request)."""

    def __init__(self, errors=()):
        self.errors = list(errors)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        if self.errors:
            err = self.errors.pop(0)
            if isinstance(err, Exception):
                raise err
            return Response(json.dumps(err).encode())
        url = urllib.parse.urlsplit(req.full_url)
        if req.data is not None:
            assert url.path.endswith("/graphql") and req.get_method() == "POST"
            v = json.loads(req.data)["variables"]
            body = REPLAY["graphql"][f"{v['q']} after={v['after'] or ''}"]
        else:
            body = REPLAY["rest"][f"{url.path.removeprefix('/api/v3')}?"
                                  f"{urllib.parse.unquote_plus(url.query)}"]
        return Response(json.dumps(body).encode())


@pytest.fixture
def replay(monkeypatch):
    def use(errors=()):
        r = Replay(errors)
        monkeypatch.setattr(github.urllib.request, "urlopen", r)
        return r

    waits = []
    monkeypatch.setattr(github, "sleep", waits.append)
    monkeypatch.setattr(github.shutil, "which", lambda cmd: None)  # no gh here
    monkeypatch.setenv("HORAE_SECRET_GITHUB_TOKEN", "t0ken")
    use.waits = waits
    return use


@pytest.fixture
def source(store):
    yield instantiate("github", NAME, login="octocat", token_secret="github-token")
    for n in store.blob_names(f"raw/{NAME}", "*"):
        store.delete_blob(f"raw/{NAME}", n)


def test_fetch_replays_search_and_commits(replay, source, capsys):
    r = replay()
    source.fetch("2026-03-02", "2026-03-10")
    assert len(r.requests) == 5  # 2 + 1 GraphQL pages, 2 commit searches
    assert all(q.get_header("Authorization") == "Bearer t0ken" for q in r.requests)
    events = [json.loads(line) for _, line in source.raw.lines("*.jsonl.gz")]
    assert [(e["ts"], e["kind"], e["repo"], e.get("number")) for e in events] == [
        ("2026-03-03T12:00:00+00:00", "issue_comment", "acme/parser", 9),
        ("2026-03-04T15:15:00+00:00", "commit", "acme/parser", None),
        ("2026-03-05T08:30:00+00:00", "commit", "acme/api", 3),  # once, via the PR
        ("2026-03-05T09:00:00+00:00", "pr_opened", "acme/api", 3),
        ("2026-03-09T13:59:00+00:00", "pr_review_comment", "acme/parser", 7),
        ("2026-03-09T14:00:00+00:00", "pr_review", "acme/parser", 7),
        ("2026-03-09T15:00:00+00:00", "pr_merged", "acme/parser", 7),
    ]
    assert events[1]["title"] == "Fix typo in README" and events[1]["sha"] == "d1d1d1"
    assert source.raw.names() == ["octocat-2026-03-02_2026-03-10.jsonl.gz"]
    # the snapshot format is unchanged: convert() reads it as before
    recs = list(source.convert())
    assert {r.id for r in recs} >= {"commit:acme/api:c1c1c1", "commit:acme/parser:d1d1d1"}
    assert next(r for r in recs if r.type == "pr_merged").subject.topic == "#7"
    assert "7 events" in capsys.readouterr().out


def test_secondary_rate_limit_backs_off(replay, source):
    url = "https://api.github.com/graphql"
    r = replay([
        http_error(url, 403, {"message": "You have exceeded a secondary rate limit."},
                   {"Retry-After": "7"}),
        http_error(url, 403, {"message": "You have exceeded a secondary rate limit."}),
        http_error(url, 502, {"message": "Bad gateway"}),
        {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]},
    ])
    source.fetch("2026-03-02", "2026-03-10")
    assert replay.waits == [7, 120, 30, 480]  # Retry-After, then doubling (5xx capped)
    assert len(r.requests) == 4 + 5


def test_primary_rate_limit_waits_for_reset(replay, source, monkeypatch):
    monkeypatch.setattr(github.time, "time", lambda: 1000.0)
    url = "https://api.github.com/graphql"
    replay([http_error(url, 403, {"message": "API rate limit exceeded"},
                       {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1060"})])
    source.fetch("2026-03-02", "2026-03-10")
    assert replay.waits == [61]
    replay([http_error(url, 429, {"message": "API rate limit exceeded"},
                       {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "99999"})])
    with pytest.raises(github.GitHubError, match="rate limit exhausted"):
        source.fetch("2026-03-02", "2026-03-10")


def test_errors_raise_without_the_token(replay, source):
    url = "https://api.github.com/graphql"
    replay([http_error(url, 401, {"message": "Bad credentials"})])
    with pytest.raises(github.GitHubError, match="401 Bad credentials") as e:
        source.fetch("2026-03-02", "2026-03-10")
    assert "t0ken" not in str(e.value)
    replay([{"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs repo"}]}])
    with pytest.raises(github.GitHubError, match="needs repo"):
        source.fetch("2026-03-02", "2026-03-10")
    replay([urllib.error.URLError("no route")])
    with pytest.raises(github.GitHubError, match="no route"):
        source.fetch("2026-03-02", "2026-03-10")
    assert source.raw.names() == []


def test_token_from_gh_login(replay, source, monkeypatch):
    calls = []

    def run(args, **kw):
        calls.append(args)
        return github.subprocess.CompletedProcess(args, 0, "gh-t0ken\n", "")

    monkeypatch.delenv("HORAE_SECRET_GITHUB_TOKEN")
    monkeypatch.setattr(github.shutil, "which", lambda cmd: "/usr/bin/gh")
    monkeypatch.setattr(github.subprocess, "run", run)
    r = replay()
    source.fetch("2026-03-02", "2026-03-10")
    assert calls == [["gh", "auth", "token"]]
    assert r.requests[0].get_header("Authorization") == "Bearer gh-t0ken"


def test_no_token_and_no_gh(replay, source, monkeypatch):
    monkeypatch.delenv("HORAE_SECRET_GITHUB_TOKEN")
    r = replay()
    with pytest.raises(github.GitHubError, match="secret 'github-token' not found"):
        source.fetch("2026-03-02", "2026-03-10")
    assert r.requests == []


def test_enterprise_api_url(replay, store, monkeypatch):
    calls = []
    monkeypatch.setattr(github.shutil, "which", lambda cmd: "/usr/bin/gh")
    monkeypatch.setattr(github.subprocess, "run", lambda args, **kw: calls.append(args)
                        or github.subprocess.CompletedProcess(args, 0, "ghe\n", ""))
    s = instantiate("github", NAME, login="octocat", api_url="https://git.example/api/v3/")
    r = replay()
    try:
        s.fetch("2026-03-02", "2026-03-10")
    finally:
        for n in store.blob_names(f"raw/{NAME}", "*"):
            store.delete_blob(f"raw/{NAME}", n)
    assert calls == [["gh", "auth", "token", "--hostname", "git.example"]]
    assert {urllib.parse.urlsplit(q.full_url).path for q in r.requests} == {
        "/api/graphql", "/api/v3/search/commits"}
    assert github.graphql_url("https://api.github.com") == "https://api.github.com/graphql"


def test_weeks_cover_the_range():
    assert list(github.weeks(date(2026, 3, 2), date(2026, 3, 10))) == [
        (date(2026, 3, 2), date(2026, 3, 8)), (date(2026, 3, 9), date(2026, 3, 10))]
