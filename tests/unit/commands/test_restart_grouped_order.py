"""Grouped `fmx restart` (no `--service`): inside the drained window the order is web, then
redis, then workers -- never redis after the workers resume, which would kill the jobs the
resume just picked back up, voiding the guarantee the drain paid for.

test_restart_drain_suppression.py already pins that redis comes before the workers restart and
the resume (`test_redis_is_bounced_inside_the_drained_window_not_after_the_resume`); this file
adds the web leg into that same ordering chain, which nothing else asserts.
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
def wired():
    bench = MagicMock()
    bench.running = True
    bench.bench_config.deployments.in_progress = None
    bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx", "socketio"]
    bench.workers.compose_file_manager.exists.return_value = True
    bench.workers.compose_file_manager.get_services_list.return_value = ["worker-short"]

    orchestrator = MagicMock()
    orchestrator.rq_already_suspended.return_value = False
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
def test_web_restarts_before_redis_before_workers_inside_the_drain(cli):
    """A redis bounce (or a worker restart) that lands BEFORE web is not wrong by itself, but
    pinning web first here catches a reorder that would move it after redis/workers, which
    would restart redis while the web tier might still be mid-handoff."""
    with wired() as (bench, orchestrator):
        order = MagicMock()
        bench.restart_web_containers_services = order.restart_web
        bench.restart_redis_services_containers = order.restart_redis
        bench.restart_workers_containers_services = order.restart_workers
        orchestrator.resume_workers = order.resume_workers
        result = runner.invoke(cli, ["restart", "x.localhost", "--redis"])

    assert result.exit_code == 0, result.output
    names = [call[0] for call in order.mock_calls]
    assert names == ["restart_web", "restart_redis", "restart_workers", "resume_workers"]


@pytest.mark.timeout(15)
def test_web_only_restart_never_touches_redis_or_workers(cli):
    """`--no-workers --no-redis` is a pure web bounce: nothing else in the ordering chain runs."""
    with wired() as (bench, orchestrator):
        result = runner.invoke(cli, ["restart", "x.localhost", "--no-workers"])

    assert result.exit_code == 0, result.output
    bench.restart_web_containers_services.assert_called_once_with(force=False, recreate=False)
    bench.restart_redis_services_containers.assert_not_called()
    bench.restart_workers_containers_services.assert_not_called()


@pytest.mark.timeout(15)
def test_redis_restart_runs_even_when_web_is_excluded(cli):
    with wired() as (bench, orchestrator):
        order = MagicMock()
        bench.restart_redis_services_containers = order.restart_redis
        bench.restart_workers_containers_services = order.restart_workers
        orchestrator.resume_workers = order.resume_workers
        result = runner.invoke(cli, ["restart", "x.localhost", "--no-web", "--redis"])

    assert result.exit_code == 0, result.output
    bench.restart_web_containers_services.assert_not_called()
    names = [call[0] for call in order.mock_calls]
    assert names == ["restart_redis", "restart_workers", "resume_workers"]
