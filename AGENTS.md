# horae

Tool for semi-automatically producing monthly time sheets that are submitted to
ClickUp (the basis for client billing).

## Idea

- Collect raw activity signals (GitHub activity, chat/agent transcripts,
  calendar, later ActivityWatch) and turn them into suggested time blocks.
- Suggestions may be produced by an AI step; they don't need to be fully
  deterministic.
- Show suggestions in a week-view web app where blocks can be dragged, resized,
  added and removed. Every block must be associated with a ClickUp task.
- Signing off on a week submits the time entries to ClickUp via its API.

## Time tracking conventions

- 30 minute granularity; avoid many small blocks, typical blocks are 1.5-2.5h.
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
gaps <= 30m), calendar meetings carved out and mapped via past bookings of the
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
draft; submitted blocks are locked. Never trigger submission yourself: it
writes to the user's ClickUp account and is only done by the user from the UI.
Suggestions are deliberately over-estimates that the user trims.

## Secrets

The ClickUp personal API token is stored in the macOS Keychain (not in env vars
or files). Read it with:

```sh
security find-generic-password -s clickup-api-token -w
```

- Never print, log or commit the token.
- The token has full account access (read and write). Only create, modify or
  delete ClickUp time entries as part of an explicit, user-confirmed submission.
