"""`fmx start`, `fmx stop` and `fmx apps add` all hold the bench's exclusive lock for their whole
run (`@bench_lock`), same as `restart`/`update`/`switch` already did. Two things ride on it:

* a second command against the same bench refuses instead of racing it (pinned here, by holding
  the lock ourselves and expecting the refusal);
* the leftovers hook (`process_lock._check_bench_leftovers`) runs right after the grip, which is
  what lets `fmx start`/`fmx stop`/`fmx apps add` report a paused-jobs or maintenance-mode leftover
  for the first time -- they reported neither before this.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.apps.add import add_apps
from frappe_manager.commands.start import start
from frappe_manager.commands.stop import stop
from frappe_manager.utils.process_lock import acquire, bench_lock_path

runner = CliRunner()


@pytest.fixture
def cli(tmp_path):
    app = typer.Typer()

    @app.callback()
    def _root(ctx: typer.Context):
        ctx.obj = {"services": MagicMock(), "verbose": False}

    app.command("start")(start)
    app.command("stop")(stop)
    app.command("add")(add_apps)

    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield app


@pytest.mark.timeout(15)
def test_start_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["start", "x.localhost"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output


@pytest.mark.timeout(15)
def test_stop_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["stop", "x.localhost"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output


@pytest.mark.timeout(15)
def test_apps_add_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["add", "x.localhost", "erpnext:version-15"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output
