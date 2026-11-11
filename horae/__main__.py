"""Command line interface.

  python -m horae serve [PORT]               web app (default port 8790)
  python -m horae suggest MONDAY             deterministic suggestion for a week
  python -m horae ai MONDAY [--dump]         AI task assignment for a week's draft
                                             (prints it, changes nothing; --dump
                                             shows the request instead)
  python -m horae collect NAME|all FROM TO   refresh raw data of a source (or
                                             "backend" for the booking history)
  python -m horae schema                     JSON Schema of the ingest format
                                             (docs/plugins.md)

Run from the repository root (config/ and data/ are relative to it).
"""

import json
import sys


def collect(name, frm, to):
    from . import backends, sources
    from .ingest import IngestError
    targets = {s.name: s for s in sources.load()}
    targets["backend"] = backends.load()
    names = list(targets) if name == "all" else [name]
    for n in names:
        if n not in targets:
            sys.exit(f"unknown source '{n}'; configured: {', '.join(targets)}")
        try:
            targets[n].collect(frm, to)
        except NotImplementedError as e:
            if name != "all":
                sys.exit(str(e))
        except (IngestError, RuntimeError) as e:
            sys.exit(f"{n}: {e}")


def ai(monday, *flags):
    from . import storage
    from .ai.assign import assign, build_request
    draft = storage.load().read(monday)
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


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    if cmd == "serve":
        from .web.server import serve
        serve(int(args[0]) if args else 8790)
    elif cmd == "suggest":
        from .passes.suggest import main as suggest
        suggest(args[0])
    elif cmd == "ai":
        ai(*args)
    elif cmd == "collect":
        collect(*args)
    elif cmd == "schema":
        from .ingest import schema
        print(json.dumps(schema(), indent=1))
    else:
        sys.exit(f"unknown command '{cmd}'\n{__doc__}")


def cli():
    main(sys.argv[1:])


if __name__ == "__main__":
    cli()
