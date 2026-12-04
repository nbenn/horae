# horae

Semi-automatic time sheets: activity data (agent transcripts, GitHub,
calendar, call records, desktop activity, free-text notes, plugins) is
converted into one record format, harmonized into a timeline and turned into
suggested time blocks, which are reviewed in a week-view web app and submitted to a
billing backend (ClickUp so far) on sign-off.

Personal setup notes, if present, are in `config/AGENTS.local.md`.

## Layout

```
horae/
  config.py          settings (config/horae.toml), project mapping
  secrets.py         secret providers (Secrets base class; Keychain, command, env)
  blocks.py          the half-hour grid and shared block rules (no overlaps)
  conventions.py     structured booking rules (config/conventions.toml)
  drafts.py          week drafts: create, repair, edit, lock; invariants
  ingest.py          the record: the one format sources convert their data into
  sources/           source plugins (Source base class + registry, built-ins,
                     command.py: the generic command/jsonl sources)
  timeline.py        harmonize: records of all sources -> the timeline
  collect.py         ingestion runs (CLI, the app's Refresh, cursors)
  backends/          billing backends (Backend base class; ClickUp)
  storage/           all persistence (Store base class; JSON files, SQLite,
                     PostgreSQL)
  passes/suggest.py  deterministic suggestion pass
  passes/tidy.py     merge/split pass
  ai/assign.py       AI task/project assignment; ai/providers.py: model
                     providers (Provider base class; OpenAI-compatible,
                     Anthropic, claude CLI)
  web/               HTTP server and the FullCalendar front end (static/)
  __main__.py        CLI: python -m horae serve|suggest|ai|collect|schema
docs/ingest.md       the record format and the pipeline (roles, rules, privacy)
docs/plugins.md      how to write a source plugin
docs/storage.md      what is stored where; revisions, versions, migrations
docs/conventions.md  structured booking conventions
mkdocs.yml           docs site (GitHub Pages via .github/workflows/docs.yml)
config/              personal config, git-ignored; *.example.* are templates
data/                raw snapshots, records, drafts, feedback; git-ignored
```

Run everything from the repository root with the venv:
`.venv/bin/python -m horae ...` (`pip install -e .` provides the
dependencies). The preview config (`.claude/launch.json`, name `horae`) runs
`python -m horae serve 8790`. The server caches modules and the backend's
task lists: restart it after changing Python code.

## Tests and CI

`.venv/bin/python -m pytest` (install with `pip install -e '.[dev]'`) and
`.venv/bin/ruff check .`. The tests build a synthetic world in a temp dir
(`tests/conftest.py`: config plus raw data for the week of 2026-03-02) and
use `tests.fakes.FakeBackend`, so they never touch real data, the Keychain or
the network; extend that world rather than reading `data/`. GitHub Actions
(`.github/workflows/ci.yml`) runs lint and tests on Python 3.11-3.14 and macOS
and checks the built wheel; pushing a tag `vX.Y.Z` matching the version in
`pyproject.toml` builds the package and publishes a GitHub release
(`release.yml`).

## Extending

Sources, the billing backend, storage, secrets and the AI model are chosen in
`config/horae.toml` by `type`: a built-in name (see `TYPES` in each package) or
`"package.module:Class"` for an implementation elsewhere; sources can also be
registered by name under the entry point group `horae.sources`. The base
classes document the interface:

- `Source` (`horae/sources/__init__.py`, `docs/plugins.md`): converts its
  native data into records (`horae/ingest.py`, `docs/ingest.md`) via
  `fetch(frm, to)` (collect; returns records to store in
  `data/records/<name>/`, or saves native snapshots in `data/raw/<name>/`),
  `convert()` (records from local data whenever read) or
  `records(lo, hi, roles)` (live). `type = "command"` wraps a program in any
  language printing records as JSON Lines; `type = "jsonl"` reads files
  dropped into a folder. Everything after conversion happens once, in
  `horae/timeline.py`: dedupe (by id, across sources in config order), project
  mapping by subject keys, reconciliation (calls vs. meetings, cancellations,
  days off, declines), privacy (`llm = "none" | "summary" | "full"` per source,
  lowered per record; `data`, `presence` and `context` never reach an LLM).
  The suggestion pass, the AI step and the web app only read the timeline.
  Schema changes bump `SCHEMA_VERSION` and add a migration in
  `ingest.MIGRATIONS`; stored records are migrated on read.
- `Backend` (`horae/backends/__init__.py`): booking `history`, `existing`
  entries, `tasks`, `resolve` pasted ids, and on sign-off `create_task` /
  `create_entry`.
