import json, glob, os, sys, gzip
out = gzip.open(sys.argv[1], "wt")
for f in glob.glob(os.path.expanduser("~/.claude/projects/**/*.jsonl"), recursive=True):
    for line in open(f, errors="replace"):
        try: x = json.loads(line)
        except Exception: continue
        t = x.get("type")
        if t not in ("user", "assistant", "custom-title", "pr-link", "system"): continue
        r = {k: x.get(k) for k in ("type","timestamp","sessionId","cwd","gitBranch","isSidechain","agentId")}
        r["file"] = os.path.relpath(f, os.path.expanduser("~/.claude/projects"))
        if t == "custom-title": r["title"] = x.get("customTitle") or x.get("title")
        if t == "pr-link": r["pr"] = {k: v for k, v in x.items() if k not in r}
        if t == "user":
            c = x.get("message", {}).get("content")
            if isinstance(c, str): r["text"] = c[:300]
            elif isinstance(c, list):
                txt = [b.get("text","") for b in c if isinstance(b, dict) and b.get("type")=="text"]
                if txt: r["text"] = " ".join(txt)[:300]
                else: r["tool_result"] = True
        if t == "assistant":
            c = x.get("message", {}).get("content") or []
            r["tools"] = [b.get("name") for b in c if isinstance(b, dict) and b.get("type")=="tool_use"]
        out.write(json.dumps(r) + "\n")
out.close()
