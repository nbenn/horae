# horae

Tool for semi-automatically producing monthly time sheets that are submitted to
ClickUp (the basis for client billing).

## Idea

- Collect raw activity signals (GitHub activity, chat/agent transcripts,
  calendar, Zoom, ActivityWatch) and turn them into suggested time blocks.
- Suggestions may be produced by an AI step; they don't need to be fully
  deterministic.
- Show suggestions in a week-view web app where blocks can be dragged, resized,
  added and removed. Every block must be associated with a ClickUp task.
- Signing off on a week submits the time entries to ClickUp via its API.

## Time tracking conventions

- 30 minute granularity; avoid many small blocks, typical blocks are 1.5-2.5h.
- Entries must never overlap. This is enforced by the app, not left to the
  AI: `save_draft()` in `app/server.py` refuses to write any draft with
  overlaps, whoever produced it. Passes resolve overlaps deterministically
  first (`suggest.resolve_overlaps()`: submitted entries and locked days win
  over meetings, meetings over work; losers are trimmed, split or dropped and
  flagged). The UI refuses overlapping drags, selections and typed times, and
  submission also checks against entries already in ClickUp.
- Days can be locked (`locked_days` in the draft, padlock in the UI). Blocks on
  a locked day are frozen like submitted ones: the server ignores UI changes
  to them, tidy/AI passes skip them, and "Regenerate" carries them over.
- Only one project can be billed at any point in time. Parallel work is resolved
  by making tracked time per day roughly proportional to time spent per task.
- Billing is usually aggregated (e.g. per repo/project), not per GitHub issue.
- Accuracy priorities: the total time per client/project (ClickUp list) must
  match time actually spent for that client. Allocation to individual tasks
  within a project is secondary, and for some projects
  the client barely cares about it.
- Task granularity varies by project. New ClickUp tasks may be created when
  work doesn't fit an existing one.
- `config/projects.toml` maps repos, Coder workspaces and calendar titles to
  billing projects (ClickUp lists). Entries with `confirmed = false` are
  inferred and need the user's confirmation.
- See `docs/tracking-history.md` for patterns observed in past time entries.

## Inputs

- Claude Code transcripts: Development happens in the Coder workspace
  `dev` (ssh host `devbox`), transcripts in `~/.claude/projects` there.
  `collectors/claude_extract.py` runs on the VM and writes a compact,
  gzipped event stream (timestamps, cwd, prompts truncated to 300 chars, tool
  names); copy it to `data/raw/claude/`. Retention on the VM is set to 365
  days (`cleanupPeriodDays` in `~/.claude/settings.json`, since 2026-11-03).
- GitHub activity (login `nbenn`): `collectors/github.py` collects commits,
  PR/issue creation, merges, reviews and comments via the `gh` CLI (search +
  GraphQL; the events API only reaches back ~300 events). Mostly overlaps with
  the Claude transcripts but fills gaps where transcripts are missing.
