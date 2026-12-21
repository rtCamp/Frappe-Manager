"""`fm services <sub>` with no arguments names what is missing, and the values it accepts.

Every services subcommand takes a required SERVICE_NAME whose allowed values a user cannot
guess, which is why these were originally wired to render the whole help page instead of an
error. That traded one problem for another: `no_args_is_help` prints the page and exits 2 with
no error line anywhere in it, so nothing on screen says what was wrong.

`FMCommand` ends the trade: its missing-argument error enumerates the choices itself, so the
unguessable values are still on screen and the refusal says it is one.
"""

import pytest
from typer.testing import CliRunner

from frappe_manager.commands.services import services_app

runner = CliRunner()

SUBCOMMANDS = ["start", "stop", "restart", "shell"]


@pytest.mark.timeout(15)
@pytest.mark.parametrize("subcommand", SUBCOMMANDS)
def test_bare_subcommand_names_the_missing_argument_and_its_choices(subcommand):
    # Wide terminal: rich folds the choice list to the width, and at the runner's default 80 the
    # assertion below would fail on "nginx-p roxy" rather than on a missing help screen.
    result = runner.invoke(services_app, [subcommand], env={"COLUMNS": "200"})
    output = " ".join(result.output.split())

    assert "Missing argument" in output, "a refusal has to say it refused"
    assert "nginx-proxy" in output, "and list the values nobody can guess"


@pytest.mark.timeout(15)
@pytest.mark.parametrize("subcommand", SUBCOMMANDS)
def test_bare_subcommand_does_not_run_the_command_body(subcommand):
    # Help-instead-of-error still short-circuits: nothing is dispatched, so a
    # missing ctx.obj (no root callback here) can never be touched.
    result = runner.invoke(services_app, [subcommand])

    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert result.exit_code != 0


@pytest.mark.timeout(15)
@pytest.mark.parametrize("subcommand", SUBCOMMANDS)
def test_subcommand_with_an_argument_is_not_diverted_to_help(subcommand):
    # The help divert is keyed on "no arguments" only: once an argument is
    # supplied the command parses and dispatches for real (and then fails on
    # the absent ctx.obj, proving the body was entered).
    result = runner.invoke(services_app, [subcommand, "mariadb"])

    assert "Examples" not in result.output
    assert isinstance(result.exception, TypeError)
