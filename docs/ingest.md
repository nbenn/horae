# Ingest: from data streams to a timeline

Code: `horae/ingest.py` (the record), `horae/sources/` (the plugins),
`horae/timeline.py` (harmonize), `horae/collect.py` (ingestion runs). How to
write a plugin: `docs/plugins.md`.

horae reads many kinds of activity data: agent transcripts, forge activity,
calendars, call logs, desktop activity, notes, and whatever plugins add. Each
comes in its own format. A source plugin's only job is to **convert its native
format into one representation, the record**. Everything after that (storage,
deduplication, project mapping, reconciliation across sources, privacy) is
done once, by horae, on records, whichever source they came from.

```mermaid
flowchart LR
  subgraph plugins [source plugins]
    A[native data<br/>API, CSV, logs, Markdown] -->|fetch| R[("raw/‹source›/<br/>native snapshots")]
    R -->|convert| C[records]
    X[external command<br/>any language] -->|JSON Lines| C
  end
  C -->|validate, dedupe per source| S[("records/‹source›/")]
  S --> H[harmonize<br/>cross-source dedupe<br/>project mapping<br/>reconciliation rules<br/>privacy level]
  H --> T[timeline]
  T --> P[suggestion pass]
  T --> AI[AI step<br/>only what llm allows]
  T --> UI[web app<br/>flags, drill-down]
```

## The record

One JSON object per observation. A record says **when** (`start`/`end` or
`day`/`until`), **what kind of thing** in the source's own words (`type`),
**what it means for your time** (`role`), **what it was about** (`subject`)
and **what may leave the machine** (`text`, `llm`). Everything else is local
payload (`data`).

```json
{
  "v": 2,
  "id": "commit:acme/parser:3f5c70c",
  "start": "2026-03-03T10:40:00+01:00",
  "type": "commit",
  "role": "work",
  "subject": {"repo": "acme/parser", "topic": "#7"},
  "text": "Recover from errors",
  "data": {"url": "https://github.com/acme/parser/commit/3f5c70c"}
}
```

