"""`fmx start` only starts: the rewrite/recreate flags are gone outright (no deprecation
period), and a container drift is reported rather than acted on.
"""

import importlib
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.start import start

start_mod = importlib.import_module("frappe_manager.commands.start")

runner = CliRunner()


@pytest.fixture
def cli(tmp_path):
    test_app = typer.Typer()
    test_app.command("start")(start)
    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield test_app


@pytest.mark.parametrize(
    "flag",
    [
        "--force",
        "-f",
        "--reconfigure-supervisor",
        "--reconfigure-common-site-config",
        "--reconfigure-workers",
        "--include-default-workers",
        "--include-custom-workers",
        "--sync-dev-packages",
    ],
)
def test_the_rewrite_and_recreate_flags_no_longer_exist(cli, flag):
    """INVERTED. These used to be accepted by `start`; the whole point of this command's
    redesign is that none of them are, with no deprecation period."""
    result = runner.invoke(cli, ["x.localhost", flag])

    assert result.exit_code == 2
    assert "No such option" in result.output


def _bench(*, services=8):
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.bench_config.sites = {"x.localhost": MagicMock()}
    bench.bench_config.deployments.in_progress = None
    bench.workers.compose_file_manager.exists.return_value = True
    bench.workers.compose_file_manager.get_services_list.return_value = ["long-worker", "short-worker"]
    return bench


def test_a_mismatch_is_reported_and_names_restart_recreate(cli, monkeypatch):
    bench = _bench()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)
    monkeypatch.setattr(start_mod, "mismatched_containers", lambda b: ["long-worker", "short-worker", "short-worker"])
    monkeypatch.setattr(start_mod, "missing_web_containers", lambda b: [])

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    assert "3 worker container(s) do not match their compose file." in result.output
    assert "Run 'fmx restart x.localhost --recreate' to apply it" in result.output


def test_a_mismatch_outside_the_workers_compose_drops_the_worker_word(cli, monkeypatch):
    bench = _bench()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)
    monkeypatch.setattr(start_mod, "mismatched_containers", lambda b: ["frappe"])
    monkeypatch.setattr(start_mod, "missing_web_containers", lambda b: [])

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    assert "1 container(s) do not match their compose file." in result.output
    assert "worker container(s)" not in result.output


def test_no_mismatch_means_no_warning_and_nothing_recreated(cli, monkeypatch):
    bench = _bench()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)
    monkeypatch.setattr(start_mod, "mismatched_containers", lambda b: [])
    monkeypatch.setattr(start_mod, "missing_web_containers", lambda b: [])

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    assert "do not match their compose file" not in result.output
    bench.start.assert_called_once_with()
    # `start` takes no `--recreate`/`--force` path at all: nothing it calls can force-recreate.
    bench.docker_client.compose.up.assert_not_called()


def test_a_missing_web_container_is_reported_and_exits_1(cli, monkeypatch):
    """B8: a container count that silently omits frappe/nginx/socketio must not be reported as
    success -- the site cannot be served without one of them."""
    bench = _bench()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)
    monkeypatch.setattr(start_mod, "mismatched_containers", lambda b: [])
    monkeypatch.setattr(start_mod, "missing_web_containers", lambda b: ["frappe"])

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 1
    assert "No web container under fmx's name for x.localhost; the site cannot be served." in result.output
    assert "Run fmx restart x.localhost --recreate." in result.output
    bench.orchestrator.verify_site_serving.assert_not_called()


def test_no_missing_web_container_means_no_warning(cli, monkeypatch):
    bench = _bench()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)
    monkeypatch.setattr(start_mod, "mismatched_containers", lambda b: [])
    monkeypatch.setattr(start_mod, "missing_web_containers", lambda b: [])

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    assert "No web container" not in result.output

