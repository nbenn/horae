"""Command line interface.

  python -m horae serve [PORT]               web app (default port 8790)
  python -m horae suggest MONDAY             deterministic suggestion for a week
  python -m horae ai MONDAY [--dump]         AI task assignment for a week's draft
                                             (prints it, changes nothing; --dump
                                             shows the request instead)
  python -m horae collect NAME|all [FROM [TO]]
                                             refresh the data of a source (or
                                             "backend" for the booking history);
                                             without dates from where the last
                                             run ended (30 days back the first
                                             time) to today
  python -m horae drafts [MONDAY]            stored weeks, or the versions of
                                             one week's draft
  python -m horae drafts MONDAY --restore REV
                                             make an earlier version current
                                             (frozen blocks are kept)
  python -m horae drafts MONDAY --delete     delete a week's draft (it is
                                             created anew when next opened)
  python -m horae conventions                check config/conventions.toml and
                                             show the rules as the AI step gets
                                             them
  python -m horae schema                     JSON Schema of a record (the
                                             ingest format, docs/ingest.md)

Run from the repository root (config/ and data/ are relative to it).
"""

import json
import sys


def collect(name, frm=None, to=None):
    from .collect import run
    try:
        res = run(name, frm, to)
    except KeyError as e:
        sys.exit(e.args[0])
    failed = False
    for r in res:
        if r["state"] == "error" or (r["state"] == "skipped" and name != "all"):
            failed = True
            print(f"{r['name']}: {r.get('error') or r.get('reason')}", file=sys.stderr)
    if failed:
        sys.exit(1)


def drafts(monday=None, *args):
    from . import drafts, storage
    if monday is None:
        for w in storage.load().list_weeks():
            print(w)
        return
    if args[:1] == ("--delete",):
        storage.load().delete(monday)
        print(f"deleted the draft of {monday}")
        return
    if args[:1] == ("--restore",) and len(args) == 2:
        d = drafts.restore(monday, args[1])
        print(f"restored {args[1]} of {monday} as revision {d['rev']}")
        return
    if args:
        sys.exit(f"unknown arguments {' '.join(args)}\n{__doc__}")
    vs = drafts.versions(monday)
    if not vs:
        sys.exit(f"no draft for {monday}")
    for i, v in enumerate(vs):
        print(f"{v['rev']:18} {v['saved']}{'  (current)' if i == 0 else ''}")


def ai(monday, *flags):
    from . import drafts
    from .ai.assign import assign, build_request
    draft = drafts.read(monday)
    if draft is None:
        sys.exit(f"no draft for {monday}; open the week in the app first")
    if "--dump" in flags:
        print(json.dumps(build_request(draft)[1], indent=1, ensure_ascii=False, default=str))
        return
    assignments, summary = assign(draft)
    print(summary, "\n")
    for b in sorted(draft["blocks"], key=lambda b: b["start"]):
        a = assignments.get(b["id"])
        if a:
            task = a["task"] + (" (new)" if not a["task_id"] else "")
            print(f"{b['start'][:16]}  {task[:40]:40}  {a['reason']}")


def conventions():
    from .config import Projects
    from .conventions import ConventionsError, load
    projects = Projects()
    try:
        c = load(projects=projects)
    except ConventionsError as e:
        sys.exit(str(e))
    b = c.blocks
    print(f"blocks: {b.min_hours}h to {b.max_hours}h suggested, "
          f"tidy merges up to {b.merge_max_hours}h")
    for pid in [None, *projects.p]:
        r = c.rules(pid)
        what = r.task if r.granularity == "project" else r.name or "-"
        print(f"{pid or '(other lists)':16} {r.granularity:8} {what}")
    for m in c.meetings:
        print(f"meetings '{m.title}'{' in ' + m.project if m.project else ''}: {m.task}")
    text = c.prompt(projects)
    print("\nfor the AI step:\n" + (text or "(no structured rules)"))


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        from .config import Projects
        from .conventions import ConventionsError, load
        try:  # mistakes in the conventions show up now, not on first use
            load(projects=Projects())
        except ConventionsError as e:
            sys.exit(str(e))
        from .web.server import serve
        serve(int(args[0]) if args else 8790)
    elif cmd == "suggest":
        from .passes.suggest import main as suggest
        suggest(args[0])
    elif cmd == "ai":
        ai(*args)
    elif cmd == "collect":
        collect(*args)
    elif cmd == "drafts":
        drafts(*args)
    elif cmd == "conventions":
        conventions()
    elif cmd == "schema":
        from .ingest import schema
        print(json.dumps(schema(), indent=1))
    else:
        sys.exit(f"unknown command '{cmd}'\n{__doc__}")


def cli():
    main(sys.argv[1:])


if __name__ == "__main__":
    cli()
