"""`_backup_global_db_before_upgrade` on a named-volume install (macOS, or a legacy Linux
install predating the bind mount): the volume gets the same pre-upgrade copy a bind-mounted
datadir gets, never the "no host path, nothing to back up" skip the old `_global_db_datadir`
docstring implied.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100


def _step(tmp_path, monkeypatch):
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration._pre_upgrade_backup_done = False
    migration._pre_upgrade_datadir_backup = None
    migration._pre_upgrade_volume_backup = None
    migration._pre_upgrade_record = None

    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = {
        "services": {"global-db": {"image": "mariadb:10.6", "volumes": ["mariadb-data:/var/lib/mysql"]}},
        "volumes": {"mariadb-data": {"name": "fm-mariadb-data"}},
    }
    migration.services_manager = MagicMock()
    migration.services_manager.compose_file_manager = cfm
    migration.backup_manager = MagicMock()
    migration.backup_manager.backup_dir = tmp_path / "backups"
    migration._engine_rollback_state = MagicMock(old_image="mariadb:10.6")

    # `_backup_global_db_before_upgrade` now refuses outright unless the engine is confirmed
    # stopped (`_confirm_global_db_stopped`): no container exists here, so the MagicMock status
    # list it asks `compose.get_all_services_status()` for is empty and the check passes.
    monkeypatch.setattr(migration, "_confirm_global_db_stopped", lambda _cfm: None)
    return migration


def test_a_named_volume_datadir_gets_a_pre_upgrade_backup(tmp_path, monkeypatch):
    step = _step(tmp_path, monkeypatch)
    # Stamp reads as pre-upgrade (10.6), so the engine-already-upgraded short-circuit does not
    # swallow the call before it reaches the volume branch.
    monkeypatch.setattr(step, "_datadir_version_stamp", lambda _engine: (10, 6))
    gate = MagicMock(return_value={"tier": "copy", "volume": "fm-mariadb-data-pre-upgrade-TS", "total_bytes": 999})
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", gate)

    step._backup_global_db_before_upgrade()

    gate.assert_called_once_with("fm-mariadb-data")
    assert step._pre_upgrade_volume_backup == gate.return_value
    assert step._pre_upgrade_datadir_backup is None


def test_a_bind_mount_datadir_never_touches_the_volume_backup(tmp_path, monkeypatch):
    step = _step(tmp_path, monkeypatch)
    step.services_manager.compose_file_manager.yml["services"]["global-db"]["volumes"] = ["./mariadb/data:/var/lib/mysql"]
    datadir = tmp_path / "services" / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "mysql_upgrade_info").write_text("10.6.28-MariaDB\n")
    volume_gate = MagicMock()
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", volume_gate)
    monkeypatch.setattr(step, "_copy_datadir_with_disk_gate", lambda _d: {"tier": "copy", "path": tmp_path / "x"})

    step._backup_global_db_before_upgrade()

    volume_gate.assert_not_called()
    assert step._pre_upgrade_volume_backup is None
    assert step._pre_upgrade_datadir_backup == {"tier": "copy", "path": tmp_path / "x"}


def test_skip_db_backup_skips_the_volume_backup_too(tmp_path, monkeypatch):
    step = _step(tmp_path, monkeypatch)
    step.migration_executor = MagicMock(skip_backup=True, skip_db_backup=False)
    monkeypatch.setattr(step, "_datadir_version_stamp", lambda _engine: (10, 6))
    gate = MagicMock()
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", gate)

    step._backup_global_db_before_upgrade()

    gate.assert_not_called()
    assert step._pre_upgrade_volume_backup is None


def test_an_already_upgraded_volume_is_not_backed_up_again(tmp_path, monkeypatch):
    from frappe_manager.migration_manager.migrations.migrate_1_0_0 import _major_minor, upstream_images

    step = _step(tmp_path, monkeypatch)
    target_image = upstream_images()["mariadb"]
    step.services_manager.compose_file_manager.yml["services"]["global-db"]["image"] = target_image
    major, minor = _major_minor(target_image.split("@", 1)[0])
    monkeypatch.setattr(step, "_named_volume_version_stamp", lambda _v: (major, minor))
    gate = MagicMock()
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", gate)

    step._backup_global_db_before_upgrade()

    gate.assert_not_called()


def test_the_backup_runs_only_once_per_migration(tmp_path, monkeypatch):
    step = _step(tmp_path, monkeypatch)
    monkeypatch.setattr(step, "_datadir_version_stamp", lambda _engine: (10, 6))
    gate = MagicMock(return_value={"tier": "archive", "path": tmp_path / "x.tar.gz", "total_bytes": 1})
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", gate)

    step._backup_global_db_before_upgrade()
    step._backup_global_db_before_upgrade()

    gate.assert_called_once()


def test_a_running_engine_refuses_the_backup_outright(tmp_path, monkeypatch):
    """The guard this function exists for: a copy taken while the engine still answers cannot
    be trusted, lock or no lock -- so it refuses before ever reaching a disk-tier decision."""
    import pytest

    from frappe_manager.migration_manager.migration_exceptions import FrappeManagerException

    step = _step(tmp_path, monkeypatch)
    monkeypatch.setattr(step, "_datadir_version_stamp", lambda _engine: (10, 6))

    def _refuse(_cfm):
        raise FrappeManagerException("global-db is still running")

    monkeypatch.setattr(step, "_confirm_global_db_stopped", _refuse)
    gate = MagicMock()
    monkeypatch.setattr(step, "_copy_volume_with_disk_gate", gate)

    with pytest.raises(FrappeManagerException, match="still running"):
        step._backup_global_db_before_upgrade()

    gate.assert_not_called()
