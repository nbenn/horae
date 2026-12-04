# horae

[![CI](https://github.com/nbenn/horae/actions/workflows/ci.yml/badge.svg)](https://github.com/nbenn/horae/actions/workflows/ci.yml)

Semi-automatic time sheets. horae collects activity signals, turns them into
suggested time blocks, lets you review and adjust them in a week view, and
submits the result to your billing backend when you sign off.

- **Sources**: Claude Code transcripts, GitHub activity, Google Calendar, Zoom
  usage exports, ActivityWatch (desktop activity), Garmin (sleep and sports:
  times you weren't working), free-text notes. Each
  converts its data into one record format, so new data streams are plugins
  in any language (`docs/ingest.md`, `docs/plugins.md`); deduplication,
  project mapping and what the AI may see are handled once, for all of them.
- **Suggestions**: a deterministic pass (when you worked, for which project),
  then an optional AI step that picks tasks and keeps work streams coherent
  across weeks. Desktop window titles never leave your machine.
- **Review**: a FullCalendar week view to drag, resize, add and delete blocks,
  lock days, and drill into desktop activity.
- **Backend**: ClickUp. Sources, backend, storage and secrets are pluggable (see
  `AGENTS.md`, "Extending").

Blocks follow a few rules: a 30-minute grid, no overlapping entries
(enforced, not suggested), and days that are locked or submitted stay as
they are.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[anthropic]'
cp config/horae.example.toml config/horae.toml        # then adapt
cp config/projects.example.toml config/projects.toml
cp horae/ai/conventions.md config/ai-conventions.md        # optional
cp config/conventions.example.toml config/conventions.toml  # optional
```

Secrets (API tokens, the calendar's iCal URL) come from the provider set under
`[secrets]` in `config/horae.toml`: the macOS Keychain, any secret manager with
a CLI (`pass`, `secret-tool`, `op`, ...) or environment variables.

## Use

```sh
.venv/bin/python -m horae collect all                         # refresh data since the last run
.venv/bin/python -m horae collect all 2026-10-01 2026-10-31   # or for a range
.venv/bin/python -m horae collect backend 2025-10-01 2026-10-31  # booking history
.venv/bin/python -m horae serve                               # http://127.0.0.1:8790
```

Personal configuration (`config/*` except the templates) and all data
(`data/`) are git-ignored.

## Development

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/python -m pytest
```

Docs (`docs/`, published to GitHub Pages from `main`):

```sh
.venv/bin/pip install -e '.[docs]'
.venv/bin/mkdocs serve
```

Releases: bump `version` in `pyproject.toml`, then push a matching tag
(`git tag v0.2.0 && git push origin v0.2.0`).
