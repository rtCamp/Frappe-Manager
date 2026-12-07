"""`fmx restart --service NAME --recreate`: nginx caches the addresses it resolves `frappe`/
`socketio` to at config parse, so recreating either of those containers (a NEW container, a new
address) leaves nginx proxying to nothing. A recreate of either name gets nginx bounced too --
unless nginx was itself one of the named services, which already restarted it in the same run.

The grouped path's own version of this trap (`Bench.restart_web_containers_services`) is pinned
in test_site_contract.py; this file is the `--service` path's own copy (`restart.py`'s
`moved_upstreams` check), which has no command-level coverage.
"""

import json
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
    bench.bench_config.deployments.current = None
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


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["frappe", "socketio"])
def test_recreate_of_a_moved_upstream_triggers_the_nginx_followup(cli, svc):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc, "--recreate"])

    assert result.exit_code == 0, result.output
    bench.restart_nginx_service.assert_called_once_with(force=False)


@pytest.mark.timeout(15)
def test_recreate_of_schedule_does_not_move_any_upstream_so_no_followup(cli):
    """schedule has no nginx-facing address: it runs no web server nginx proxies to."""
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "schedule", "--recreate"])

    assert result.exit_code == 0, result.output
    bench.restart_nginx_service.assert_not_called()


@pytest.mark.timeout(15)
def test_recreate_of_a_worker_service_does_not_trigger_the_followup(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "worker-short", "--recreate"])

    assert result.exit_code == 0, result.output
    bench.restart_nginx_service.assert_not_called()


@pytest.mark.timeout(15)
def test_naming_nginx_itself_alongside_the_recreate_skips_the_separate_followup(cli):
    """nginx already restarted in this same run (as one of the named --service values);
    bouncing it a second time would be redundant."""
    with wired() as bench:
        result = runner.invoke(
            cli, ["restart", "x.localhost", "--service", "frappe", "--service", "nginx", "--recreate"]
        )

    assert result.exit_code == 0, result.output
    bench.restart_nginx_service.assert_not_called()
    # nginx still got its one recreate, via the plain per-service path -- --recreate applies to
    # every named service, nginx included.
    bench.docker_client.compose.up.assert_any_call(services=["nginx"], detach=True, pull="never", force_recreate=True)


@pytest.mark.timeout(15)
@pytest.mark.parametrize("svc", ["frappe", "socketio"])
def test_without_recreate_a_supervisor_bounce_never_triggers_the_nginx_followup(cli, svc):
    """No container moved -- the supervisor path restarts the process in place -- so nginx's
    cached addresses are still correct and a bounce would be downtime bought for nothing."""
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", svc])

    assert result.exit_code == 0, result.output
    bench.restart_nginx_service.assert_not_called()


@pytest.mark.timeout(15)
def test_the_followup_is_reported_in_the_json_targets(cli):
    with wired() as bench:
        result = runner.invoke(cli, ["restart", "x.localhost", "--service", "frappe", "--recreate", "--json"])

    assert result.exit_code == 0, result.output
    services = _json_result(result.output)["services"]
    service_names = [s["service"] for s in services]
    assert service_names == ["frappe", "nginx"]
