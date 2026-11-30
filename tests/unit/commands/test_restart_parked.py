"""`fmx restart` on a parked bench (an unfinished `fmx switch`): prints the unfinished-switch
warning once, and must not undo the parking -- a restart is not one of the three ways out
(finish/go back/--dismiss), so workers must stay suspended at the end, same as before it.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.restart import restart

runner = CliRunner()


@pytest.fixture
def cli(tmp_path):
    """Isolated app around the real restart command, with a root ctx.obj."""
    app = typer.Typer()

    @app.callback()
    def _root(ctx: typer.Context):
        ctx.obj = {"services": MagicMock(), "verbose": False}

    app.command("restart")(restart)

    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield app


@contextmanager
def wired(*, parked: bool):
    """Stub out everything past the flag guards: bench, orchestrator, gate."""
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.running = True
    bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    bench.workers.compose_file_manager.exists.return_value = True
    bench.workers.compose_file_manager.get_services_list.return_value = ["worker-short"]

    if parked:
        in_progress = MagicMock()
        in_progress.app_image = "local/x:v2"
        bench.bench_config.deployments.in_progress = in_progress
    else:
        bench.bench_config.deployments.in_progress = None

    orchestrator = MagicMock()
    orchestrator.drain_workers.return_value = True

    with (
        patch("frappe_manager.commands.restart.check_bench_migration_required"),
        patch("frappe_manager.commands.restart.Bench") as bench_cls,
        patch(
            "frappe_manager.site_manager.modules.deploy_orchestrator.DeployOrchestrator",
            return_value=orchestrator,
        ),
    ):
        bench_cls.get_object.return_value = bench
        yield bench, orchestrator


@pytest.mark.timeout(15)
def test_restart_prints_the_warning_once_on_a_parked_bench(cli):
    with wired(parked=True):
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.output.count("did not finish") == 1
    assert "A switch to local/x:v2 did not finish." in result.output
    assert "fmx switch x.localhost local/x:v2" in result.output


@pytest.mark.timeout(15)
def test_restart_prints_nothing_on_a_clean_bench(cli):
    with wired(parked=False):
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert "did not finish" not in result.output


@pytest.mark.timeout(15)
def test_restart_on_a_parked_bench_does_not_resume_workers(cli):
    with (
        wired(parked=True),
        patch("frappe_manager.site_manager.modules.worker_drain.rq_suspended") as rq_suspended_mock,
    ):
        runner.invoke(cli, ["restart", "x.localhost"])

    rq_suspended_mock.assert_called_once()
    assert rq_suspended_mock.call_args.kwargs["resume"] is False


@pytest.mark.timeout(15)
def test_restart_on_a_clean_bench_still_resumes_workers(cli):
    with (
        wired(parked=False),
        patch("frappe_manager.site_manager.modules.worker_drain.rq_suspended") as rq_suspended_mock,
    ):
        runner.invoke(cli, ["restart", "x.localhost"])

    rq_suspended_mock.assert_called_once()
    assert rq_suspended_mock.call_args.kwargs["resume"] is True


@pytest.mark.timeout(15)
def test_restart_skips_the_final_site_check_on_a_parked_bench(cli):
    """The maintenance page the park put up answers 503, not 200/404/401: the probe would
    spend ~90s timing out and fail a bench the warning above already reported."""
    with wired(parked=True) as (bench, _orchestrator):
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_restart_still_runs_the_final_site_check_on_a_clean_bench(cli):
    with wired(parked=False) as (bench, _orchestrator):
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_called_once()
