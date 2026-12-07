"""v1.0.0 migration: `_warn_network_host_route_overlap` reports (never renumbers) a shared
network already sitting on a subnet the host itself routes directly -- the exact collision
`find_available_subnet` now steers a NEW install away from (network.py, e02132d2), but a
pre-1.0.0 install kept whatever subnet its network already had (`_seed_network_config`), so an
existing collision is only ever detected and surfaced here, never fixed automatically.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

NETWORK_MOD = "frappe_manager.utils.network"


def _migration() -> MigrationV100:
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    return migration


def test_warns_with_the_fix_when_the_frontend_network_overlaps_a_host_route(monkeypatch):
    migration = _migration()
    monkeypatch.setattr(
        f"{NETWORK_MOD}.shared_network_host_route_overlaps",
        lambda: {"fm-frontend-network": "10.1.0.0/16"},
    )

    migration._warn_network_host_route_overlap()

    migration.output.warning.assert_called_once()
    message = migration.output.warning.call_args[0][0]
    assert "fm-frontend-network" in message
    assert "10.1.0.0/16" in message
    assert "won't change a live network" in message
    assert "docker network rm fm-frontend-network" in message
    assert "subnet_cidr" in message
    assert "fm_config.toml" in message


def test_names_the_backend_field_for_the_backend_network(monkeypatch):
    migration = _migration()
    monkeypatch.setattr(
        f"{NETWORK_MOD}.shared_network_host_route_overlaps",
        lambda: {"fm-backend-network": "10.2.0.0/16"},
    )

    migration._warn_network_host_route_overlap()

    message = migration.output.warning.call_args[0][0]
    assert "docker network rm fm-backend-network" in message
    assert "backend_subnet_cidr" in message


def test_no_overlap_is_silent(monkeypatch):
    migration = _migration()
    monkeypatch.setattr(f"{NETWORK_MOD}.shared_network_host_route_overlaps", dict)

    migration._warn_network_host_route_overlap()

    migration.output.warning.assert_not_called()
