"""
Tests for the v0.20.0 migration (image re-tagging).

v0.20.0 has no structural changes: it only re-tags the fm images in each
bench's generated compose files and stamps ``x-version``. These tests drive
``MigrationV0200`` against real compose files on disk and only mock Docker.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest
from ruamel.yaml import YAML

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench
from frappe_manager.migration_manager.migration_helpers import MigrationBench
from frappe_manager.migration_manager.migrations.migrate_0_20_0 import MigrationV0200

FRAPPE_IMAGE = "ghcr.io/rtcamp/frappe-manager-frappe"
NGINX_IMAGE = "ghcr.io/rtcamp/frappe-manager-nginx"
REDIS_IMAGE = "redis:8-alpine"

COMPOSE_MAIN_V0190 = f"""x-version: 0.19.0
services:
  frappe:
    image: {FRAPPE_IMAGE}:v0.19.0
    restart: always
  nginx:
    image: {NGINX_IMAGE}:v0.19.0
    restart: always
  socketio:
    image: {FRAPPE_IMAGE}:v0.19.0
    restart: always
  schedule:
    image: {FRAPPE_IMAGE}:v0.19.0
    restart: always
  redis-cache:
    image: {REDIS_IMAGE}
    restart: always
"""

COMPOSE_WORKERS_V0190 = f"""x-version: 0.19.0
services:
  bench-default-worker:
    image: {FRAPPE_IMAGE}:v0.19.0
    restart: always
  bench-long-worker:
    image: {FRAPPE_IMAGE}:v0.19.0
    restart: always
"""

COMPOSE_ADMIN_TOOLS = """services:
  adminer:
    image: adminer:4
    restart: always
  mailpit:
    image: axllent/mailpit:v1.22
    restart: always
"""

COMPOSE_OVERRIDE = """services:
  frappe:
    environment:
      MY_OWN_KNOB: "1"
