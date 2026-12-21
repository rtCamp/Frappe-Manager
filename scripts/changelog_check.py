#!/usr/bin/env python3
"""Refuse a commit that ships user-visible behavior with no changelog entry.

Run via `just changelog-check`; CI runs it next to `docs-lint`.

A commit passes if it is internal by rule, carries a ``Changelog: skip`` trailer, or touches
RECORD_PATHS. That last rule is what makes thematic entries work: the commit that starts a
theme writes the entry and its follow-ups edit it, which is the same signal. Keep the
internal-by-rule set generous -- a gate that cries wolf gets bypassed, and a bypassed gate
reports clean.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent

# Where an entry may be recorded. Add "changelog.d/" here when fragments arrive.
# The `.md` spelling is the same file before the docs site moved to MDX: commits
# older than that rename recorded their entry under the old name, and dropping it
# here reports every one of them as unaccounted.
RECORD_PATHS = ("docs/changelog.mdx", "docs/changelog.md")

# Commits before this predate the gate and cannot be given trailers without rewriting published
# history; their entries were written by hand in this commit. It MUST be reachable from the
# branch under audit: an unresolvable sha falls back to the last release tag, which drags the
# range back years and reports hundreds of ancient commits as unaccounted. The earlier value
# (60efd717) was rewritten out of existence and resolved only on clones still holding the orphan.
BASELINE = "9fd4edad"

# Commits whose entry was written after the fact, in one later pass over docs/changelog.mdx.
# The three normal verdicts are all properties of the commit OBJECT, so a commit that shipped
# without an entry can only be cured by rewriting it; naming it here records the entry instead.
# This is not a bypass: each sha is a claim that an entry covering it exists, reviewable in the
# same diff that adds the sha. Prefer moving BASELINE only for a whole prehistory, never for a
# commit someone could still have written an entry for.
COVERED = {
    "85352738",  # switch: record the tag a digest-pinned rollback came from, a defect in the digest entry's own change, never released
    "c2563aa3",  # backup: the dangling-symlink destination, folded into the errors entry it corrects; already pushed
    "c852252b",  # help: the Examples frame, same entry as the frames change it completes; already pushed
    "a953cf3e",  # help: scoping that flattening to typer's renderer, same entry; already pushed
    "c7aab7e4",  # migrate: render the plan outside the spinner
    "bb817939",  # help: the agent epilog's indent, folded into the epilog entry it corrects; already pushed, so no trailer was possible
    "41d25f6b",  # docs-site: llms.txt origin and clean-checkout build, entry written after the push
    "dfcc2f23",  # output: the second progress sweep, same theme as the entry the first one wrote; already pushed
    "5d6f0f46",  # migrate: checklist escape decode, entry written in the merging commit
    "a9c08d52",  # cli: operator suggestions on the exception base
    "65c651df",  # create: announce dotted bench names
    "b204508b",  # bake: warn mount benches
    "238ac761",  # domain: suggest the remove grammar
    "cc98e058",  # services: the blind-proxy wording, covered by the gid entry it rephrases
    "ed3eadbe",  # ssl: address check before the HTTP-01 port guard
    "b7fe30db",  # cli: bare-host --json envelope, covered by the existing one-envelope entry; its trailer was malformed and the commit already pushed
    "03091fac",  # logs/apps list/Ctrl-C/nginx reload wording
    "257da990",  # bench: get_bench no longer starts containers
    "4122f22d",  # services: no empty external_domains.toml on read
    "4b53e0a5",  # services: trusted-proxies writes the gunicorn wrapper
    "f4265171",  # services: trusted-proxies writes the gunicorn wrapper
    "f4191dde",  # nginx: log the visitor's scheme
    "f35c49b9",  # prune: include the benches root in teardown
    "d0fcdd4e",  # prune: include the benches root in teardown
    "67993359",  # stop: workers before services, entry written in the next commit
    "f8be413d",  # migrate: the plan's step gutter, entry written in the commit beside it
    "a0a70073",  # migrate: the capped label column, same plan-layout entry; already pushed, so no trailer was possible
    "860f688a",  # images: the fork's nightly and FMX_IMAGE_PREFIX, entry written in the commit after it; already pushed, so no trailer was possible
    # Merged in from develop, where the entries live in that branch's own release notes.
    # A merged commit can never touch THIS changelog, so the entry covering each was written
    # in the merge: see "Bug Fixes" (migration/migrate/deps) and "Features" (cli: fmx).
    "c6ecbab9",  # cli: install as fmx too, deprecate fm
    "9354ee50",  # migration: name fmx in the recreate-failure hint
    "8b4c9685",  # migration: release the image migration as 0.20.0
    "23cc8ca6",  # migration: v0.19.1 migration so benches receive the new images
    "2d248d36",  # migration: recreate running containers in the v0.19.1 migration
    "15f4aebc",  # migration: back up every compose file fm manages
    "450ce22d",  # migrate: stamp bench state even when the release ships no migration
    "c3f9547f",  # docker: chromium runtime libraries for the chrome PDF generator
    "cabad977",  # deps: require typer-examples 1.1.2 and declare rich
    "12e4ffaf",  # deps: resolve typer-examples from PyPI
    "1d42f4df",  # deps: Node.js patched for CVE-2026-111497
    "c3a06827",  # info: keep markup out of the JSON payload
    "fe4c9542",  # info: name the upload limit on a plain bench's card
    "cc98e058",  # services: blind-proxy wording, covered by the blind-proxy entry
    "f232a62a",  # cli: --help points an agent at the catalogue and the skill
    "a9118430",  # config: 0.20.0's enum repr, entry written once the fix proved operator-visible
}

# Paths that cannot change what a user observes. Deliberately generous.
INTERNAL_PREFIXES = (
    "tests/",
    "scripts/",
    ".github/",
    ".omp/",
    "docs/",  # a docs-only commit documents a change; the change itself is gated
)
INTERNAL_FILES = {
    ".gitignore",
    ".envrc",
    ".env.example",
    "justfile",
    "uv.lock",
    "cliff.toml",
    "AGENTS.md",
    "CLAUDE.md",
}

# Types that never ship behavior. `docs` belongs here: the change it documents is itself gated.
INTERNAL_TYPES = ("chore", "ci", "build", "test", "style", "docs", "revert")
TYPE_RE = re.compile(rf"^({'|'.join(INTERNAL_TYPES)})(\([^)]*\))?!?:", re.I)

SKIP_RE = re.compile(r"^Changelog:\s*skip\b\s*(.*)$", re.I | re.M)


def git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed argv, no shell, no caller-supplied binary
        ("git", *args), cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout


def commit_exists(sha: str) -> bool:
    """Whether the sha names a real commit here, regardless of the gate's current window."""
    return (
        subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ("git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"),
            cwd=ROOT, capture_output=True, check=False,
        ).returncode
        == 0
    )


