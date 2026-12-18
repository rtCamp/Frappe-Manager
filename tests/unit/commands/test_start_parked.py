"""`fmx start` on a parked bench (an unfinished `fmx switch`): prints the unfinished-switch
warning once and proceeds unchanged -- `start` neither repairs nor refuses parking.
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


def _bench(*, parked: bool):
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.bench_config.sites = {"x.localhost": MagicMock()}
    if parked:
        in_progress = MagicMock()
        in_progress.app_image = "local/x:v2"
        bench.bench_config.deployments.in_progress = in_progress
    else:
        bench.bench_config.deployments.in_progress = None
    return bench


def test_start_prints_the_warning_once_on_a_parked_bench(cli, monkeypatch):
    bench = _bench(parked=True)
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.output.count("did not finish") == 1
    assert "A switch to local/x:v2 did not finish." in result.output
    assert "fmx switch x.localhost local/x:v2" in result.output
    assert "fmx switch x.localhost --previous --restore-db" in result.output


def test_start_prints_nothing_on_a_clean_bench(cli, monkeypatch):
    bench = _bench(parked=False)
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert "did not finish" not in result.output


def test_start_skips_the_final_site_check_on_a_parked_bench(cli, monkeypatch):
    """The maintenance page the park put up answers 503, not 200/404/401: the probe would
    spend ~90s timing out and fail a bench the warning above already reported."""
    bench = _bench(parked=True)
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_not_called()
    bench.orchestrator.confirm_proxy_serving.assert_not_called()


def test_start_still_runs_the_final_site_check_on_a_clean_bench(cli, monkeypatch):
    bench = _bench(parked=False)
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_called_once()
