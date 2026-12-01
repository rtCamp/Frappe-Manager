"""`fmx start`, `fmx stop`, `fmx apps add`, `fmx telemetry enable/disable` and `fmx ssl
add/remove` (bench mode) all hold the bench's exclusive lock for their whole run, same as
`restart`/`update`/`switch` already did. Two things ride on it:

* a second command against the same bench refuses instead of racing it (pinned here, by holding
  the lock ourselves and expecting the refusal);
* the leftovers hook (`process_lock._check_bench_leftovers`) runs right after the grip, which is
  what lets `fmx start`/`fmx stop`/`fmx apps add` report a paused-jobs or maintenance-mode leftover
  for the first time -- they reported neither before this.

`ssl add`/`remove` resolve their bench from the `BENCH/DOMAIN` address inside their own body
(`--standalone` gives the same argument an external domain instead), so they take the grip with
`bench_lock_scope` rather than the `@bench_lock` decorator the others use; the refusal reads the
same either way.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.apps.add import add_apps
from frappe_manager.commands.ssl.add import add_certificate
from frappe_manager.commands.ssl.remove import remove_certificate
from frappe_manager.commands.start import start
from frappe_manager.commands.stop import stop
from frappe_manager.commands.telemetry.disable import disable as telemetry_disable
from frappe_manager.commands.telemetry.enable import enable as telemetry_enable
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
    app.command("telemetry-enable")(telemetry_enable)
    app.command("telemetry-disable")(telemetry_disable)
    app.command("ssl-add")(add_certificate)
    app.command("ssl-remove")(remove_certificate)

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


@pytest.mark.timeout(15)
def test_telemetry_enable_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["telemetry-enable", "x.localhost"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output


@pytest.mark.timeout(15)
def test_telemetry_disable_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["telemetry-disable", "x.localhost"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output


@pytest.mark.timeout(15)
def test_ssl_add_refuses_while_another_operation_holds_the_bench_lock(cli):
    """Bench mode: `address` is already the bench name by the time `bench_lock_scope` runs,
    resolved from `BENCH/DOMAIN` by the body, not by a typer callback the decorator could see."""
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["ssl-add", "x.localhost/example.com", "--dev"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output


@pytest.mark.timeout(15)
def test_ssl_remove_refuses_while_another_operation_holds_the_bench_lock(cli):
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True, holder="switch")
    try:
        result = runner.invoke(cli, ["ssl-remove", "x.localhost/example.com"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert "x.localhost is busy: switch" in result.output
