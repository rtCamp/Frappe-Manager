"""v1.0.0 migration: the services compose drift `_cap_container_logs` leaves behind gets applied.

`_cap_container_logs` rewrites the services compose file on disk WITHOUT running `compose up`, so
a service whose logging config just changed (every pre-1.0.0 service, the shared database
included) has config-hash drift against the container docker already created. Left alone, the
next unrelated `compose up` anywhere on the host -- a bench start, `fmx services start`, the
entrypoint's own autostart check -- silently recreates it, with nobody waiting for the new
container to actually answer: measured recreating `fm_mariadb` mid `fmx migrate all`, with
"Global services started" already printed and no wait at all.
"""

from unittest.mock import MagicMock, patch

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

V100 = "frappe_manager.migration_manager.migrations.migrate_1_0_0"


def _migration() -> MigrationV100:
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration.services_manager = MagicMock()
    return migration


def test_a_missing_services_compose_is_a_no_op():
    migration = _migration()
    migration.services_manager.compose_file_manager.exists.return_value = False

    with patch("frappe_manager.services_manager.services.ServicesManager") as services_cls:
        migration._apply_services_compose_drift()

    migration.services_manager.compose.up.assert_not_called()
    services_cls.assert_not_called()


def test_the_drift_is_applied_and_waited_on_through_the_shared_wait():
    """Applies the rewritten compose (so docker recreates whatever config-hash drift
    `_cap_container_logs` introduced) and funnels the wait through the exact same
    `wait_for_database_services` every other start-or-recreate path uses -- one implementation,
    not a second hand-rolled wait."""
    migration = _migration()
    migration.services_manager.compose_file_manager.exists.return_value = True
    migration.services_manager.compose_file_manager.get_all_images.return_value = {
        "mariadb": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"}
    }
    migration.services_manager.compose_file_manager.is_service_profile_disabled.return_value = False
    migration.services_manager.docker.image_exists.return_value = True

    with patch("frappe_manager.services_manager.services.ServicesManager") as services_cls:
        migration._apply_services_compose_drift()

    # Every declared image already resolves directly, so this reconcile never needs a
    # registry -- `pull="never"` is what makes that stick instead of `compose up` silently
    # re-pulling a digest-pinned image this host already has (see `_up_resolving_loaded_images`).
    migration.services_manager.compose.up.assert_called_once_with(
        services=[], detach=True, pull="never", stream=False
    )
    migration.services_manager.compose.pull.assert_not_called()
    services_cls.assert_called_once_with(output_handler=migration.output)
    services_cls.return_value.init.assert_called_once_with()
    services_cls.return_value.wait_for_database_services.assert_called_once_with()


def test_migrate_services_runs_the_drift_reconcile_last():
    """Every earlier step in `migrate_services` (the rename, the postgres add, the network seed)
    can itself rewrite the compose; `_cap_container_logs` runs last among them, so the reconcile
    belongs after it, not interleaved."""
    migration = _migration()
    order = []
    for name in (
        "_admin_tools_and_config_services",
        "_refresh_proxy_log_format",
        "_backfill_proxy_defaults",
        "_convert_proxy_vhostd_to_fragments",
        "_service_rename_services",
        "_add_postgres_service",
        "_seed_network_config",
        "_warn_network_host_route_overlap",
        "_cap_container_logs",
        "_apply_services_compose_drift",
    ):
        setattr(migration, name, lambda *a, _name=name, **k: order.append(_name))

    migration.migrate_services()

    assert order[-1] == "_apply_services_compose_drift"
    assert order[-2] == "_cap_container_logs"
