"""The bench-tier rewrite (`_service_rename_bench`) used to only patch compose files on disk:
a bench migrated through this path (restored from backup, or migrated later via the bench
gate, after the services-tier sweep already ran) kept its PRE-rewrite containers running on
the OLD images/config, invisible to the migration and only ever reported -- never fixed -- by
`fmx start`'s own drift warning. Same gap for admin tools: `_bump_admin_tools_adminer` bumped
the Adminer image/volumes on disk and left a running `adminer` container on the old shape.

Measured on the e2e host (M3, M7, M10, M12): `fmx migrate` then `fmx start` on a migrated
bench reported "N container(s) ... do not match their compose file" and did nothing about it.
"""

from pathlib import Path
from unittest.mock import MagicMock

from ruamel.yaml import YAML

from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_constants import DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import ADMINER_VOLUMES, MigrationV100


def _migration() -> MigrationV100:
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    migration.output = MagicMock()
    migration._start_bench = MagicMock()
    return migration


def _bench(name="shop.localhost", running=True):
    bench = MagicMock()
    bench.name = name
    bench.running = running
    return bench


class TestServiceRenameBenchRecreates:
    """`_service_rename_bench`'s own decision: recreate only a RUNNING bench whose compose the
    rewrite actually changed, never a stopped one and never a no-op re-run."""

    def test_a_running_bench_whose_compose_actually_changed_is_recreated(self):
        migration = _migration()
        migration._rewrite_bench_files = MagicMock(return_value=True)
        bench = _bench(running=True)

        migration._service_rename_bench(bench)

        bench.compose.down.assert_called_once_with(
            remove_orphans=True, volumes=False, timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS, stream=False
        )
        migration._start_bench.assert_called_once_with(bench)

    def test_a_rewrite_that_changes_nothing_leaves_a_running_bench_alone(self):
        """An idempotent re-run (dev build, or a bench already current) must not cost downtime
        for a recreate nothing on disk actually needs."""
        migration = _migration()
        migration._rewrite_bench_files = MagicMock(return_value=False)
        bench = _bench(running=True)

        migration._service_rename_bench(bench)

        bench.compose.down.assert_not_called()
        migration._start_bench.assert_not_called()

    def test_a_stopped_bench_is_not_started_even_if_its_compose_changed(self):
        """A bench the operator stopped on purpose stays stopped; the rewrite still applies to
        the file, but `fmx start` is the operator's call to make, not this migration's."""
        migration = _migration()
        migration._rewrite_bench_files = MagicMock(return_value=True)
        bench = _bench(running=False)

        migration._service_rename_bench(bench)

        bench.compose.down.assert_not_called()
        migration._start_bench.assert_not_called()


def _write_legacy_bench_compose(bench_path: Path) -> None:
    bench_path.mkdir(parents=True)
    (bench_path / "docker-compose.yml").write_text(
        "services:\n"
        "  frappe:\n"
        "    image: ghcr.io/rtcamp/frappe-manager-frappe:v0.20.0\n"
        "    networks:\n"
        "      site-network: {}\n"
        "      backend-network: {}\n"
    )


class TestRewriteBenchFilesReportsWhatItDid:
    """`_rewrite_bench_files`'s return value is what `_service_rename_bench` reads to decide
    whether a recreate is even needed -- it must be true the first time a legacy bench is
    touched and false on an idempotent re-run."""

    def test_a_legacy_bench_reports_changed(self, tmp_path, monkeypatch):
        bench_path = tmp_path / "shop.localhost"
        _write_legacy_bench_compose(bench_path)

        migration = MigrationV100.__new__(MigrationV100)
        migration.output = MagicMock()
        migration.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")
        migration._get_image_tag_for_migration = MagicMock(return_value="v1.0.0")
        monkeypatch.setattr(
            "frappe_manager.site_manager.modules.bench_docker.get_proxy_ip_on_frontend", lambda: None
        )
        bench = MagicMock()
        bench.name = "shop.localhost"
        bench.path = bench_path

        changed = migration._rewrite_bench_files(bench)

        assert changed is True

    def test_re_running_on_an_already_migrated_bench_reports_no_change(self, tmp_path, monkeypatch):
        bench_path = tmp_path / "shop.localhost"
        _write_legacy_bench_compose(bench_path)

        migration = MigrationV100.__new__(MigrationV100)
        migration.output = MagicMock()
        migration.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")
        migration._get_image_tag_for_migration = MagicMock(return_value="v1.0.0")
        monkeypatch.setattr(
            "frappe_manager.site_manager.modules.bench_docker.get_proxy_ip_on_frontend", lambda: None
        )
        bench = MagicMock()
        bench.name = "shop.localhost"
        bench.path = bench_path

        first = migration._rewrite_bench_files(bench)
        second = migration._rewrite_bench_files(bench)

        assert first is True
        assert second is False


ADMINER_COMPOSE = (
    "services:\n"
    "  adminer:\n"
    "    image: adminer:4\n"
    "    environment:\n"
    "      ADMINER_DEFAULT_SERVER: mariadb\n"
)


def _admin_tools_migration(tmp_path) -> tuple[MigrationV100, MagicMock]:
    migration = MigrationV100.__new__(MigrationV100)
    migration.output = MagicMock()
    migration.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")
    migration._heal_adminer_mount = MagicMock()
    migration._recreate_adminer_container = MagicMock()
    migration._container_running = MagicMock(return_value=False)
    bench = MagicMock()
    bench.name = "shop.localhost"
    return migration, bench


class TestAdminToolsAdminerBump:
    """Admin tools run independent of the main bench: a STOPPED bench can still leave `adminer`
    up on the pre-bump image, and it must be recreated -- but only when it actually is up, so
    this never turns admin tools back on for an operator who disabled them."""

    def test_an_already_current_adminer_is_left_alone(self, tmp_path):
        migration, bench = _admin_tools_migration(tmp_path)
        compose_path = tmp_path / "docker-compose.admin-tools.yml"
        yaml = YAML()
        data = yaml.load(ADMINER_COMPOSE)
        data["services"]["adminer"]["image"] = "adminer:5"
        del data["services"]["adminer"]["environment"]
        data["services"]["adminer"]["volumes"] = ADMINER_VOLUMES
        with compose_path.open("w") as f:
            yaml.dump(data, f)
        bench.path = tmp_path

        migration._bump_admin_tools_adminer(bench)

        migration._recreate_adminer_container.assert_not_called()
        migration._heal_adminer_mount.assert_not_called()

    def test_a_running_adminer_needing_the_bump_is_recreated(self, tmp_path):
        migration, bench = _admin_tools_migration(tmp_path)
        bench.path = tmp_path
        (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMINER_COMPOSE)
        migration._container_running.return_value = True

        migration._bump_admin_tools_adminer(bench)

        migration._recreate_adminer_container.assert_called_once()
        assert "adminer:5" in (tmp_path / "docker-compose.admin-tools.yml").read_text()

    def test_a_stopped_adminer_needing_the_bump_is_not_started(self, tmp_path):
        """The compose still gets the bump on disk; only the recreate (which would start a
        container that was off) is withheld."""
        migration, bench = _admin_tools_migration(tmp_path)
        bench.path = tmp_path
        (tmp_path / "docker-compose.admin-tools.yml").write_text(ADMINER_COMPOSE)
        migration._container_running.return_value = False

        migration._bump_admin_tools_adminer(bench)

        migration._recreate_adminer_container.assert_not_called()
        assert "adminer:5" in (tmp_path / "docker-compose.admin-tools.yml").read_text()
