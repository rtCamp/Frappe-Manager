"""Contract test for B158: `fmx apps add` refuses before touching anything -- no stash, no
app replaced, no container restarted -- when one of the requested repositories fails the
existence/auth preflight. `graft_apps` always clones into a fresh temp dir (bench_app.py), so
every override app is checked; the classification itself (network/not-found/auth) is pinned in
tests/unit/site_manager/test_app_config.py, not here."""

from importlib import import_module
from unittest.mock import MagicMock

import pytest
import typer

from frappe_manager.site_manager.bench_config import (
    AppBatchValidationResult,
    AppConfig,
    AppValidationResult,
    BenchRuntime,
)

add_cmd = import_module("frappe_manager.commands.apps.add")

BENCH = "mybench.localhost"


class _NoSpinner:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _bench() -> MagicMock:
    bench = MagicMock(name="Bench")
    bench.name = BENCH
    bench.running = True
    bench.bench_config.runtime = BenchRuntime.mount
    bench.bench_config.github_token = None
    return bench


def test_an_unreachable_or_missing_repo_refuses_before_graft_apps_runs(monkeypatch):
    app = AppConfig(name="erpnext", repo="frappe/erpnext")
    bench = _bench()
    failure = AppBatchValidationResult(
        results=[
            AppValidationResult(
                app_name="erpnext",
                repo="frappe/erpnext",
                ref=None,
                success=False,
                auth_method=None,
                validated_url=None,
                error_message="erpnext (frappe/erpnext): Repository not found on GitHub",
            ),
        ],
    )

    with (
        pytest.MonkeyPatch.context() as mp,
    ):
        mp.setattr(add_cmd, "Bench", MagicMock(get_object=MagicMock(return_value=bench)))
        mp.setattr(add_cmd, "check_bench_migration_required", MagicMock())
        mp.setattr(add_cmd, "DeployOrchestrator", MagicMock())
        mp.setattr(add_cmd, "spinner", _NoSpinner)
        mp.setattr(AppConfig, "validate_repos_batch", classmethod(lambda cls, apps, token, max_workers=10: failure))

        ctx = MagicMock()
        ctx.obj = {"services": MagicMock()}

        with pytest.raises(typer.Exit) as excinfo:
            add_cmd.add_apps(ctx, address=BENCH, apps=[app], github_token=None, drain=True)

    assert excinfo.value.exit_code == 1
    bench.app_manager.graft_apps.assert_not_called()
    bench.restart_web_containers_services.assert_not_called()
    bench.restart_workers_containers_services.assert_not_called()