def last_tag() -> str | None:
    try:
        return git("describe", "--tags", "--abbrev=0").strip() or None
    except subprocess.CalledProcessError:
        return None


def _is_ancestor(a: str, b: str) -> bool:
    return (
        subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ("git", "merge-base", "--is-ancestor", a, b), cwd=ROOT, capture_output=True, check=False
        ).returncode
        == 0
    )


def range_start() -> tuple[str, str]:
    """The newer of the last release tag and the gate baseline, so neither can drag the other back."""
    tag = last_tag()
    if not tag:
        return BASELINE, f"baseline {BASELINE}"
    # --is-ancestor is the only honest comparison here: tag names do not sort against a sha.
    if _is_ancestor(tag, BASELINE):
        return BASELINE, f"baseline {BASELINE}"
    # Neither contains the other: the tag sits on a lineage this branch merged rather than one it
    # descends from, so it says nothing about where this branch's own history starts. A release
    # branch merges main and reaches its tag that way, which widened the window BACKWARDS into the
    # prehistory BASELINE exists to exclude and reported 223 commits as unaccounted.
    if not _is_ancestor(BASELINE, tag):
        return BASELINE, f"baseline {BASELINE}"
    return tag, tag


# ASCII record/field separators: a commit body can contain anything, including the delimiters
# a naive format would pick. These two cannot appear in a git message.
_REC, _FLD = "\x1e", "\x1f"


