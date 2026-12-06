"""`fmx restart --service NAME`: which of three paths a named service takes.

frappe/socketio/schedule have supervisor programs and bounce through them; a name that is one
of the bench's own worker-compose services goes through that compose's docker client instead
(a separate compose file, separate container); everything else (nginx, redis-cache, ...) has no
supervisor program at all and gets a plain container restart. `--recreate`'s contract is
replacing the container, and that applies to every named service alike: it force-recreates that
one container (`compose up --force-recreate`, scoped to just that service) instead of bouncing a
supervisor process in place (frappe/socketio/schedule, which have no "recreate a supervisor
program" operation) or doing a plain `compose restart` (worker services, infra services).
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
def wired():
    """A bench whose main compose defines the code services plus nginx/redis, and whose
    worker compose defines one worker service -- the full set of routing buckets."""
    bench = MagicMock()
    bench.running = True
    bench.bench_config.deployments.in_progress = None
    bench.compose_file_manager.get_services_list.return_value = [
        "frappe",
        "socketio",
        "schedule",
        "nginx",
        "redis-cache",
        "redis-queue",
    ]
    bench.workers.compose_file_manager.exists.return_value = True
    bench.workers.compose_file_manager.get_services_list.return_value = ["worker-short"]

    with (
        patch("frappe_manager.commands.restart.check_bench_migration_required"),
        patch("frappe_manager.commands.restart.Bench") as bench_cls,
    ):
        bench_cls.get_object.return_value = bench
        yield bench


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["frappe", "socketio", "schedule"])
def test_a_supervised_service_restarts_via_supervisor(cli, svc):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc])

    assert result.exit_code == 0, result.output
    bench.restart_supervisor_service.assert_called_once_with(svc, force=False)
    bench.docker_ops.restart_services.assert_not_called()
    bench.workers.docker_client.compose.restart.assert_not_called()


@pytest.mark.timeout(15)
def test_a_worker_compose_service_restarts_via_the_workers_own_docker_client(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "worker-short"])

    assert result.exit_code == 0, result.output
    bench.restart_supervisor_service.assert_called_once_with(
        "worker-short", docker_client_obj=bench.workers.docker_client, force=False
    )
    bench.docker_ops.restart_services.assert_not_called()
    bench.workers.docker_client.compose.restart.assert_not_called()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["nginx", "redis-cache", "redis-queue"])
def test_an_unsupervised_infra_service_gets_a_plain_container_restart(cli, svc):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc])

    assert result.exit_code == 0, result.output
    bench.docker_ops.restart_services.assert_called_once_with([svc], force=False)
    bench.restart_supervisor_service.assert_not_called()
    bench.workers.docker_client.compose.restart.assert_not_called()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["nginx", "redis-cache", "redis-queue"])
def test_recreate_routes_an_unsupervised_infra_service_through_a_force_recreate_too(cli, svc):
    """`--recreate`'s contract is replacing the container, and that matters for infra services
    the same as code ones: a changed compose definition, image, or env only lands on a new
    container, whether or not that service happens to have a supervisor program."""
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc, "--recreate"])

    assert result.exit_code == 0, result.output
    bench.docker_client.compose.up.assert_called_once_with(
        services=[svc], detach=True, pull="never", force_recreate=True
    )
    bench.docker_ops.restart_services.assert_not_called()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["frappe", "socketio", "schedule"])
def test_recreate_routes_a_supervised_service_through_a_force_recreate_instead(cli, svc):
    """There is no "recreate a supervisor program" operation: `--recreate` on a code service
    force-recreates just that one container via the bench's own compose, instead of either
    bouncing the supervisor process or falling back to a plain `compose restart`."""
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc, "--recreate"])

    assert result.exit_code == 0, result.output
    bench.docker_client.compose.up.assert_called_once_with(
        services=[svc], detach=True, pull="never", force_recreate=True
    )
    bench.restart_supervisor_service.assert_not_called()
    bench.docker_ops.restart_services.assert_not_called()


@pytest.mark.timeout(15)
def test_recreate_routes_a_worker_service_through_its_own_docker_client_force_recreate(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "worker-short", "--recreate"])

    assert result.exit_code == 0, result.output
    bench.workers.docker_client.compose.up.assert_called_once_with(
        services=["worker-short"], detach=True, pull="never", force_recreate=True
    )
    bench.workers.docker_client.compose.restart.assert_not_called()
    bench.restart_supervisor_service.assert_not_called()
    bench.docker_ops.restart_services.assert_not_called()


@pytest.mark.timeout(15)
def test_recreate_ignores_force_for_a_worker_service(cli):
    """`--force` only shortens a graceful-stop timeout; a recreate never does an in-place stop,
    so there is no timeout for it to shorten -- the compose up call is the same either way."""
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "worker-short", "--recreate", "--force"])

    assert result.exit_code == 0, result.output
    bench.workers.docker_client.compose.up.assert_called_once_with(
        services=["worker-short"], detach=True, pull="never", force_recreate=True
    )
    bench.workers.docker_client.compose.restart.assert_not_called()