- `Store` (`horae/storage/__init__.py`, `docs/storage.md`): documents with
  revisions (optimistic concurrency, earlier draft versions) and blobs. All
  persistence goes through it: no module outside `horae/storage/` builds
  paths under `data/` (a test checks). Sources use `self.raw` /
  `self.collected` (`storage.Blobs`). Draft format changes bump
  `drafts.SCHEMA` and add a migration in `drafts.MIGRATIONS`. Discovery also
  via the entry point group `horae.storage`.
- `Secrets` (`horae/secrets.py`): `get` a secret by name, None if missing.
- `Provider` (`horae/ai/providers.py`): `complete(system, user, schema)` ->
  `Completion` (validated output, token usage); `available()` (e.g. no key),
  `local` (requests stay on this machine/network).

Keep personal data (ids, client names, paths, logins) out of the code and the
committed docs: it belongs in `config/` (git-ignored). The repository is
public.

## Time tracking conventions

- 30 minute granularity; avoid many small blocks, typical blocks are 1.5-2.5h.
- Entries must never overlap. This is enforced by the app, not left to the
  AI: `drafts.save()` refuses to write any draft with overlaps, whoever
  produced it. Passes resolve overlaps deterministically first
  (`blocks.resolve_overlaps()`: submitted entries and locked days win over
  meetings, meetings over work; losers are trimmed, split or dropped and
  flagged). The UI refuses overlapping drags, selections and typed times, and
  submission also checks against entries already booked.
- Days can be locked (`locked_days` in the draft, padlock in the UI). Blocks on
  a locked day are frozen like submitted ones: the server ignores UI changes
  to them, tidy/AI passes skip them, and "Regenerate" carries them over.
- Only one project can be billed at any point in time. Parallel work is
  resolved by making tracked time per day roughly proportional to time spent
  per task.
- Billing is usually aggregated (e.g. per repo/project), not per issue.
- Accuracy priorities: the total time per client/project (list) must match
  time actually spent for that client. Allocation to tasks within a project is
  secondary.
- Task granularity varies by project. New tasks may be created when work
  doesn't fit an existing one.
- `config/conventions.toml` (optional, `horae/conventions.py`,
  `docs/conventions.md`) holds structured rules: block lengths, task
  granularity per project (`project`, `repo`, `issue`, `stream`) and naming
  templates, default tasks for meeting titles. The suggestion pass, tidy and
  the AI step all follow them; the free text in `config/ai-conventions.md`
  only reaches the AI step. Validated on load (`python -m horae conventions`).
- `config/projects.toml` maps record subjects (repos, workspaces, meeting and
  call titles, attendee domains) to billing projects (lists). Entries with `confirmed = false` are inferred and need the
  user's confirmation.

## Sources

All built-ins keep native snapshots in `data/raw/<name>/` (or read local
files) and convert them into records when read; `docs/ingest.md` lists what
each produces.

- `claude`: Claude Code transcripts. `claude_extract.py` runs on the machines
  the agents run on (over ssh, `hosts` option) and writes a compact event
  stream (timestamps, cwd, prompts truncated to 300 chars, tool names).
- `github`: commits, PR/issue creation, merges, reviews and comments via the
  `gh` CLI (search + GraphQL; the events API only reaches back ~300 events).
- `gcal`: Google Calendar from the secret iCal URL, recurring events expanded. Out-of-office all-day events override everything else on
  those days, including recurring meetings that still show as accepted.
- `command` / `jsonl`: generic sources for plugins (`docs/plugins.md`).
- `zoom`: usage CSV exports (Reports -> Usage) in `data/raw/zoom/`, only
  meetings you hosted. A call overlapping a calendar meeting by at least half
  replaces its times; a call without one becomes a meeting of its own, mapped
  by its topic like a calendar title.
- `activitywatch`: desktop activity from a local ActivityWatch server. The AFK
  stream (`presence` records) feeds the suggestions; window titles (`context`
  records) are only shown locally in the app's drill-down and must never be
  sent to an LLM (the timeline never describes them; `llm` defaults to
  "none").
- `garmin`: sleep and sports activities from the Garmin Connect Personal API
  (API key from `api_key_secret`, exchanged for a token on every run). Only
  times and the activity type are stored, never health data. They become
  `absence` intervals: carved out of the suggestions like meetings, with
  evidence during them dropped.
- `notes`: dated free-text notes (vacation, offline work, meetings not in the
  calendar, corrections) in `data/notes.md`. They take precedence over
  collected activity.

Refresh with `python -m horae collect NAME|all [FROM [TO]]` (`backend`
refreshes the booking history; without dates each runs from where its last
run ended, `data/records/cursors.json`) or "Refresh data" in the app. Existing
drafts only pick up new data when regenerated.

## Suggestions

