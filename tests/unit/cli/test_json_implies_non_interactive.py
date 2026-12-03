"""A command's own `--json` implies non-interactive, the way `--events json` already did.

This was harmless while every `--json` command was a reader: readers do not prompt. It stopped
being harmless the moment verbs began answering as data -- `fmx prune`, `fmx migrate` and
`fmx self uninstall` all confirm before they act, so the first one reached with a pipe on stdout
would ask a question nobody can see and wait for an answer that never comes.

The flag is read from argv rather than from a parameter because it belongs to the CHILD command,
and the root callback runs before that command's parameters are parsed.
"""

import sys
from unittest.mock import patch

import pytest

from frappe_manager.main import _argv_asks_for_json


@pytest.mark.unit
class TestTheFlagIsSeenBeforeTheCommandParsesIt:
    @pytest.mark.parametrize(
        ("argv", "wants"),
        [
            (["fmx", "prune", "mybench", "--json"], True),
            (["fmx", "migrate", "--dry-run", "--json"], True),
            (["fmx", "self", "uninstall", "--json"], True),
            (["fmx", "prune", "mybench"], False),
            (["fmx", "delete", "mybench", "--yes"], False),
        ],
    )
    def test_a_json_run_is_recognised_wherever_the_flag_sits(self, argv, wants):
        with patch.object(sys, "argv", argv):
            assert _argv_asks_for_json() is wants

    def test_a_json_after_the_separator_belongs_to_the_child_and_is_not_ours(self):
        """`fmx shell BENCH -- cmd --json` runs somebody else's --json inside the container."""
        with patch.object(sys, "argv", ["fmx", "shell", "mybench", "--", "bench", "--json"]):
            assert _argv_asks_for_json() is False

