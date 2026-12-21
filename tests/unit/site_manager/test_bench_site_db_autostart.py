"""`wait_for_required_services` is the one funnel every create/add-site/start path passes through
before it reaches for a site's database. For a site on one of fm's OWN servers, that funnel must
flip the engine out of the `disabled` compose profile and start its container -- otherwise a host
where every bench happens to be on an external database (so mariadb was switched off) leaves a
brand new mariadb bench timing out against a server nothing ever asked to come up, with no caller
able to fix it short of reaching for `fmx services start mariadb` by hand.

External sites must take the opposite path: they dial their own host/port directly and must never
touch fm's managed engines at all, so a site already on someone else's server never starts (or
stops) a server it has nothing to do with.
"""

from unittest.mock import MagicMock

from frappe_manager.site_manager.bench_config import DatabaseConfig
from frappe_manager.site_manager.modules.bench_site import BenchSiteManager


def _manager(*, database: DatabaseConfig, calls: list[str]) -> BenchSiteManager:
    """A site manager whose database/compose calls are recorded instead of touching Docker."""
    m = object.__new__(BenchSiteManager)  # bypass __init__: no Docker, no services
    m.bench_name = "shop"
    m.bench_config = MagicMock()
    m.bench_config.get_database.return_value = database
    m.bench_config.redis = None
    m.bench_config.container_name_prefix = "fm_shop"
    m.compose_file_manager = None  # bench-level compose: always probed, per the constructor

    services = m.services = MagicMock()
    services.engines_in_use.return_value = {"postgres"}
    services.reconcile_database_services.side_effect = lambda engines: calls.append(f"reconcile({sorted(engines)})")
    services.compose_file_manager.is_service_profile_disabled.return_value = False
    services.database_manager.database_server_info.port = 3306

    m.output = MagicMock()
    m._container_run = MagicMock(side_effect=lambda cmd, **_kw: calls.append(f"probe({cmd})") or MagicMock(combined=[]))
    return m


def test_a_managed_site_starts_its_engine_before_the_readiness_probe():
    """The exact gap a blind trial hit: `fmx create` for a mariadb bench on a host where mariadb
    was switched off (every other site external) must bring it up itself, not time out."""
    calls: list[str] = []
    manager = _manager(database=DatabaseConfig(type="mariadb"), calls=calls)

    manager.wait_for_required_services(timeout=5)

    manager.services.reconcile_database_services.assert_called_once_with({"postgres", "mariadb"})
    # Started BEFORE the probe dials it, so the wait never races a container reconcile just booted.
    probe_at = min(i for i, c in enumerate(calls) if c.startswith("probe"))
    assert calls.index("reconcile(['mariadb', 'postgres'])") < probe_at
    assert any("mariadb:3306" in c for c in calls)


def test_a_managed_postgres_site_adds_its_own_engine_without_dropping_mariadb():
    """The union with `engines_in_use()` is what keeps bringing up postgres for one bench from
    switching mariadb off under a neighbour that is still on it."""
    calls: list[str] = []
    manager = _manager(database=DatabaseConfig(type="postgres"), calls=calls)

    manager.wait_for_required_services(timeout=5)

    manager.services.reconcile_database_services.assert_called_once_with({"postgres"})


def test_an_external_site_never_touches_fms_managed_engines():
    """A site already on someone else's server must not start (or stop) a server it has nothing
    to do with; it dials its own host and port directly."""
    calls: list[str] = []
    manager = _manager(
        database=DatabaseConfig(host="db.example.com", port=5555, name="app_prod"), calls=calls
    )

    manager.wait_for_required_services(timeout=5)

    manager.services.reconcile_database_services.assert_not_called()
    assert any("db.example.com:5555" in c for c in calls)