| field     | required | meaning |
|-----------|----------|---------|
| `v`       | no       | schema version (default: current) |
| `id`      | no       | stable identifier; see [Deduplication](#deduplication) |
| `start`   | one of   | timestamp with UTC offset; alone it is a point in time |
| `end`     | no       | timestamp; with `start`, an interval |
| `day`     | one of   | a date, for things that concern whole days |
| `until`   | no       | last date (inclusive), with `day` |
| `type`    | yes      | the source's own word: `commit`, `prompt`, `event`, `afk`, … Free vocabulary, shown in the UI, never interpreted by the pipeline |
| `role`    | yes      | what the record says about your time, from the fixed list below. The only thing the pipeline interprets |
| `subject` | no       | keys that say what it was about, used for project mapping |
| `attrs`   | no       | a few typed fields the role defines (below) |
| `text`    | no       | a one-line description; the only free text that can reach the AI step |
| `llm`     | no       | `none`, `summary` or `full`; can only lower the source's level |
| `data`    | no       | anything else. Stored and shown locally, **never sent to an LLM** |

`source` (the configured name) is added by horae, not by the plugin. Times
without a UTC offset and unknown top-level fields are rejected.

### Roles

The role is the one decision a plugin author has to make, and it is about the
data, not about horae's internals: *what does this tell us about where your
time went?*

| role         | time            | meaning | `attrs` |
|--------------|-----------------|---------|---------|
| `work`       | point or interval | something was being worked on then | — |
| `scheduled`  | interval or days | time was planned: a calendar event | `all_day`, `busy` (default true), `response` (accepted, declined, tentative, none), `status` (confirmed, tentative, cancelled) |
| `attended`   | interval        | when something actually took place: a call, a visit | `participants` |
| `presence`   | interval        | the desk was in use, or watched and idle | `state`: `active` or `idle` (required) |
| `context`    | interval        | what was on screen (window, app, URL); only for the local drill-down, never evidence, never sent | `app` |
| `absence`    | days or interval | not working: vacation, sick, public holiday (days); asleep, out for a run (interval) | — |
| `booked`     | interval        | time already booked elsewhere (another time tracker) | `hours` (if it differs from the interval) |
| `annotation` | point or days   | a note or correction from you; overrides collected data | — |

What each role feeds, so the list can be judged as complete or not:

- `work` records place working time (5-minute bins, gaps ≤ 30m join) and pick
  the project and task of each block.
- `scheduled` records become meeting blocks; `attended` ones correct their
  times or become meetings of their own.
- `presence` bounds working time to desk sessions where a source covered the
  day; `context` explains a desk session in the drill-down.
- `absence` empties days; as an interval it is carved out of working time
  like a meeting and evidence during it is dropped (an agent committing while
  you sleep); `booked` blocks time like submitted entries do.
- `annotation` records are shown as flags, passed to the AI step as notes and
  matched by rules (cancellations, days off).

A new role is a schema change (a new version), so the list should be small and
stable. Open: a `travel` role, or is that `scheduled` with `busy`?

### Subject keys and project mapping

`subject` holds the keys `projects.toml` patterns match, the same for every
role:

| key         | example              | `projects.toml` patterns |
|-------------|----------------------|---------------------------|
| `project`   | `acme`               | an explicit project id; wins over everything |
| `repo`      | `acme/parser`, `parser` | `repos` |
| `workspace` | `dev`                | `workspaces` |
| `title`     | `ACME sync`          | `titles` (today: `calendar`) |
| `domains`   | `["acme.com"]`       | `domains` (new: map meetings by who attends) |
| `topic`     | `#7`, `42-fix-lexer` | none: finer than a project (an issue, a branch, a task directory); helps pick the task |

Mapping happens once, in harmonize, for every record: `project`, else the first
key in the order above that matches a pattern. Any role can be mapped, so a
Zoom call with the title "ACME pairing" maps like a calendar event, and a
`booked` record from another tracker maps by its title. Mapping to *tasks*
(past bookings of the same meeting title, repo name vs. task names) stays in
the suggestion pass, since it needs the booking history.

## Deduplication

Within a source, in the store:

- records with an `id`: the most recently collected one wins, so a moved
  meeting is moved;
- records without: identical content counts once (times compared in UTC), so
  overlapping collections are harmless.

Across sources, in harmonize: ids are namespaced, and records of different
sources with the same id are the same thing (the first configured source
wins). Shared namespaces:

| namespace | form | e.g. from |
|-----------|------|-----------|
| `commit:` | `commit:<owner/repo>:<sha>` | GitHub, a local git plugin |
| `issue:`  | `issue:<owner/repo>#<n>:<kind>:<time>` | GitHub, an issue tracker mirror |
| `event:`  | `event:<iCal UID>[:<recurrence id>]` | Google Calendar, CalDAV, an Outlook export |

Other ids should start with the source type (`zoom:…`) to stay unique.

## Harmonize

One step, on all sources' records for a date range, producing the **timeline**:
the records in local time, each with its `source`, resolved `project` and
effective `llm` level, plus what the rules below derived. The suggestion pass,
the AI step and the web app read only the timeline. Rules (today scattered
over the suggestion pass and the sources):

1. **Cross-source dedupe** by namespaced id.
2. **Project mapping** as above.
3. **Attended corrects scheduled**: an `attended` record overlapping a
   `scheduled` one by at least half of the shorter of the two replaces its
   times; one without becomes a meeting of its own. (Today: Zoom-specific
   code in the suggestion pass.)
4. **Cancellations**: a `scheduled` record with `status = cancelled`, or an
   `annotation` at its start time whose text says "cancelled".
5. **Absence**: `absence` records for whole days, plus all-day `scheduled`
   records and timeless `annotation`s whose text reads as a day off
   ("vacation", "OOO", "sick", "day off"). The plugin reports what the data
   says; reading free text as a day off is a harmonize rule, in one place.
   `absence` intervals are times away, never days off: meetings and entries
   already booked win over them (flagged), work doesn't.
6. **Declined and free time**: `scheduled` records with `response = declined`
   or `busy = false` don't become meetings.
7. **Privacy**: the effective level is the lower of the source's `llm` and the
   record's.

## Privacy

Set per source in `horae.toml` (`llm = "none" | "summary" | "full"`), lowered
per record. The default is `summary`, except for the built-ins whose details
the AI step has always seen (`claude`, `github`: `full`) and `activitywatch`
(`none`). What the AI step gets of `work` records, per block and source:

- `none`: nothing;
- `summary`: counts per `type`, and the `repos`, `workspaces` and `topics`;
- `full`: also each record's `text`, as `HH:MM type [repo topic]: text`.

A meeting's title is withheld (`(private)`) and an annotation left out when
their level is `none`. `data` is never sent, `context` and `presence` records
never are (whatever the level), and the decision is made in one place
(`timeline.describe`) rather than per source.

## The built-in sources, as records

| source | native input | records |
|--------|--------------|---------|
| `claude` | Claude Code transcripts (JSONL, per session), extracted over ssh | `work`, type `prompt` (your prompts, with `text`) or `agent` (the agent's turns, no text); subject `repo` from the working directory (sessions started at the projects root borrow the session's main repo), `workspace`, `topic` = task directory |
| `github` | GraphQL and commit search results from the GitHub API | `work`, type `commit`, `pr_opened`, `pr_review`, …; subject `repo`, `topic` = `#<n>`; `text` = title; ids in `commit:` / `issue:` |
| `gcal` | iCal feed, recurring events expanded | `scheduled`, type `event`; subject `title`, `domains` (attendees); attrs from the invitation; id `event:<UID>:<recurrence>` (snapshots collected before UIDs were kept: `gcal:<start>:<title>`); counts and conferencing in `data` |
| `zoom` | usage CSV export | `attended`, type `call`; subject `title` = topic; attrs `participants`. A call not in the calendar becomes a meeting titled "topic (n participants)" |
| `activitywatch` | AFK and window buckets (live API or snapshots) | AFK: `presence`, type `afk`, `state`; windows: `context`, type `window`, attrs `app`, `text` = window title (llm `none` by default, and `context` is never sent anyway) |
| `garmin` | sleep summaries and the activity list of the Garmin Connect Personal API; only times and the activity type are kept | `absence` intervals, type `sleep` or the activity type (`running`, `road_biking`, …); id `garmin:sleep:` / `garmin:activity:` |
| `notes` | Markdown list items in `data/notes.md` | `annotation`, type `note`: `day`/`until` for whole days, `start` (and `end`) for a time of day; `text` |

The `github` source talks to the API directly; `gh` is not needed. Its token
comes from the secret named by `token_secret`, else from an existing `gh`
login (`gh auth token`), so on a host with `gh` nothing more is needed. A
classic token needs `repo` (`public_repo` if all your work is public) and has
to be authorized for SSO in organizations that enforce it; a fine-grained
token only finds activity in the repositories it can read (permissions
Metadata, Contents, Issues and Pull requests: read-only). For GitHub
Enterprise Server set `api_url = "https://HOST/api/v3"`. Rate limits are
waited out (up to 15 minutes); other errors fail the collection run.

Two of them as examples, native input first:

```text
data/notes.md:
- 2026-03-09..2026-03-13: vacation
- 2026-03-04 11:00: Team weekly cancelled
```

```json
{"day": "2026-03-09", "until": "2026-03-13", "type": "note", "role": "annotation", "text": "vacation"}
{"start": "2026-03-04T11:00:00+01:00", "type": "note", "role": "annotation", "text": "Team weekly cancelled"}
```

Harmonize then turns the first into absent days (rule 5) and lets the second
cancel the 11:00 "Team weekly" (rule 4).

```text
Zoom usage export:
Topic,Start time,End time,Participants
ACME pairing,03/04/2026 04:05:00 PM,03/04/2026 04:50:00 PM,2
```

```json
{"id": "zoom:2026-03-04T16:05:00+01:00", "start": "2026-03-04T16:05:00+01:00",
 "end": "2026-03-04T16:50:00+01:00", "type": "call", "role": "attended",
 "subject": {"title": "ACME pairing"}, "attrs": {"participants": 2}}
```

## Writing a plugin

Three ways, all producing records:

- **external command** (`type = "command"`, any language): prints records as
  JSON Lines for a date range; horae validates them and stores them.
- **folder** (`type = "jsonl"`): `*.jsonl(.gz)` files other tools drop or push
  into a folder, read when the timeline is built.
- **Python class** (subclass of `horae.sources.Source`): `fetch(frm, to)`
  returns records, or keeps the native data in `raw/<source>/` and
  `convert()` derives records from it when read, so improving a conversion
  doesn't need a re-fetch. All six built-ins work the second way.

Registered by name through the `horae.sources` entry point group, or referenced
as `"package.module:Class"`. The JSON Schema is printed by
`python -m horae schema`.

## Ingestion runs

Collecting is explicit; nothing fetches in the background on its own, since
collectors reach out to APIs and other machines.

- **Cursors**: every successful collection records how far a source (or the
  backend's booking history) has been collected, in
  `data/records/cursors.json`.
- **CLI**: `python -m horae collect NAME|all [FROM [TO]]`. Without dates each
  target runs from its cursor minus two days (dedupe makes the overlap safe;
  30 days back the first time) to today. With `all`, a failing source doesn't
  stop the others; failures are listed at the end.
- **Web app**: "Refresh data" runs `collect all` that way in the background,
  shows progress, then offers to regenerate the week (drafts only pick up new
  data when regenerated, which discards edits on unlocked days).
- **Scheduled**: any scheduler can run the CLI, e.g. a launchd agent
  (`~/Library/LaunchAgents/horae.collect.plist`):

  ```xml
  <plist version="1.0"><dict>
    <key>Label</key><string>horae.collect</string>
    <key>WorkingDirectory</key><string>/path/to/horae</string>
    <key>ProgramArguments</key>
    <array><string>.venv/bin/python</string><string>-m</string><string>horae</string>
           <string>collect</string><string>all</string></array>
    <key>StartCalendarInterval</key><dict><key>Hour</key><integer>18</integer></dict>
  </dict></plist>
  ```

Folder and `convert()` sources need no run for their local files: they are
read whenever the timeline is built (the `notes` file, Zoom exports, files
dropped into a `jsonl` folder, the ActivityWatch server).

## Versioning

Records are stored as emitted, with `v`. When the schema changes, the version
goes up and a migration function from each version to the next is added;
stored records are migrated when read, so stored data is never rewritten.
Records newer than the running horae are rejected. Native snapshots in
`raw/` are the plugin's business; `convert()` reads them.

## Open questions

- Is the role list complete? Candidates: `travel`; `review` (reading someone
  else's work, which might count differently from `work`).
- Should `work` records carry a weight (a 4-hour batch job vs. one keystroke),
  or is density of records enough?
- Should the timeline be cached on disk, or always rebuilt (it is cheap today)?
- `booked` records from another tracker: for now their time is carved out of
  suggested work (no block, a flag says so). Should they rather become blocks
  to confirm?
- Should "Refresh data" also run when a week is opened and the data is stale?
