"""Every live CLI flag is classified (R21, operator decision, 5 December 2026): `unit` -- fmx's own
decision, owned by a test under `tests/`; `e2e` -- a real effect, owned by a case under
`scripts/e2e/matrix/cases/`; `both`; or `untestable` with a one-line reason (needs a real domain,
Cloudflare, ngrok, a GitHub token, a registry push, macOS/VS Code). `tests/flag_classes.toml` is
the checked-in ledger, keyed by command path then flag.

This walks the live Typer/Click app the same way `scripts/docslint.py`'s `fm_flags()` and
`test_command_scope_panels.py` do (`frappe_manager.catalog.every_command`, groups included), and
fails in BOTH directions: a live flag with no entry, and an entry naming a flag the live app no
longer has. It checks that a flag IS classified, not that a test actually asserts it -- a
mention-based check is gameable; `just mutate` on the command layer stays the manual pre-release
check for whether covered code would actually catch a regression.
"""

import sys
import tomllib
from pathlib import Path

import pytest
import typer.main

import frappe_manager.main  # noqa: F401  (registers every command before the walk below)
from frappe_manager.catalog import every_command
from frappe_manager.commands import app

ROOT = Path(__file__).resolve().parents[2]
FLAG_CLASSES_PATH = ROOT / "flag_classes.toml"

# The root group has no name of its own to key the ledger by.
ROOT_NAME = "(root)"

VALID_CLASSES = {"unit", "e2e", "both", "untestable"}


def _command_name(command, prefix: tuple[str, ...]) -> str:
    return ROOT_NAME if not prefix else " ".join(prefix)


def _primary_flag(param) -> str:
    """The same name `catalog.py`'s `_property()` keys a flag by: the first `--long` spelling, or
    the bare name if a param has none (none do today, but a short-only option would land here)."""
    long_opts = [opt for opt in param.opts if opt.startswith("--")]
    return long_opts[0] if long_opts else param.opts[0]


def _live_flags() -> dict[str, set[str]]:
    """Every command/group path (groups included, the way `fm_flags()` and `every_command` do) to
    the set of its OWN flags -- a group's options are declared nowhere else, so skipping groups
    would silently exempt them from classification."""
    group = typer.main.get_command(app)
    found: dict[str, set[str]] = {}

    def walk(node, prefix: tuple[str, ...]):
        name = _command_name(node, prefix)
        flags = {
            _primary_flag(param) for param in node.params if getattr(param, "param_type_name", "") == "option"
        }
        if flags:
            found[name] = flags
        for child_name, child in (getattr(node, "commands", None) or {}).items():
            walk(child, prefix + (child_name,))

    walk(group, ())
    return found


def _every_command_reaches_the_walk() -> None:
    """Guards the walk itself: `every_command` is imported (not reimplemented) so this test and
    `fm_flags()` can never disagree about which commands exist."""
    assert len(every_command(typer.main.get_command(app))) >= len(_live_flags())


def _load_classes() -> dict[str, dict[str, dict]]:
    with open(FLAG_CLASSES_PATH, "rb") as fh:
        return tomllib.load(fh)


@pytest.mark.unit
class TestTheLedgerCoversTheLiveApp:
    def test_the_file_exists_and_is_shaped_right(self):
        assert FLAG_CLASSES_PATH.exists(), f"missing {FLAG_CLASSES_PATH}"
        classified = _load_classes()
        assert isinstance(classified, dict)

    def test_every_live_flag_has_a_class(self):
        """The direction that catches a flag added without updating the ledger."""
        _every_command_reaches_the_walk()
        live = _live_flags()
        classified = _load_classes()
        missing = [
            (command, flag)
            for command, flags in live.items()
            for flag in sorted(flags)
            if flag not in classified.get(command, {})
        ]
        assert not missing, "\n".join(
            f"`fmx {command}` flag `{flag}` has no class in {FLAG_CLASSES_PATH} -- add an entry "
            f'there: [{command!r}]."{flag}" = {{ class = "unit"|"e2e"|"both"|"untestable", ... }}'
            for command, flag in missing
        )

    def test_no_entry_names_a_flag_the_live_app_no_longer_has(self):
        """The other direction: a renamed or removed flag must not leave a stale, silently
        unenforced entry behind -- the ledger is a CONTRACT with the live app, not a diary."""
        live = _live_flags()
        classified = _load_classes()
        stale = [
            (command, flag)
            for command, flags in classified.items()
            for flag in flags
            if flag not in live.get(command, set())
        ]
        assert not stale, "\n".join(
            f"{FLAG_CLASSES_PATH} classifies `fmx {command}` flag `{flag}`, which the live CLI no "
            f"longer has -- remove that entry from {FLAG_CLASSES_PATH}"
            for command, flag in stale
        )


@pytest.mark.unit
class TestEveryEntryIsWellFormed:
    def test_every_class_is_one_of_the_four(self):
        classified = _load_classes()
        bad = [
            (command, flag, entry.get("class"))
            for command, flags in classified.items()
            for flag, entry in flags.items()
            if entry.get("class") not in VALID_CLASSES
        ]
        assert not bad, "\n".join(
            f"{FLAG_CLASSES_PATH}: `fmx {command}` flag `{flag}` has class {cls!r}, not one of "
            f"{sorted(VALID_CLASSES)}"
            for command, flag, cls in bad
        )

    def test_every_untestable_entry_carries_a_reason(self):
        classified = _load_classes()
        bare = [
            (command, flag)
            for command, flags in classified.items()
            for flag, entry in flags.items()
            if entry.get("class") == "untestable" and not entry.get("reason", "").strip()
        ]
        assert not bare, "\n".join(
            f"{FLAG_CLASSES_PATH}: `fmx {command}` flag `{flag}` is `untestable` with no `reason`"
            for command, flag in bare
        )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
