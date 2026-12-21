"""`fmx switch`'s own CLI body: whether `--drain`/`--no-drain` and `--nginx-image` actually reach
`DeployOrchestrator.deploy()` with the value the operator typed.

The gate's OWN behaviour (suspend-now vs wait-and-drain, which image a rolling swap renders) is
already pinned deeply in test_deploy_orchestrator_contract.py and `_resolve_switch_image` is
pinned in test_deploy_state.py. Nothing, until this file, called the real `switch()` command body
(as opposed to the lock-busy guard in test_switch_lock_busy_message.py) and asserted on the kwargs
it hands `orch().deploy(...)`.
"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import typer
from typer.testing import CliRunner

from frappe_manager.commands.deploy import switch
from frappe_manager.site_manager.bench_config import BenchRuntime

runner = CliRunner()

BENCH = "x.localhost"
TARGET = "local/x:20260101-abc123"


@contextmanager
def _cli(tmp_path):
    app = typer.Typer()

    @app.callback()
    def _root(ctx: typer.Context):
        ctx.obj = {"services": MagicMock(), "verbose": False}

    app.command("switch")(switch)

    benches = tmp_path / "sites"
    (benches / BENCH).mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
        yield app


@contextmanager
def _wired():
    """An image-runtime bench with no parked switch and no rollback history: the plain explicit
    `switch BENCH IMAGE` path, so `_resolve_switch_image` hands the image straight through and
    `_is_backward_migrate` is false -- nothing besides the flag under test decides what happens."""
    bench = MagicMock()
    bench.name = BENCH
    bench.bench_config.runtime = BenchRuntime.image
    bench.bench_config.deployments.in_progress = None
    bench.bench_config.deployments.previous = None

    orchestrator = MagicMock()

    with (
        patch("frappe_manager.commands.deploy.Bench") as bench_cls,
        patch("frappe_manager.commands.deploy.DeployOrchestrator", return_value=orchestrator),
    ):
        bench_cls.get_object.return_value = bench
        yield bench, orchestrator


class TestDrainFlagWiring:
    """`--drain` is `True` by default; the CLI body must hand the orchestrator exactly the
    operator's own choice, not a hardcoded default re-derived some other way."""

    def test_default_invocation_passes_drain_true(self, tmp_path):
        with _cli(tmp_path) as app, _wired() as (_bench, orchestrator):
            result = runner.invoke(app, ["switch", BENCH, TARGET])
        assert result.exit_code == 0, result.output
        assert orchestrator.deploy.call_args.kwargs["drain"] is True

    def test_no_drain_flag_passes_drain_false(self, tmp_path):
        with _cli(tmp_path) as app, _wired() as (_bench, orchestrator):
            result = runner.invoke(app, ["switch", BENCH, TARGET, "--no-drain"])
        assert result.exit_code == 0, result.output
        assert orchestrator.deploy.call_args.kwargs["drain"] is False

    def test_explicit_drain_flag_is_indistinguishable_from_the_default(self, tmp_path):
        """`--drain` spelled out must not be some third state; it is the same `True` the default
        already sends."""
        with _cli(tmp_path) as app, _wired() as (_bench, orchestrator):
            result = runner.invoke(app, ["switch", BENCH, TARGET, "--drain"])
        assert result.exit_code == 0, result.output
        assert orchestrator.deploy.call_args.kwargs["drain"] is True


class TestNginxImageFlagWiring:
    """`--nginx-image` is the operator's explicit companion; omitted, the resolver passes `None`
    through for `DeployOrchestrator` to fill in from the app image's own `fm.nginx.image` label."""

    def test_nginx_image_flag_is_handed_to_the_orchestrator_as_the_deploy_companion(self, tmp_path):
        with _cli(tmp_path) as app, _wired() as (_bench, orchestrator):
            result = runner.invoke(
                app, ["switch", BENCH, TARGET, "--nginx-image", "local/x-nginx:20260101-abc123"]
            )
        assert result.exit_code == 0, result.output
        assert orchestrator.deploy.call_args.args[0] == TARGET
        assert orchestrator.deploy.call_args.kwargs["nginx_image"] == "local/x-nginx:20260101-abc123"

    def test_omitted_nginx_image_is_passed_through_as_none_not_guessed(self, tmp_path):
        """Switch never derives the companion from the app image's name; that guess is exactly
        what the label-resolution in `DeployOrchestrator._resolve_nginx_image` replaces."""
        with _cli(tmp_path) as app, _wired() as (_bench, orchestrator):
            result = runner.invoke(app, ["switch", BENCH, TARGET])
        assert result.exit_code == 0, result.output
        assert orchestrator.deploy.call_args.kwargs["nginx_image"] is None
