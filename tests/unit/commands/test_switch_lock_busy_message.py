"""`fmx switch` refuses outright while another operation holds the bench's exclusive lock,
naming who -- unit twin of e2e S1(d) (scripts/e2e/matrix/cases/s_restart_deploy.sh).

`process_lock._acquire_or_refuse`'s message is shared by every `@bench_lock`-decorated command
(pinned generically, prefix-only, in test_bench_mutators_take_the_lock.py), but nothing asserted
the FULL text -- the "(pid N) is running on it. Let it finish, then re-run." tail was never
checked anywhere, and `switch` itself (as opposed to start/stop/apps add/telemetry/ssl) was never
exercised through this path at all.
"""

from unittest.mock import MagicMock, patch

import typer
from typer.testing import CliRunner

from frappe_manager.commands.deploy import switch
from frappe_manager.utils.process_lock import acquire, bench_lock_path

runner = CliRunner()


def _cli(tmp_path):
    app = typer.Typer()

    @app.callback()
    def _root(ctx: typer.Context):
        ctx.obj = {"services": MagicMock(), "verbose": False}

    app.command("switch")(switch)

    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    return app, benches


def test_switch_refuses_naming_the_holder_pid_and_the_full_sentence(tmp_path):
    app, benches = _cli(tmp_path)
    handle = acquire(bench_lock_path("x.localhost"), exclusive=True)
    assert handle is not None
    # The real holder's actual pid is irrelevant to the wording this pins; a literal fake one
    # (matching the e2e case's `printf 'switch (pid 99999)' >&9`) makes the assertion exact
    # instead of chasing this test's own pid.
    bench_lock_path("x.localhost").write_text("switch (pid 99999)")
    try:
        with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
            result = runner.invoke(app, ["switch", "x.localhost"])
    finally:
        handle.close()

    assert result.exit_code == 1
    assert (
        "Bench x.localhost is busy: switch (pid 99999) is running on it. Let it finish, then re-run."
        in " ".join(result.output.split())
    )