def walk(start: str) -> list[tuple[str, str, str, list[str]]]:
    """(sha, subject, body, files) per non-merge commit, in ONE git call.

    Three calls per commit was 858 processes and ~7s over a release; this is one and ~0.15s.
    """
    out = git("log", "--no-merges", "--name-only", f"--format={_REC}%H{_FLD}%s{_FLD}%B{_FLD}", f"{start}..HEAD")
    records = []
    for chunk in out.split(_REC):
        if not chunk.strip():
            continue
        sha, subject, body, rest = chunk.split(_FLD, 3)
        files = [f for f in rest.split("\n") if f.strip()]
        records.append((sha, subject, body, files))
    return records


def verdict(sha: str, subject: str, body: str, files: list[str]) -> str:
    """recorded | skipped | internal | unaccounted."""
    if any(f.startswith(RECORD_PATHS) for f in files):
        return "recorded"
    if any(sha.startswith(c) for c in COVERED):
        return "recorded"
    if SKIP_RE.search(body):
        return "skipped"
    if TYPE_RE.match(subject):
        return "internal"
    # An empty file list is an empty commit: nothing shipped.
    if not files or all(f.startswith(INTERNAL_PREFIXES) or f in INTERNAL_FILES for f in files):
        return "internal"
    return "unaccounted"


def main() -> int:
    os.chdir(ROOT)

    if not (ROOT / RECORD_PATHS[0]).exists():
        print(f"changelog-check is not working: {RECORD_PATHS[0]} does not exist")
        return 2

    # An explicit ref points the gate at history it did not police, which is the only way to
    # check the gate itself.
    override = sys.argv[1] if len(sys.argv) > 1 else None
    start, label = (override, override) if override else range_start()
    try:
        records = walk(start)
    except subprocess.CalledProcessError:
        # A shallow clone resolves no range; reporting "clean" there passes a whole release.
        print(f"changelog-check is not working: cannot resolve {start}..HEAD (shallow clone?)")
        return 2

    buckets: dict[str, list[tuple[str, str]]] = {"recorded": [], "skipped": [], "internal": [], "unaccounted": []}
    for sha, subject, body, files in records:
        buckets[verdict(sha, subject, body, files)].append((sha[:8], subject))

    # A COVERED sha that names NO COMMIT IN THE REPOSITORY is a lie the register is still
    # telling: rebased away or mistyped, exempting nothing while looking as if it does.
    #
    # Existence, not membership in this run's window. The window is the newer of BASELINE and the
    # last tag, and a release branch merges main, which brings a newer tag into reach: the window
    # jumps forward and every older entry falls outside it while remaining perfectly valid. That
    # failed the 1.0.0 release PR with ten entries that were neither stale nor wrong.
    if not override:
        stale = sorted(c for c in COVERED if not commit_exists(c))
        if stale:
            print(f"\n  stale COVERED entries ({len(stale)}): {', '.join(stale)}")
            print("       Remove them from scripts/changelog_check.py; they name no commit.")
            return 1

    missing = buckets["unaccounted"]
    print(f"changelog coverage: {len(records)} commits since {label}")
    if missing:
        print(f"\n  unaccounted ({len(missing)}):")
        for sha, subject in missing[:20]:
            print(f"    {sha}  {subject[:88]}")
        if len(missing) > 20:
            print(f"    ... {len(missing) - 20} more")
    print(
        f"\n  recorded: {len(buckets['recorded'])}"
        f"     internal: {len(buckets['internal'])}"
        f"     skipped: {len(buckets['skipped'])}"
    )

    if missing:
        print(
            f"\nerror: {len(missing)} commits ship with no changelog entry.\n"
            f"       Write one in {RECORD_PATHS[0]}, or add a trailer to the commit:\n"
            "           Changelog: skip <why this is invisible to users>"
        )
        return 1

    print(f"\nclean: every commit since {label} is accounted for")
    return 0


if __name__ == "__main__":
    sys.exit(main())