"""


def load_yaml(path):
    return YAML(typ="safe").load(path.read_text())


def service_images(path) -> dict[str, str]:
    return {name: config["image"] for name, config in load_yaml(path)["services"].items() if "image" in config}


@pytest.fixture
def make_bench(tmp_path):
    """Build a MigrationBench over real compose files, with only Docker mocked."""

    def _make(name="test-bench", workers=True, admin_tools=True, override=False):
        bench_path = tmp_path / "sites" / name
        bench_path.mkdir(parents=True, exist_ok=True)

        (bench_path / "docker-compose.yml").write_text(COMPOSE_MAIN_V0190)
        if workers:
            (bench_path / "docker-compose.workers.yml").write_text(COMPOSE_WORKERS_V0190)
        if admin_tools:
            (bench_path / "docker-compose.admin-tools.yml").write_text(COMPOSE_ADMIN_TOOLS)
        if override:
            (bench_path / "docker-compose.override.yml").write_text(COMPOSE_OVERRIDE)

        def make_compose_file_manager(compose_path, *_args, **_kwargs):
            manager = MagicMock()
            manager.compose_path = compose_path
            manager.get_services_list.return_value = ["frappe"]
            manager.get_container_names.return_value = {}
            # Re-read on every call, not captured once: `pull_bench_images` reads this AFTER
            # the retag has rewritten the file on disk.
            manager.get_all_images.side_effect = lambda: {
                name: {"name": name, "tag": None, "digest": None, "image": image}
                for name, image in service_images(compose_path).items()
            }
            return manager

        with (
            patch(
                "frappe_manager.migration_manager.migration_helpers.DockerClient",
                side_effect=lambda *_args, **_kwargs: MagicMock(),
            ),
            patch(
                "frappe_manager.migration_manager.migration_helpers.ComposeFile",
                side_effect=make_compose_file_manager,
            ),
        ):
            bench = MigrationBench(name=name, path=bench_path)

        # Nothing is up: keeps `running`/`workers_running` deterministic so the
        # migration never tries to recreate containers.
        bench.docker.compose.get_all_services_status.return_value = []
        bench.workers_docker.compose.get_all_services_status.return_value = []
        bench.docker.compose.pull.return_value = Mock(exit_code=0)
        # Nothing is pre-pulled in this fixture's daemon: every test here predates the
        # presence check and expects every re-tagged image fetched, same as before it existed.
        bench.docker.image_exists.return_value = False

        return bench

    return _make


@pytest.fixture
def make_migration():
    """Build MigrationV0200 with the fm version / installed image tag pinned."""

    def _make(fm_version="0.20.0", image_tag="v0.20.0"):
        with (
            patch("frappe_manager.utils.helpers.get_current_fm_version", return_value=fm_version),
            patch("frappe_manager.utils.helpers.get_docker_image_tag", return_value=image_tag),
        ):
            migration = MigrationV0200()

        migration.migration_executor = Mock()
        return migration

    return _make


class TestMigrationV0200ComposeRetag:
    """Compose files are re-tagged and stamped; foreign images are left alone."""

    def test_retags_fm_images_and_stamps_version_in_main_and_workers(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()

        migration.migrate_bench(bench)

        main = bench.path / "docker-compose.yml"
        assert service_images(main) == {
            "frappe": f"{FRAPPE_IMAGE}:v0.20.0",
            "nginx": f"{NGINX_IMAGE}:v0.20.0",
            "socketio": f"{FRAPPE_IMAGE}:v0.20.0",
            "schedule": f"{FRAPPE_IMAGE}:v0.20.0",
            "redis-cache": REDIS_IMAGE,
        }, "every fm image should move to v0.20.0 and redis must be untouched"
        assert str(load_yaml(main)["x-version"]) == "0.20.0"

        workers = bench.path / "docker-compose.workers.yml"
        assert service_images(workers) == {
            "bench-default-worker": f"{FRAPPE_IMAGE}:v0.20.0",
            "bench-long-worker": f"{FRAPPE_IMAGE}:v0.20.0",
        }
        assert str(load_yaml(workers)["x-version"]) == "0.20.0"

    def test_compose_without_fm_images_is_untouched(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()
        admin_tools = bench.path / "docker-compose.admin-tools.yml"
        before = admin_tools.read_bytes()

        migration.migrate_bench(bench)

        after = admin_tools.read_bytes()
        assert after == before, "admin-tools has no fm images, so it must not be rewritten"
        assert "x-version" not in after.decode(), "no x-version key may be introduced"

    def test_pulls_once_and_second_run_is_a_no_op(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()

        migration.migrate_bench(bench)
        assert bench.compose.pull.call_count == 1, "first run changes images, so it must pull"

        after_first_run = (bench.path / "docker-compose.yml").read_bytes()
        bench.compose.pull.reset_mock()

        migration.migrate_bench(bench)

        assert bench.compose.pull.call_count == 0, "nothing changed, so the second run must not pull"
        assert (bench.path / "docker-compose.yml").read_bytes() == after_first_run


class TestMigrationV0200ImageTagSelection:
    """Regression guard for issue #452: stable releases tag with their own version."""

    @pytest.mark.parametrize(
        ("fm_version", "installed_tag"),
        [
            ("0.20.0", "v0.19.0"),  # stale installed tag must not win
            ("0.20.5", "v0.20.5"),  # a newer running fm must not win either
        ],
    )
    def test_stable_release_tags_with_migration_version(self, make_migration, make_bench, fm_version, installed_tag):
        migration = make_migration(fm_version=fm_version, image_tag=installed_tag)
        bench = make_bench()

        assert migration.is_dev_environment is False
        assert migration._get_image_tag_for_migration() == "v0.20.0"

        migration.migrate_bench(bench)

        images = service_images(bench.path / "docker-compose.yml")
        assert images["frappe"] == f"{FRAPPE_IMAGE}:v0.20.0"
        assert images["nginx"] == f"{NGINX_IMAGE}:v0.20.0"

    def test_dev_release_tags_with_installed_image_tag(self, make_migration, make_bench):
        migration = make_migration(fm_version="0.20.0.dev0", image_tag="v0.20.0.dev0")
        bench = make_bench()

        assert migration.is_dev_environment is True
        assert migration._get_image_tag_for_migration() == "v0.20.0.dev0"

        migration.migrate_bench(bench)

        main = bench.path / "docker-compose.yml"
        images = service_images(main)
        assert images["frappe"] == f"{FRAPPE_IMAGE}:v0.20.0.dev0"
        assert images["nginx"] == f"{NGINX_IMAGE}:v0.20.0.dev0"
        assert images["redis-cache"] == REDIS_IMAGE
        assert str(load_yaml(main)["x-version"]) == "0.20.0", "x-version tracks the migration, not the image tag"


