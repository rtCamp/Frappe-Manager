#!/usr/bin/env python3
"""Every `describe ID` in cases/*.sh must be reachable from a slice's "cases" string or an M
group's own list in .github/workflows/e2e-matrix-fork.yml -- otherwise it is defined, counted
in notes/e2e-matrix.md's case total, and never actually run by any CI dispatch. Measured twice
in one day (2026-12-07): V11 and Z7 both landed with no slice naming them, each passing review
because nothing re-derives the wired set from the workflow the way this script does.

Not yet wired into `just` or CI: a run here changes nothing on its own, and whether it should
gate a check (like docs-lint) is an open decision, not assumed by adding the script.

ALLOWED_UNWIRED carries ids that permanently never run here for a reason stated where they're
skipped, not invented here: G5 needs a public domain / real Cloudflare zone this fork has no
credential for (e2e-matrix-fork.yml's own header comment says the same).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent.parent
WORKFLOW = REPO_ROOT / ".github/workflows/e2e-matrix-fork.yml"

ALLOWED_UNWIRED = {"G5"}


def describe_ids() -> set[str]:
    ids: set[str] = set()
    for f in sorted(HERE.glob("cases/*.sh")):
        ids.update(re.findall(r"^describe (\S+)", f.read_text(), re.M))
    return ids


def wired_ids() -> set[str]:
    text = WORKFLOW.read_text()
    ids: set[str] = set()

    m = re.search(r"cat >/tmp/slices\.json <<'JSON'\n(.*?)\n\s*JSON\n", text, re.S)
    if not m:
        sys.exit(f"could not find the slices.json heredoc in {WORKFLOW}")
    for cases in re.findall(r'"cases":\s*"([^"]*)"', m.group(1)):
        ids.update(cases.split())

    for name in ("m_ms_cases", "m_mb_cases", "m_disk_cases"):
        m2 = re.search(rf"cat >/tmp/{name}\.json <<'JSON'\n(.*?)\n\s*JSON\n", text, re.S)
        if not m2:
            sys.exit(f"could not find the {name}.json heredoc in {WORKFLOW}")
        ids.update(re.findall(r'"(\w+)"', m2.group(1)))

    return ids


def main() -> int:
    defined = describe_ids()
    if not defined:
        print("found zero `describe` cases -- broken checkout, not a clean matrix", file=sys.stderr)
        return 2

    wired = wired_ids()
    missing = sorted((defined - wired) - ALLOWED_UNWIRED, key=lambda i: (i.rstrip("0123456789"), int(re.sub(r"\D", "", i) or 0)))
    if missing:
        print("defined but wired into no slice or M group in e2e-matrix-fork.yml:", file=sys.stderr)
        for i in missing:
            print(f"  {i}", file=sys.stderr)
        return 1

    stale_allowed = sorted(ALLOWED_UNWIRED - defined)
    if stale_allowed:
        print("ALLOWED_UNWIRED names ids that no longer exist in cases/*.sh:", file=sys.stderr)
        for i in stale_allowed:
            print(f"  {i}", file=sys.stderr)
        return 1

    print(f"{len(defined)} cases, all wired (or explicitly exempt: {', '.join(sorted(ALLOWED_UNWIRED))})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
