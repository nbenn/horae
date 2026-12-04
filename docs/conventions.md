# Booking conventions

How you book time is described in two places, both optional:

- `config/ai-conventions.md`: free text, spliced into the AI step's system
  prompt (template: `horae/ai/conventions.md`). Only the model reads it.
- `config/conventions.toml`: structured rules (template:
  `config/conventions.example.toml`). The suggestion pass, the tidy pass and
  the AI step all follow them, and they are rendered into the AI step's
  prompt as well.

The free text works on its own; without `conventions.toml` everything
behaves as if no rules were set. Use the rules for what must hold whoever
produced a block, and the free text for judgement calls.

## The rules

```toml
[blocks]                  # hours, multiples of 0.5
min_hours = 1.0           # shorter suggested work blocks are folded into neighbours
max_hours = 2.5           # suggested work blocks are split above this
merge_max_hours = 5.0     # "Tidy" joins same-task blocks up to this, splits longer ones

[tasks]                   # defaults for every project and for lists not in projects.toml
granularity = "stream"
name = "{repo}: {topic}"

[projects.acme]           # an id from projects.toml
granularity = "repo"

[projects.internal]
granularity = "project"
task = "Internal"

[[meetings]]              # first match wins
title = "*standup*"       # shell-style glob, case-insensitive
project = "acme"          # optional
task = "Meetings"
```

### Granularity

How finely work within a project is split into tasks:

| granularity | tasks | named by | decided by |
|---|---|---|---|
| `project` | one for all work | `task` | the rules |
| `repo` | one per repository | `name`, default `{repo}` | the rules |
| `issue` | one per issue, PR or task directory | `name`, default `{repo} {topic}` | the rules where a block has a topic, else the AI step |
| `stream` (default) | one per work stream | `name`, if given, for new tasks | the AI step; the suggestion pass guesses from the repo |

Names are templates with the placeholders `{repo}` (the bare repository
name), `{topic}` (a record's topic: an issue or PR number, a branch, a task
directory) and `{project}` (the project's name). A name matching an existing
task of the list (in any case) books on that task; otherwise a new task is
created on sign-off. A `name` set under `[tasks]` only applies to projects
that keep the default granularity.

### Meetings

`[[meetings]]` rules give meetings a task by title, before past bookings of
the same meeting are consulted. With `project`, a rule only applies to
meetings of that project, and puts meetings no pattern in `projects.toml`
maps into it.

## Who follows them

- **Suggestion pass**: block lengths; the task of each work block where the
  granularity fixes it; meeting rules.
- **Tidy**: `merge_max_hours`.
- **AI step**: blocks whose task the rules fix are assigned without the model
  (and with no model call at all if that covers every block). The rules are
  part of the system prompt, and where the model picks a project for a
  block, the task is corrected to the rules afterwards. Blocks assigned this
  way are marked `task_source = "convention"`.

Blocks you edited, submitted blocks and locked days are left alone, as
always.

## Validation

The file is checked when it is loaded (at `serve` start, and by every pass):
unknown keys, wrong types, project ids not in `projects.toml`, unknown
placeholders, a `project` granularity without `task`, a `repo` or `issue`
name without `{repo}` or `{topic}`, and block lengths off the half-hour grid
or out of order are errors naming the file and the key. Check the file and
see what the AI step gets with

```sh
python -m horae conventions
```