class TestMigrationV0200PullFailure:
    def test_a_failed_pull_fails_the_bench_by_name(self, make_migration, make_bench):
        """The pull streams now, so a non-zero exit arrives as DockerException from the stream
        itself rather than as an exit code on a returned object. What the caller must still get
        is a migration failure naming the bench, not a raw docker error."""
        migration = make_migration()
        bench = make_bench()
        bench.compose.pull.side_effect = DockerException(
            ["docker", "compose", "pull"],
            SubprocessOutput(stdout=[], stderr=["denied"], combined=["denied"], exit_code=1),
        )

        with pytest.raises(MigrationExceptionInBench, match="test-bench"):
            migration.pull_bench_images(bench)

    def test_a_successful_pull_asks_for_exactly_the_missing_services(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()

        migration.pull_bench_images(bench)

        bench.compose.pull.assert_called_once_with(
            services=["frappe", "nginx", "socketio", "schedule", "redis-cache"]
        )


class TestMigrationV0200Recreate:
    """Containers already up must end on the new image without a manual restart."""

    @staticmethod
    def _mark_running(bench, *, nginx="running"):
        """Report every main-compose service as up, nginx overridable."""
        bench.compose_file_manager.get_services_list.return_value = ["frappe", "nginx"]
        bench.compose_file_manager.get_container_names.return_value = {
            "frappe": "fm__test__frappe",
            "nginx": "fm__test__nginx",
        }
        bench.docker.compose.get_all_services_status.return_value = [
            {"Name": "fm__test__frappe", "Service": "frappe", "State": "running"},
            {"Name": "fm__test__nginx", "Service": "nginx", "State": nginx},
        ]

    def test_running_bench_is_recreated_after_the_pull(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()
        self._mark_running(bench)

        migration.migrate_bench(bench)

        bench.compose.up.assert_any_call(detach=True, pull="never")

    def test_stopped_bench_is_left_stopped(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()

        migration.migrate_bench(bench)

        bench.compose.up.assert_not_called()
        bench.workers_docker.compose.up.assert_not_called()

    def test_no_recreate_when_images_did_not_move(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()
        self._mark_running(bench)

        migration.migrate_bench(bench)
        bench.compose.up.reset_mock()

        migration.migrate_bench(bench)

        bench.compose.up.assert_not_called()

    def test_nginx_killed_by_the_recreate_race_is_brought_back(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()
        self._mark_running(bench, nginx="exited")

        migration._ensure_nginx_running(bench)

        bench.compose.up.assert_called_once_with(services=["nginx"], detach=True, pull="never")

    def test_surviving_nginx_is_left_alone(self, make_migration, make_bench):
        migration = make_migration()
        bench = make_bench()
        self._mark_running(bench)

        migration._ensure_nginx_running(bench)

        bench.compose.up.assert_not_called()


class TestManagedComposePaths:
    def test_returns_generated_files_in_declared_order_and_ignores_override(self, make_bench):
        bench = make_bench(override=True)

        assert bench.managed_compose_paths == [
            bench.path / "docker-compose.yml",
            bench.path / "docker-compose.workers.yml",
            bench.path / "docker-compose.admin-tools.yml",
        ]

    def test_skips_generated_files_that_are_absent(self, make_bench):
        bench = make_bench(workers=False, admin_tools=False, override=True)

        assert bench.managed_compose_paths == [bench.path / "docker-compose.yml"]
