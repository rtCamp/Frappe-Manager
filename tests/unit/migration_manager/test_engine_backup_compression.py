"""Tier one's pre-upgrade copy is kept uncompressed only for as long as a rollback might need
it; `on_migration_success` trades it for the archive the compressed tier would have written
directly, once the whole run has succeeded. The archive tier already wrote its own archive and
is left alone; a compression failure is a warning, never a failed migration.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _EngineUpgradeRollbackState


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    return migration


def _datadir_copy(tmp_path, *, name="mariadb-datadir") -> Path:
    src = tmp_path / "backups" / name
    (src / "sub").mkdir(parents=True)
    (src / "ibdata1").write_bytes(b"x" * 4096)
    (src / "sub" / "nested").write_bytes(b"y" * 1024)
    return src


def test_no_rollback_state_means_nothing_to_do(step):
    step._engine_rollback_state = None

    step.on_migration_success()  # must not raise

    step.output.effect.assert_not_called()
    step.output.warning.assert_not_called()


def test_a_tier_one_datadir_copy_is_compressed_and_the_directory_removed(step, tmp_path):
    step.backup_manager = MagicMock()
    src = _datadir_copy(tmp_path)
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=tmp_path / "mariadb" / "data",
        datadir_backup={"tier": "copy", "path": src, "total_bytes": 5120},
    )

    step.on_migration_success()

    archive = src.with_name(f"{src.name}.tar.gz")
    assert archive.exists() and archive.stat().st_size > 0
    assert not src.exists()
    step.output.effect.assert_called_once()


def test_the_archive_tier_is_left_alone_there_is_nothing_to_compress(step, tmp_path):
    archive = tmp_path / "backups" / "mariadb-datadir.tar.gz"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"already an archive")
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=tmp_path / "mariadb" / "data",
        datadir_backup={"tier": "archive", "path": archive, "total_bytes": 5120},
    )

    step.on_migration_success()

    assert archive.read_bytes() == b"already an archive"
    step.output.effect.assert_not_called()
    step.output.warning.assert_not_called()


def test_a_compression_failure_is_a_warning_and_the_uncompressed_copy_survives(step, tmp_path, monkeypatch):
    step.backup_manager = MagicMock()
    src = _datadir_copy(tmp_path)
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=tmp_path / "mariadb" / "data",
        datadir_backup={"tier": "copy", "path": src, "total_bytes": 5120},
    )

    def _boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(migrate_mod.tarfile, "open", _boom)

    step.on_migration_success()  # must not raise

    assert src.exists()
    archive = src.with_name(f"{src.name}.tar.gz")
    assert not archive.exists()
    step.output.warning.assert_called_once()
    step.output.effect.assert_not_called()


def test_a_tier_one_volume_copy_is_archived_and_the_volume_removed(step, tmp_path, monkeypatch):
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups" / "session"
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=None,
        datadir_backup=None,
        volume="mariadb-data-pre-upgrade-20260101",
        volume_backup={"tier": "copy", "volume": "mariadb-data-pre-upgrade-20260101", "total_bytes": 5120},
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "tar" in cmd:
            archive_path = step.backup_manager.backup_dir / "mariadb-volume.tar.gz"
            archive_path.write_bytes(b"fake archive bytes")
        return MagicMock(exit_code=0)

    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", fake_run)

    step.on_migration_success()

    archive = step.backup_manager.backup_dir / "mariadb-volume.tar.gz"
    assert archive.exists() and archive.read_bytes() == b"fake archive bytes"
    rm_calls = [c for c, _ in calls if c[:3] == ["docker", "volume", "rm"]]
    assert rm_calls == [["docker", "volume", "rm", "mariadb-data-pre-upgrade-20260101"]]
    step.output.effect.assert_called_once()


def test_a_volume_compression_failure_never_removes_the_volume(step, tmp_path, monkeypatch):
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups" / "session"
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=None,
        datadir_backup=None,
        volume="mariadb-data-pre-upgrade-20260101",
        volume_backup={"tier": "copy", "volume": "mariadb-data-pre-upgrade-20260101", "total_bytes": 5120},
    )

    def fake_run(cmd, **kwargs):
        raise RuntimeError("docker unreachable")

    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", fake_run)

    step.on_migration_success()  # must not raise

    step.output.warning.assert_called_once()
