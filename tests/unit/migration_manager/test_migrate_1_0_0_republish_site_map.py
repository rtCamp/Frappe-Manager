"""`MigrationV100.migrate_bench` re-derives nginx's VIRTUAL_HOST/SITE_MAPPINGS for every RUNNING
bench (`republish_site_map`, site_manager/site.py).

Two failures ride on this. A 0.20.0 compose spells `SITE_MAPPINGS` as a bare domain and the 1.0.0
nginx image reads that key as JSON: it parses to nothing, the rendered config carries no `listen`
directive, and the container serves nothing while looking healthy -- measured on a real upgrade as
a 502 from the shared proxy for a bench whose containers were all up. Separately, a sibling site
`_write_sites_table` just recorded is on disk and dumped but unrouted. Nothing else re-derives
those two keys: `_rewrite_bench_files` hand-patches the compose YAML and no other fm command
re-renders compose on its own. It force-recreates nginx, so it is only called for a bench this
migration is not about to leave stopped, the same restraint `_refresh_nginx_default_conf` takes.
"""

from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

SERVICES = "frappe_manager.services_manager.services.ServicesManager"
BENCH = "frappe_manager.site_manager.site.Bench"


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__/init(): isolates migrate_bench
    migration.output = MagicMock()
    migration.benches_dir = "/benches"
    # The sibling steps migrate_bench also calls do real file I/O this test has no bench on
    # disk for; only the republish decision is under test here.
    migration._admin_tools_and_config_bench = MagicMock()
    migration._service_rename_bench = MagicMock()
    migration._cap_container_logs = MagicMock()
    migration._apply_bench_compose_drift = MagicMock()
    migration._skip_step = MagicMock()
    return migration


def _bench(name="shop", running=True):
    bench = MagicMock()
    bench.name = name
    bench.running = running
    return bench


def test_a_running_bench_has_its_site_map_republished(step):
    """The upgrade case: a bench whose sites were all already known still carries the pre-1.0.0
    SITE_MAPPINGS spelling, and only this rewrites it."""
    bench = _bench(running=True)

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.return_value.init.assert_called_once()
    bench_cls.get_object.assert_called_once_with(
        "shop", services_cls.return_value, benches_path="/benches", output_handler=step.output
    )
    bench_cls.get_object.return_value.republish_site_map.assert_called_once()


def test_a_stopped_bench_is_not_republished(step):
    """`republish_site_map` would force-recreate nginx and bring the whole bench back up with
    it; a bench the migration left down must stay down."""
    bench = _bench(running=False)

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.assert_not_called()
    bench_cls.get_object.assert_not_called()
    step._skip_step.assert_called_once_with(step._republish_site_map)


def test_migrate_bench_never_crashes_when_init_never_ran(step):
    """Several existing tests build `MigrationV100` with `__new__` and skip `init()` entirely;
    `migrate_bench` must still run."""
    bench = _bench(running=False)

    with patch(SERVICES), patch(BENCH):
        step.migrate_bench(bench)
