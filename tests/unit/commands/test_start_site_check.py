"""`fmx start`'s final "is the site being served" check (shared with `fmx restart` through
`BenchOrchestrator.verify_site_serving`).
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
    """Isolated app around the real start command, with a bench directory on disk so the
    parse-time sitename callback passes and the body is what gets exercised."""
    test_app = typer.Typer()
    test_app.command("start")(start)
    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield test_app


def _bench_with_site():
    bench = MagicMock()
    bench.bench_config.sites = {"x.localhost": MagicMock()}
    bench.bench_config.deployments.in_progress = None
    return bench


def test_start_exits_1_when_the_post_start_site_check_fails(cli, monkeypatch):
    """A site that does not come back up must not be reported as a success."""
    bench = _bench_with_site()
    bench.orchestrator.verify_site_serving.side_effect = Exception("boom")
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 1
    assert "Start completed but the site is not being served: boom" in result.output


def test_start_exits_0_when_the_post_start_site_check_passes(cli, monkeypatch):
    """The normal path: start succeeds and the site answers, so the command exits clean."""
    bench = _bench_with_site()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_called_once()


def test_start_confirms_the_shared_proxy_once_the_site_check_passes(cli, monkeypatch):
    """`verify_site_serving` only proves the bench's OWN nginx answers; the SHARED front proxy
    still needs to be asked separately."""
    bench = _bench_with_site()
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    bench.orchestrator.confirm_proxy_serving.assert_called_once_with()


def test_start_never_confirms_the_shared_proxy_when_the_site_check_fails(cli, monkeypatch):
    """A bench that did not come back up is not a case to then ask the proxy about."""
    bench = _bench_with_site()
    bench.orchestrator.verify_site_serving.side_effect = Exception("boom")
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    bench.orchestrator.confirm_proxy_serving.assert_not_called()


def test_start_skips_the_check_on_a_bench_only_bench(cli, monkeypatch):
    """No site recorded (`--bench-only`) means nothing for the nginx probe to ask about."""
    bench = MagicMock()
    bench.bench_config.sites = None
    monkeypatch.setattr(start_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(start_mod, "check_bench_migration_required", lambda *a, **k: None)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert result.exit_code == 0
    bench.orchestrator.verify_site_serving.assert_not_called()
