"""Flag-conflict guards for `fm restart` (drain-by-default UX).

The drain gate defaults to on; killing work requires explicit words. These
tests pin the conflict matrix: explicit `--drain` conflicts with `--force`
and `--service`, `--force` conflicts with `--rolling`, while `--force` or
`--service` alone silently imply no-drain and proceed past flag validation.
"""

import importlib
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.restart import restart

restart_mod = importlib.import_module("frappe_manager.commands.restart")

runner = CliRunner()


@pytest.fixture
def cli(tmp_path):
    """Isolated app around the real restart command.

    The bench directory exists on disk so the parse-time sitename callback
    passes and the body's flag guards are what gets exercised.
    """
    test_app = typer.Typer()
    test_app.command("restart")(restart)
    benches = tmp_path / "sites"
    (benches / "x.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield test_app


def test_force_with_explicit_drain_conflicts(cli):
    result = runner.invoke(cli, ["x.localhost", "--force", "--drain"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output
    # Naming the pair is half an answer: a refusal has to leave a way forward.
    assert "Drop --force" in result.output


def test_rolling_with_recreate_conflicts(cli):
    result = runner.invoke(cli, ["x.localhost", "--rolling", "--recreate"])
    assert result.exit_code == 2
    # Flattened: the renderer wraps to the terminal width, mid-sentence.
    assert "Drop whichever you did not mean" in " ".join(result.output.split())


def test_force_with_rolling_conflicts(cli):
    result = runner.invoke(cli, ["x.localhost", "--force", "--rolling"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output
    assert "Drop --force" in result.output


def test_service_with_explicit_drain_conflicts(cli):
    result = runner.invoke(cli, ["x.localhost", "--service", "frappe", "--drain"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output


def test_service_alone_passes_flag_validation(cli):
    # No literal --drain token: the default must not trigger the conflict
    # guard; the command fails later on bench internals instead.
    result = runner.invoke(cli, ["x.localhost", "--service", "frappe"])
    assert "cannot be combined" not in result.output
    assert result.exit_code != 0


def test_force_alone_passes_flag_validation(cli):
    result = runner.invoke(cli, ["x.localhost", "--force"])
    assert "cannot be combined" not in result.output
    assert result.exit_code != 0


def _stopped_bench(monkeypatch):
    """A bench whose containers are not all up."""
    from unittest.mock import MagicMock

    bench = MagicMock()
    bench.running = False
    monkeypatch.setattr(restart_mod.Bench, "get_object", lambda *a, **k: bench)
    monkeypatch.setattr(restart_mod, "check_bench_migration_required", lambda *a, **k: None)
    return bench


@pytest.mark.parametrize("extra", [[], ["--recreate"]])
def test_a_stopped_bench_is_sent_to_fm_start_whichever_path(cli, monkeypatch, extra):
    """`--recreate` used to be advertised here as a restart-and-start route and could not be one:
    a restart only addresses the services in SCOPE, so it brought web and workers up and left
    nginx, redis and the admin tools stopped, then reported the bench healthy. Restart bounces
    what runs; starting a bench is `fm start`, which also reconciles nginx and the proxy entry."""
    _stopped_bench(monkeypatch)

    result = runner.invoke(cli, ["x.localhost", *extra], obj={"services": object()})

    assert result.exit_code == 1
    assert "fmx start x.localhost" in result.output


def test_the_stopped_bench_refusal_no_longer_offers_a_restart_flag(cli, monkeypatch):
    """Naming a flag of this command as the way out is what made the old message wrong."""
    _stopped_bench(monkeypatch)

    result = runner.invoke(cli, ["x.localhost"], obj={"services": object()})

    assert "--recreate" not in result.output
    assert "--container" not in result.output


def test_no_drain_with_force_is_allowed_past_guards(cli):
    # --no-drain is the explicit kill opt-out; combining it with --force is
    # not a contradiction and must not hit the conflict guard.
    result = runner.invoke(cli, ["x.localhost", "--force", "--no-drain"])
    assert "cannot be combined" not in result.output


def test_no_workers_with_explicit_drain_conflicts(cli):
    # Drain runs only over the worker tier; excluding workers while explicitly
    # asking for a drain used to pass silently with no drain at all.
    result = runner.invoke(cli, ["x.localhost", "--no-workers", "--drain"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output


def test_no_workers_with_no_drain_is_allowed_past_guards(cli):
    # Both negative: the outcome (no drain) matches what was asked for.
    result = runner.invoke(cli, ["x.localhost", "--no-workers", "--no-drain"])
    assert "cannot be combined" not in result.output
