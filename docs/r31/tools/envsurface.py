import re, sys, pathlib, collections
pat = re.compile(r'(?:os\.environ\.get|os\.getenv|_env(?:_int|_float|_bool)?)\(\s*"([A-Z][A-Z0-9_]+)"\s*(?:,\s*("([^"]*)"|[^)\n]{0,40}))?')
for repo in sys.argv[1:]:
    seen = collections.OrderedDict()
    files = [p for p in pathlib.Path(repo).rglob("*.py") if "/tests/" not in str(p) and ".venv" not in str(p) and "/qualification/" not in str(p)]
    for p in files:
        for m in pat.finditer(p.read_text(errors="ignore")):
            name, default = m.group(1), (m.group(3) if m.group(3) is not None else (m.group(2) or "").strip())
            seen.setdefault(name, (default, str(p.relative_to(repo))))
    print(f"## {pathlib.Path(repo).name} ({len(seen)} variables)")
    for name, (default, where) in seen.items():
        flag = " ⚠deployment-specific" if re.search(r"hd2|/var/|/run/|/opt/|/etc/", default or "") else ""
        print(f"| `{name}` | `{(default or '')[:60]}` | {where}{flag} |")