- Google Calendar (me@example.com): `collectors/gcal.py` reads the secret
  iCal URL from the Keychain (service `google-calendar-ical-url`) and expands
  recurring events. Needs the project venv (`.venv`, packages `icalendar`,
  `recurring-ical-events`). Out-of-office all-day events (e.g. "Vacation
  (OOO)") override everything else on those days, including recurring meetings
  that still show as accepted.
- Zoom: no API access assumed. Instead the
  user exports Reports -> Usage as CSV per month into `data/raw/zoom/` (only
  meetings the user hosted; times in Europe/Zurich). `suggest.zoom_meetings()`
  reads them, skipping solo calls and calls under 5 min. A call overlapping a
  calendar meeting by at least half replaces its times; a
  call without one becomes a meeting with no project. Existing drafts only
  pick this up when regenerated.
- Desktop activity: ActivityWatch runs on the Mac (`aw-watcher-afk`,
  `aw-watcher-window`, server on 127.0.0.1:5600). `collectors/activitywatch.py`
  reads it live and falls back to snapshots in `data/raw/aw/` (written by
  `python3 collectors/activitywatch.py FROM TO`). The AFK stream (desktop in
  use or not) feeds the suggestions; window titles are only shown locally in
  the app's drill-down and must never be sent to an LLM. There is no data
  between 2026-09-12 and 2026-11-03 (the watcher wasn't running).
- External info: `data/notes.md` holds free-text, dated notes (vacation,
  offline work, meetings not in the calendar, corrections). They are passed to
  the suggestion step and take precedence over collected activity. The web app
  should later offer the same as a text input per week.
- `data/` holds personal raw data and is git-ignored.

## Suggestions

`python3 suggest.py MONDAY` builds a week of suggested blocks from `data/raw/`
(refresh it with the collectors first, including `collectors/clickup.py` for
booking history) and writes `data/suggestions/<monday>.json`. It is a
deterministic first pass: working time from activity spans (Claude + GitHub,
gaps <= 30m), restricted to desk sessions where ActivityWatch covered the day
(a session with work evidence within 30m counts in full, evidence while the
desktop was idle is dropped, sessions without evidence are flagged), calendar (and Zoom) meetings snapped to the half-hour grid, carved out and mapped via past bookings of the
same title, short blocks folded into neighbours, long ones split at 2.5h. Task
choice within a project is heuristic and meant to be refined by an AI step.

## Web app

`python3 app/server.py [PORT]` (default 8790, localhost only; also in
`.claude/launch.json` as `horae`) serves a FullCalendar week view from
`app/static/`. The first time a week is opened, its draft is created from
`suggest.build()` and stored in `data/drafts/<monday>.json`; afterwards only
the UI changes it ("Regenerate" rebuilds it, discarding edits). Existing
ClickUp entries of the week are shown read-only. "Sign off & submit" creates
missing tasks and the time entries in ClickUp and records their ids in the
draft; submitted blocks are locked, and so are all days of the week (a day can
be unlocked again to add something and submit once more). Never trigger submission yourself: it
writes to the user's ClickUp account and is only done by the user from the UI.
Suggestions are deliberately over-estimates that the user trims. A bar at the
left of each day shows desk sessions from ActivityWatch (green where a block
covers them, orange where nothing is booked); clicking it shows time per app
and window title.

## AI step

`ai.py` picks a task for each block, and a project (any list booked in the
past year) for blocks without one. In the app: "AI: fill gaps" only touches
blocks missing a project or task (fast, e.g. hand-added blocks), "AI: redo
all" everything not set by hand; both end with a tidy pass (merge touching
same-task blocks up to 5h, split longer ones), which also has its own "Tidy"
button. From the shell: `.venv/bin/python ai.py MONDAY [--dump]`. The server
imports `ai.py` lazily and caches it: restart it after changing `ai.py` or
`suggest.py`. Evidence
per block: the user's agent prompts with their repo/task directory, and GitHub
activity with titles. Candidates: tasks booked in the last 120 days. Coherence
window: tasks booked or drafted in the 2 weeks before are passed along so
streams keep their names across weeks, so weeks should be done in order.
Blocks the user edited (`task_source = "user"`), submitted blocks and meetings
with a known task are left alone. Afterwards touching blocks on the same task
are merged. Backend: synthetic.new (Keychain `synthetic-api-key`, model
`HORAE_AI_MODEL`, default `syn:large:text`), else Anthropic API (Keychain
`anthropic-api-key`), else the `claude` CLI. A week takes ~3-4 minutes.

## Persistence

Plain files under `data/` (git-ignored): raw collector output in `data/raw/`,
one draft per week in `data/drafts/<monday>.json` (current blocks plus the
`suggested` and `suggested_ai` snapshots), and on submission
`data/feedback/<monday>.json` with suggested vs. final blocks, meant for
deriving rules from the user's edits.

## Secrets

The ClickUp personal API token is stored in the macOS Keychain (not in env vars
or files). Read it with:

```sh
security find-generic-password -s clickup-api-token -w
```

- Never print, log or commit the token.
- The token has full account access (read and write). Only create, modify or
  delete ClickUp time entries as part of an explicit, user-confirmed submission.
