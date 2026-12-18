"""A refusal that names only the problem strands the person reading it.

Found by triggering every refusal reachable from outside and judging each against one standard:
does it say what to do next, in something runnable. These three failed it -- `fmx bake` with no
input printed its whole help page with no error line anywhere in it, and the restart conflicts
named the pair without saying which half to drop.
"""

import pytest
from typer.testing import CliRunner

from frappe_manager.commands import app

runner = CliRunner()


def test_bake_with_no_input_says_what_it_needs():
    """`bake` has no required argument for the missing-argument error to name, so without this it
    answered a bare run with 200 lines of help that never say anything is wrong."""
    result = runner.invoke(app, ["bake"], env={"COLUMNS": "200"})
    said = " ".join(result.output.split())

    assert result.exit_code == 2
    assert "needs a bench to build" in said
    assert "--apps" in said


# The restart flag conflicts are not reachable from the CLI without a real bench -- the address
# argument's callback resolves before the command body -- so they are exercised where the bench
# is a fixture, in tests/unit/commands/test_restart_*.
