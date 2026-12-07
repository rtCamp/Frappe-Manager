"""The four `fmx start` rewrite/recreate flags, moved to `fmx update`: each plans, confirms,
drains and supports `--dry-run`, unlike the old `start` arms that touched the bench on the spot.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.update import update
from frappe_manager.site_manager.bench_config import FMBenchEnvType
from frappe_manager.site_manager.exceptions import BenchOperationException
from frappe_manager.site_manager.modules.bench_supervisor import BenchSupervisor
from tests.unit.commands.test_update_and_deploy_contract import BENCH, UpdateWorld, world  # noqa: F401

pytestmark = pytest.mark.timeout(15)

runner = CliRunner()


def _seed_common_site_config(w: UpdateWorld, **extra) -> Path:
    path = w.bench_path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"db_host": "mariadb", **extra}))
    return path


class TestWorkerScopeGuard:
    """The CLI-layer guard needs a real click `Context` (it reads parameter sources), so it is
    exercised through a real `Typer` app rather than `UpdateWorld`'s mocked one."""

    @pytest.fixture
    def cli(self, tmp_path):
        app = typer.Typer()

        @app.callback()
        def _root(ctx: typer.Context):
            ctx.obj = {"services": None, "site": None}

        app.command("update")(update)
        benches = tmp_path / "sites"
        (benches / "x.localhost").mkdir(parents=True)
        with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", benches):
            yield app

    def test_worker_scope_flag_without_reconfigure_workers_is_refused(self, cli):
        result = runner.invoke(cli, ["update", "x.localhost", "--no-include-custom-workers"])

        assert result.exit_code == 2
        assert "--reconfigure-workers" in result.output

    def test_the_same_flag_passes_once_reconfigure_workers_is_named(self, cli):
        result = runner.invoke(cli, ["update", "x.localhost", "--no-include-custom-workers", "--reconfigure-workers"])

        assert "only apply with --reconfigure-workers" not in result.output


class TestReconfigureSupervisor:
    def test_plans_a_drained_restart_of_both_tiers(self, world):  # noqa: F811
        world.run(reconfigure_supervisor=True)

        world.bench.supervisor.setup_supervisor.assert_called_once_with(world.bench.path, force=True)
        world.orchestrator.drain_workers.assert_called_once_with()
        world.orchestrator.resume_workers.assert_called_once_with()
        world.bench.restart_web_containers_services.assert_called_once_with(use_container_restart=False)
        world.bench.restart_workers_containers_services.assert_called_once_with(use_container_restart=False)

    def test_dry_run_plans_but_touches_nothing(self, world):  # noqa: F811
        world.run(reconfigure_supervisor=True, dry_run=True)

        world.bench.supervisor.setup_supervisor.assert_not_called()
        world.orchestrator.drain_workers.assert_not_called()
        assert any("regenerate supervisord config" in c for c in world.prints)

    def test_a_reserved_custom_worker_name_is_refused_before_the_template_renders(self, world):  # noqa: F811
        """D8: a `workers` entry named after a built-in queue (here "default") must stop the
        regenerate before any `.fm.supervisor.conf` is written, naming it 'reserved'."""
        _seed_common_site_config(world, workers={"default": {"timeout": 60}})
        world.bench.supervisor = BenchSupervisor(MagicMock(), world.config, world.bench.name, output_handler=world.output)

        with pytest.raises(BenchOperationException, match="reserved"):
            world.run(reconfigure_supervisor=True)

        config_dir = world.bench_path / "workspace" / "frappe-bench" / "config"
        assert not list(config_dir.glob("*.fm.supervisor.conf"))

    def test_an_invalid_custom_worker_name_is_refused_before_the_template_renders(self, world):  # noqa: F811
        """The other refusal spelling: a queue name failing the pattern check, never a reserved
        collision, must still be caught before `CustomWorkerSpec` or the template ever sees it."""
        _seed_common_site_config(world, workers={"my queue!": {"timeout": 60}})
        world.bench.supervisor = BenchSupervisor(MagicMock(), world.config, world.bench.name, output_handler=world.output)

        with pytest.raises(BenchOperationException, match="invalid"):
            world.run(reconfigure_supervisor=True)

        config_dir = world.bench_path / "workspace" / "frappe-bench" / "config"
        assert not list(config_dir.glob("*.fm.supervisor.conf"))



class TestReconfigureCommonSiteConfig:
    def test_rewrites_the_file_atomically_and_restarts_web_only(self, world):  # noqa: F811
        path = _seed_common_site_config(world)

        world.run(reconfigure_common_site_config=True)

        written = json.loads(path.read_text())
        # fmx's defaults (redis wiring, install_apps, ports, developer_mode) land on top of the
        # untouched db_host, which has no fmx-managed key of its own.
        assert written["db_host"] == "mariadb"
        assert written["redis_queue"] == "redis://fm__mybench__redis-queue:6379"
        world.bench.restart_web_containers_services.assert_called_once_with(use_container_restart=False)
        world.bench.restart_workers_containers_services.assert_not_called()
        # No stray temp file left in `sites/`: the swap used `os.replace`, not an in-place write.
        leftovers = [p for p in path.parent.iterdir() if p != path]
        assert leftovers == []

    def test_dry_run_leaves_the_file_untouched(self, world):  # noqa: F811
        path = _seed_common_site_config(world)
        before = path.read_text()

        world.run(reconfigure_common_site_config=True, dry_run=True)

        assert path.read_text() == before


class TestReconfigureWorkers:
    def test_regenerates_and_recreates_after_a_drain(self, world):  # noqa: F811
        world.run(reconfigure_workers=True)

        world.orchestrator.drain_workers.assert_called_once_with()
        world.bench.sync_workers_compose.assert_called_once_with(
            force_recreate=True, include_default_workers=True, include_custom_workers=True
        )
        # Its own recreate already bounces the workers; the generic restart pass must not run a
        # second, redundant cycle on top of it.
        world.bench.restart_workers_containers_services.assert_not_called()

    def test_worker_scope_flags_are_forwarded(self, world):  # noqa: F811
        world.run(reconfigure_workers=True, include_default_workers=False)

        world.bench.sync_workers_compose.assert_called_once_with(
            force_recreate=True, include_default_workers=False, include_custom_workers=True
        )


class TestSyncDevPackages:
    def test_a_dev_bench_installs_and_restarts_both_tiers(self, world):  # noqa: F811
        world.config.environment_type = FMBenchEnvType.dev

        world.run(sync_dev_packages=True)

        world.bench.install_dev_packages.assert_called_once_with()
        world.bench.remove_dev_packages.assert_not_called()
        world.orchestrator.drain_workers.assert_called_once_with()
        world.bench.restart_web_containers_services.assert_called_once_with(use_container_restart=False)
        world.bench.restart_workers_containers_services.assert_called_once_with(use_container_restart=False)

    def test_a_prod_bench_removes_them_instead(self, world):  # noqa: F811
        world.config.environment_type = FMBenchEnvType.prod

        world.run(sync_dev_packages=True)

        world.bench.remove_dev_packages.assert_called_once_with()
        world.bench.install_dev_packages.assert_not_called()
