#!/usr/bin/env python3
"""Nothing we publish names a real host, person or customer.

Item 12 of the 1.0.0 release checklist was "no published commit names our test servers". It sat
open for weeks, was reported done from memory, and two fixture names had in fact survived the
scrub. Both read as plausible placeholders, which is exactly why nobody looked twice.

**This runs locally, never in CI, and that is deliberate.** A failed CI step is public: the log
line names the very thing the check exists to hide, on a public repository, permanently, in the
run history. A green run says nothing; a red one says everything. So it runs from `just
scrub-check` and from the pre-push hook (`just hooks`) -- the last point where the name is still
private AND the history is still rewritable. The gap this leaves is real: a name reaches the
remote if nobody ran the check and nobody installed the hook.

Scope is everything that leaves the fork: tracked files, and commit messages since the last tag.

**The names come from outside the repo, and that is the whole point.** A denylist spelling them
out would put every one of them into the published tree -- the exact leak this exists to stop,
committed by the gate itself. Two sources, both outside:

- `FMX_SCRUB_NAMES`: names separated by commas or newlines.
- `.scrub-names` at the repo root, gitignored: one name per line, `#` comments allowed. This is
  the readable, auditable copy for a developer, and it never reaches a commit.

Neither is required. With both absent the committed digests below still enforce the names we
already know, so a fresh clone is protected without holding any list. What a digest cannot do is
be read back, so with no plaintext source a reviewer sees THAT something is denied, not what; the
category beside each digest is the compromise.

Add a name with `python scripts/scrub_check.py --hash <name>`, which prints the line to paste and
writes the name nowhere.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent

# SHA-256 of the lowercased name -> what category it is. Addresses are the liability; a client
# name is a courtesy, and both cost the same to avoid at writing time.
DENIED_DIGESTS = {
    "1a573847dfdb83e61bfe864e3d88633ad26b5e0889c3f288a7813741489c064e": "test host address",
    "7da23eb8c1db546e9bf06fa284058b1e957b5603f4cf3a99d20ec478b072b25b": "test host address",
    "95f866f1befec213a9f22cdc9691503538d5238c3dc85c80a5e93667aa1392fe": "real project name",
    "5d9ccf92a03cc6ec10aa20d6fb773b2bdc67928cc8d0eab159433e86b21f8d2e": "real bench name",
    "8d1a96a4cdf9a5b29e4f2b1375cce3d37fa86126f3b503dadbb9e43dad1ee39b": "real bench name",
    "d9c083a36eacf761c32e782d763e73b85e4cf9c321c07c98ad7b2a73e10167fe": "real bench name",
    "72e02537d6c5b27c156b1e71d09290c8a004c38be1faa7d618b211158a37cf23": "real bench name",
}

ENV_VAR = "FMX_SCRUB_NAMES"
LOCAL_LIST = ROOT / ".scrub-names"


def extra_digests() -> dict[str, str]:
    """Names held outside the repo, hashed on the way in so nothing plaintext is ever stored or
    printed. Both sources are optional; the committed digests are the floor."""
    names: list[str] = []
    raw = os.environ.get(ENV_VAR, "")
    names += [n for chunk in raw.replace("\n", ",").split(",") if (n := chunk.strip())]
    if LOCAL_LIST.is_file():
        for line in LOCAL_LIST.read_text(encoding="utf-8").splitlines():
            if (n := line.split("#", 1)[0].strip()):
                names.append(n)
    return {digest(n): "name held outside the repo" for n in names}


# A denied name may legitimately appear where it IS the subject.
ALLOWED = {
    "docs/changelog.mdx": "a released entry cannot be reworded after the fact",
}

# Commits already pushed upstream. Rewriting one is forbidden by the repo rules, so the only
# honest options are a register and a follow-up commit; this is the register.
PUBLISHED = {
    "450ce22d0": "names a test host; already upstream, cannot be rewritten",
}

TEXT_SUFFIXES = {
    ".py", ".sh", ".mdx", ".md", ".yml", ".yaml", ".toml", ".conf", ".tmpl", ".json", ".txt", ".ts", ".tsx", ".js",
}

# Every run of name characters, including dotted hosts and IPs, so a full hostname is one
# candidate rather than three labels. Hyphens are included, since denied names contain them;
# that also means a hyphenated English word is tested whole and cannot match a shorter denied
# name buried inside it.
_CANDIDATE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def digest(name: str) -> str:
    return hashlib.sha256(name.strip().lower().encode()).hexdigest()


_ALL_DIGESTS: dict[str, str] = {}


def denied(token: str) -> str | None:
    """Checks the token and each of its dotted prefixes, so a full hostname inside a URL and its
    bare first label both resolve against a list that stored neither."""
    parts = token.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end]).strip("-_.")
        if candidate and (why := _ALL_DIGESTS.get(digest(candidate))):
            return why
    return None


def scan(text: str) -> tuple[str, str] | None:
    for m in _CANDIDATE.finditer(text):
        token = m.group(0)
        if why := denied(token):
            return token, why
    return None


def tree_hits() -> list[str]:
    """Only git-tracked files. An untracked local config or a `__pycache__` carrying the
    developer's own home path is not something we publish, and flagging it makes the gate noise
    that a developer learns to pass with, which is how item 12 stayed open."""
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout.split("\0")
    hits: list[str] = []
    for rel in tracked:
        if not rel or rel in ALLOWED:
            continue
        path = ROOT / rel
        if path.suffix.lower() not in TEXT_SUFFIXES or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if found := scan(line):
                token, why = found
                hits.append(f"{rel}:{i}: {token!r} is a {why}; use an invented name instead")
    return hits


def commit_hits(since: str) -> list[str]:
    """Commit messages are permanent and public once pushed, so they are checked separately: a
    file can be edited, a pushed message cannot, which is what PUBLISHED records."""
    try:
        out = subprocess.run(
            ["git", "log", "--format=%H%x00%s%n%b%x01", f"{since}..HEAD"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return []
    hits = []
    for entry in out.split("\x01"):
        if "\x00" not in entry:
            continue
        sha, message = entry.strip().split("\x00", 1)
        if sha[:9] in PUBLISHED:
            continue
        if found := scan(message):
            token, why = found
            hits.append(f"commit {sha[:9]}: message names {token!r}, a {why}")
    return hits


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--hash":
        if len(argv) < 2:
            print("usage: scrub_check.py --hash <name>", file=sys.stderr)
            return 2
        for name in argv[1:]:
            print(f'    "{digest(name)}": "",  # fill in the category, not the name')
        return 0

    external = extra_digests()
    _ALL_DIGESTS.update(DENIED_DIGESTS)
    _ALL_DIGESTS.update(external)

    since = argv[0] if argv else ""
    if not since:
        try:
            since = subprocess.run(
                ["git", "describe", "--tags", "--abbrev=0"],
                cwd=ROOT, capture_output=True, text=True, check=True,
            ).stdout.strip()
        except subprocess.CalledProcessError:
            since = ""

    hits = tree_hits() + (commit_hits(since) if since else [])
    if hits:
        print(f"scrub-check: {len(hits)} published reference(s) to a real host or project\n")
        for h in hits:
            print(f"  {h}")
        print(f"\nRename it, or add the path to ALLOWED in {Path(__file__).name} with a reason.")
        return 1
    scope = f"tree + commits since {since}" if since else "tree"
    # Names, not digests: the count tells a reader whether the external list was picked up at all,
    # which is the failure that would otherwise pass silently as a clean run.
    source = f"{len(DENIED_DIGESTS)} committed + {len(external)} external" if external else f"{len(DENIED_DIGESTS)} committed, no external list"
    print(f"clean: no real host or project names in what we publish ({scope}; {source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
