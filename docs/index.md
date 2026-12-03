# horae

Semi-automatic time sheets. horae collects activity data, turns it into
suggested time blocks, lets you review and adjust them in a week view, and
submits the result to your billing backend when you sign off.

- **Sources**: Claude Code transcripts, GitHub activity, Google Calendar, Zoom
  usage exports, ActivityWatch (desktop activity), Garmin (sleep and sports:
  times you weren't working), free-text notes, and
  plugins in any language. Each converts its data into one
  [record format](ingest.md); deduplication, project mapping and what an AI
  model may see are handled once, for all of them.
- **Suggestions**: a deterministic pass (when you worked, for which project),
  then an optional AI step that picks tasks and keeps work streams coherent
  across weeks. Desktop window titles never leave your machine.
- **Review**: a week view to drag, resize, add and delete blocks, lock days,
  and drill into desktop activity.
- **Backend**: ClickUp.

## Read on

- [Ingest pipeline](ingest.md): the record, roles, harmonize rules, privacy,
  ingestion runs.
- [Writing a plugin](plugins.md): an external command, a folder of files, or a
  Python class.
- [Booking conventions](conventions.md): rules for task granularity, naming,
  meetings and block lengths that every pass follows.

Setup and usage are in the
[README](https://github.com/nbenn/horae#readme).
