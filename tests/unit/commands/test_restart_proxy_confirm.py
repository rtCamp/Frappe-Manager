"""`fmx restart` used to report success the instant the bench's own `verify_site_serving` probe
passed, without ever asking the SHARED front proxy (`fm_nginx-proxy`) whether it had actually
picked up a recreated/restarted nginx container -- the same gap `fmx create`/`fmx start` had
(`test_bench_orchestrator_proxy_confirm.py`). `restart` now calls
`BenchOrchestrator.confirm_proxy_serving()` right alongside `verify_site_serving`, in the grouped
path (plain and `--recreate`) and in the `--service` path, and skips it on a parked bench or one
with no sites -- same as `verify_site_serving` itself.

`bench.orchestrator` is a plain `MagicMock` attribute here: these pin WHEN restart calls
`confirm_proxy_serving`, not what it does once called (that's pinned against the real
implementation in `test_bench_orchestrator_proxy_confirm.py`).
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
def wired(*, parked: bool = False, sites: bool = True):
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.running = True
    bench.bench_config.deployments.in_progress = MagicMock() if parked else None
    bench.bench_config.sites = {"x.localhost": MagicMock()} if sites else {}
    bench.compose_file_manager.get_services_list.return_value = [
        "frappe",
        "nginx",
        "socketio",
        "redis-cache",
        "redis-queue",
    ]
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
        yield bench


@pytest.mark.timeout(15)
def test_grouped_plain_restart_confirms_the_proxy(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


@pytest.mark.timeout(15)
def test_grouped_recreate_restart_also_confirms_the_proxy(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--recreate"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


@pytest.mark.timeout(15)
def test_grouped_restart_never_fails_when_the_proxy_confirm_warns(cli):
    """`confirm_proxy_serving` only ever warns -- a slow/never-confirming proxy must not turn a
    successful restart into a failed command."""
    with wired() as bench:
        bench.orchestrator.confirm_proxy_serving.side_effect = None
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0, result.output


@pytest.mark.timeout(15)
def test_grouped_restart_skips_the_proxy_confirm_when_web_and_nginx_are_both_excluded(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--no-web", "--redis"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_grouped_restart_skips_the_proxy_confirm_on_a_parked_bench(cli):
    with wired(parked=True) as bench:
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_grouped_restart_skips_the_proxy_confirm_when_the_bench_has_no_sites(cli):
    with wired(sites=False) as bench:
        result = runner.invoke(cli, ["restart", "x.localhost"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_service_path_confirms_the_proxy_when_nginx_is_named(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "nginx"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


@pytest.mark.timeout(15)
def test_service_path_confirms_the_proxy_when_frappe_is_named(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "frappe"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


@pytest.mark.timeout(15)
def test_service_path_skips_the_proxy_confirm_for_an_unrelated_service(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "redis-cache"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_service_path_skips_the_proxy_confirm_on_a_parked_bench(cli):
    with wired(parked=True) as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "nginx"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


@pytest.mark.timeout(15)
def test_service_path_skips_the_proxy_confirm_when_the_bench_has_no_sites(cli):
    with wired(sites=False) as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "nginx"])

    assert result.exit_code == 0, result.output
    bench.orchestrator.confirm_proxy_serving.assert_not_called()
