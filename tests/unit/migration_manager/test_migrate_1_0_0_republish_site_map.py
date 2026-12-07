"""`MigrationV100.migrate_bench` republishes nginx's site map for a bench this run recorded an
unserved sibling site for (`_write_sites_table`'s `_newly_recorded_sites`, migrate_1_0_0.py).

Before this, `_write_sites_table` could record a second site `bench new-site` added and
`bench_basic_backup` would dump its schema, but nothing ever re-derived nginx's
VIRTUAL_HOST/SITE_MAPPINGS from the now-updated `[sites]` table: that site answered 503 from its
own bench's nginx forever. `republish_site_map` (site_manager/site.py) is the one thing that does,
and it force-recreates nginx -- so it is only called for a bench this migration is not about to
leave stopped, the same restraint `_refresh_nginx_default_conf` already takes.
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
    return migration


def _bench(name="shop", running=True):
    bench = MagicMock()
    bench.name = name
    bench.running = running
    return bench


def test_a_newly_recorded_sibling_on_a_running_bench_republishes_the_site_map(step):
    bench = _bench(running=True)
    step._newly_recorded_sites = {"shop": {"second.localhost"}}

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.return_value.init.assert_called_once()
    bench_cls.get_object.assert_called_once_with(
        "shop", services_cls.return_value, benches_path="/benches", output_handler=step.output
    )
    bench_cls.get_object.return_value.republish_site_map.assert_called_once()


def test_a_newly_recorded_sibling_on_a_stopped_bench_is_not_republished(step):
    """`republish_site_map` would force-recreate nginx and bring the whole bench back up with
    it; a bench the migration left down must stay down, not start as a side effect of recording
    a site on disk."""
    bench = _bench(running=False)
    step._newly_recorded_sites = {"shop": {"second.localhost"}}

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.assert_not_called()
    bench_cls.get_object.assert_not_called()


def test_a_bench_with_no_newly_recorded_sibling_is_left_alone(step):
    bench = _bench()
    step._newly_recorded_sites = {"shop": set()}

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.assert_not_called()
    bench_cls.get_object.assert_not_called()


def test_a_bench_absent_from_newly_recorded_sites_is_left_alone(step):
    bench = _bench()
    step._newly_recorded_sites = {}

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.assert_not_called()
    bench_cls.get_object.assert_not_called()


def test_migrate_bench_never_crashes_when_init_never_ran(step):
    """Several existing tests build `MigrationV100` with `__new__` and skip `init()` entirely
    (no `_newly_recorded_sites` attribute at all); `migrate_bench` must still run."""
    bench = _bench()
    assert not hasattr(step, "_newly_recorded_sites")

    with patch(SERVICES) as services_cls, patch(BENCH) as bench_cls:
        step.migrate_bench(bench)

    services_cls.assert_not_called()
    bench_cls.get_object.assert_not_called()
