"""WO-R33: regenerate (or --check) library/manifest.json from the Git library tree.

    python scripts/library_manifest.py          # write
    python scripts/library_manifest.py --check  # exit 1 when the manifest is stale (CI)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.library.store import build_manifest  # noqa: E402

VERSION = "1.0.0"


def main() -> int:
    target = ROOT / "library" / "manifest.json"
    manifest = build_manifest(ROOT / "library", version=VERSION)
    text = json.dumps(manifest, ensure_ascii=False, indent=1) + "\n"
    if "--check" in sys.argv:
        current = target.read_text(encoding="utf-8") if target.is_file() else ""
        if current != text:
            print("library/manifest.json is stale: run python scripts/library_manifest.py", file=sys.stderr)
            return 1
        print(f"manifest ok ({len(manifest['items'])} items)")
        return 0
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target} ({len(manifest['items'])} items)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
