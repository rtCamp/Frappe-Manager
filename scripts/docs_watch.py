#!/usr/bin/env python3
"""The Next dev server hot-reloads `website/content/docs/`, which is generated, so an edit
to `docs/**/*.md` stays invisible until the bridge runs again.

Polling mtimes rather than an OS watch API keeps this dependency-free and identical on
macOS and Linux; at this tree size a pass costs single-digit milliseconds.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WATCHED = [ROOT / "docs", ROOT / "zensical.toml"]
GENERATOR = ROOT / "scripts" / "docs_to_mdx.py"
INTERVAL = 1.0


def snapshot() -> dict[Path, float]:
    state: dict[Path, float] = {}
    for target in WATCHED:
        if target.is_file():
            state[target] = target.stat().st_mtime
            continue
        for path in target.rglob("*"):
            # The generator writes nothing under docs/, but llms-full.txt is regenerated
            # by another recipe and would otherwise retrigger us in a loop.
            if path.is_file() and path.suffix in {".md", ".toml"} and not path.name.startswith("llms"):
                state[path] = path.stat().st_mtime
    return state


def regenerate() -> None:
    result = subprocess.run([sys.executable, str(GENERATOR)], cwd=ROOT)
    if result.returncode != 0:
        print("watch: generator failed, leaving the last good output in place", file=sys.stderr)


def main() -> int:
    print(f"watch: {len(snapshot())} source files; edit docs/*.md and the site reloads")
    regenerate()
    previous = snapshot()
    try:
        while True:
            time.sleep(INTERVAL)
            current = snapshot()
            if current != previous:
                changed = sorted(
                    {p for p in current if previous.get(p) != current[p]}
                    | (set(previous) - set(current))
                )
                print(f"watch: {changed[0].relative_to(ROOT)}" + (f" and {len(changed) - 1} more" if len(changed) > 1 else ""))
                regenerate()
                previous = snapshot()
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