`python -m horae suggest MONDAY` builds a week of suggested blocks and writes
`suggestions/<monday>` in the store. Working time comes from evidence spans
(gaps <= 30m), restricted to desk sessions where a presence source covered
the day (a session with evidence within 30m counts in full, evidence while
the desktop was idle is dropped, sessions without evidence are flagged).
Times away (sleep, sports: `absence` intervals) are carved out like meetings
and evidence during them is dropped; meetings win over them, with a flag.
Calendar meetings (with actual times from calls) are snapped to the half-hour
grid, carved out and mapped via past bookings of the same title. Short blocks
are folded into neighbours, long ones split at 2.5h (both configurable in
`config/conventions.toml`). Tasks follow the booking conventions where they
fix them; otherwise task choice within a project is heuristic and refined by
the AI step.

## Web app

`python -m horae serve [PORT]` (default 8790, localhost only). The first time
a week is opened, its draft is created from the suggestion pass; afterwards
only the UI changes it ("Regenerate" rebuilds it, keeping frozen blocks).
Entries already booked in the backend are shown read-only. "Sign off &
submit" creates missing tasks and the entries and records their ids in the
draft; submitted blocks are locked, and so are all days of the week (a day
can be unlocked again to add something and submit once more). Never trigger
submission yourself: it writes to the user's billing account and is only done
by the user from the UI. Suggestions are deliberately over-estimates that the
user trims. A bar at the left of each day shows desk sessions (green where a
block or booked entry covers them, orange where nothing is booked) and times
away (blue; red where a block or booked entry overlaps them by 15m or more);
clicking it shows time per app and window title. Flags that depend on the blocks (long
day, missing project or task, overlaps, unbooked desk time, booked time
away) are recomputed in
the browser on every change; the others (notes, cancelled meetings, Zoom
calls, trimmed overlaps) are stored with the draft when it is built.

For a throwaway instance, the preview config `horae-test` serves the tests'
synthetic world on port 8791 (week of 2026-03-02).

## AI step

`horae/ai/assign.py` picks a task for each block, and a project (any list
booked in the past year) for blocks without one. In the app: "AI: fill gaps"
only touches blocks missing a project or task, "AI: redo all" everything not
set by hand; both end with a tidy pass (merge touching same-task blocks up to
5h, split longer ones), which also has its own "Tidy" button. From the shell:
`python -m horae ai MONDAY [--dump]`. Evidence per block is what
`timeline.describe` allows of each source's `work` records. Candidates: tasks booked in the last 120 days. Coherence
window: tasks booked or drafted in the 2 weeks before are passed along so
streams keep their names across weeks, so weeks should be done in order.
Blocks the user edited (`task_source = "user"`), submitted blocks and meetings
with a known task are left alone. How the user books time is described in
`config/ai-conventions.md` and becomes part of the system prompt, together
with the rules of `config/conventions.toml`; blocks whose task those rules fix
are assigned without the model (`task_source = "convention"`), and the
model's picks are corrected to them. The model
comes from `[ai]` (`horae/ai/providers.py`): `type` "openai" (any
OpenAI-compatible endpoint), "anthropic", "claude-cli" or
"package.module:Class" (entry point group `horae.ai_providers`), plus an
optional `fallback` list of `[ai.providers.<name>]` tables tried in order.
Without `[ai]` the app works and the AI buttons are off; the old keys
(`synthetic_secret`, ...) still work with a deprecation warning. The tests
use `tests.fakes.FakeProvider`. A week takes ~3-4 minutes.

## Persistence

Through the configured store (`docs/storage.md`); the default JSON store
keeps plain files under `data/` (git-ignored): raw source snapshots in
`data/raw/`, one draft per week in `data/drafts/<monday>.json` (current blocks
plus the `suggested` and `suggested_ai` snapshots; earlier versions in
`data/drafts/.history/`), and on submission `data/feedback/<monday>.json` with
suggested vs. final blocks, meant for deriving rules from the user's edits.
Writes based on an outdated revision fail (409 in the app), so two processes
or devices don't overwrite each other. `python -m horae drafts` lists weeks
and versions, restores or deletes. The tests run once per store
implementation (`store` fixture in `tests/conftest.py`; PostgreSQL too
when `HORAE_TEST_POSTGRES` holds a DSN, as in CI).

## Secrets

Tokens and keys come from the provider set under `[secrets]` in
`config/horae.toml` (`horae/secrets.py`): the macOS Keychain, a secret manager's
CLI, or environment variables for containers and CI. The config only holds
their names, never the values.

- Never print, log or commit them, and keep them out of error messages.
- The billing backend's token has full account access. Only create, modify or
  delete time entries as part of an explicit, user-confirmed submission.
