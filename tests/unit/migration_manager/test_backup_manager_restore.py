"""
Tests for BackupManager.restore() bookkeeping and skip conditions.

Contract defended here: ``BackupData.is_restored`` is the record of whether a restore
actually happened. Rollback code inspects it to decide whether a file has already been
put back, so the flag must be flipped to True by a restore that copies data, and must
stay False on every path that returns without copying (restore not allowed, or no
backup file on disk). A restore that silently forgets to record itself is
indistinguishable from a skipped restore, which is why the flag is asserted on both
sides of each branch.
"""

from pathlib import Path

import pytest

from frappe_manager.migration_manager.backup_manager import BackupManager


@pytest.fixture
def backup_manager(tmp_path) -> BackupManager:
    """A BackupManager writing only inside tmp_path."""
    return BackupManager(
        name="0.19.0",
        benches_dir=tmp_path / "sites",
        backup_dir=tmp_path / "backups",
    )


def make_source(tmp_path: Path, content: str = "original") -> Path:
    src = tmp_path / "sites" / "test-bench" / "bench_config.toml"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(content)
    return src


class TestRestoreMarksBackupAsRestored:
    def test_forced_restore_records_that_it_ran(self, backup_manager, tmp_path):
        """A restore that copies data back must record is_restored=True."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")

        assert backup_data.is_restored is False, "Freshly created backup must not claim to be restored"

        src.write_text("migrated content")
        dest = backup_manager.restore(backup_data, force=True)

        assert dest is not None
        assert src.read_text() == "original", "Restore must put the original content back"
        assert backup_data.is_restored is True, "A completed restore must be recorded on the BackupData"

    def test_unforced_restore_also_records_that_it_ran(self, backup_manager, tmp_path):
        """force only controls deleting the current file first; the flag is still set."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")
        src.write_text("migrated content")

        backup_manager.restore(backup_data)

        assert src.read_text() == "original"
        assert backup_data.is_restored is True

    def test_second_restore_keeps_the_flag_set(self, backup_manager, tmp_path):
        """Restoring twice must not un-record the first restore."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")

        backup_manager.restore(backup_data, force=True)
        backup_manager.restore(backup_data, force=True)

        assert backup_data.is_restored is True


class TestRestoreSkipPathsDoNotRecordRestore:
    def test_disallowed_restore_leaves_flag_false_and_file_untouched(self, backup_manager, tmp_path):
        """allow_restore=False => no copy, nothing recorded."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench", allow_restore=False)
        src.write_text("migrated content")

        result = backup_manager.restore(backup_data, force=True)

        assert result is None
        assert src.read_text() == "migrated content", "A disallowed restore must not touch the source"
        assert backup_data.is_restored is False

    def test_missing_backup_file_leaves_flag_false(self, backup_manager, tmp_path):
        """No backup on disk => no copy, nothing recorded."""
        src = make_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")
        backup_data.real_dest.unlink()
        src.write_text("migrated content")

        result = backup_manager.restore(backup_data, force=True)

        assert result is None
        assert src.read_text() == "migrated content"
        assert backup_data.is_restored is False


class TestTheFirstBackupOfAFileWins:
    def test_a_second_backup_does_not_overwrite_the_pristine_copy(self, backup_manager, tmp_path):
        """A migration backs the same file up from several steps, after mutating it in between.
        Letting the later copy win means a rollback restores half-migrated content."""
        src = make_source(tmp_path, "original")
        first = backup_manager.backup(src, bench_name="test-bench")
        src.write_text("half migrated")

        second = backup_manager.backup(src, bench_name="test-bench")

        assert second is first
        assert first.real_dest.read_text() == "original"
        assert len(backup_manager.backups) == 1

    def test_a_rollback_after_two_backups_restores_what_the_operator_started_with(self, backup_manager, tmp_path):
        src = make_source(tmp_path, "original")
        backup_data = backup_manager.backup(src, bench_name="test-bench")
        src.write_text("half migrated")
        backup_manager.backup(src, bench_name="test-bench")

        backup_manager.restore(backup_data, force=True)

        assert src.read_text() == "original"


def make_dir_source(tmp_path: Path, name: str = "datadir") -> Path:
    src = tmp_path / "live" / name
    src.mkdir(parents=True, exist_ok=True)
    (src / "a.ibd").write_text("row one")
    (src / "sub").mkdir()
    (src / "sub" / "b.ibd").write_text("row two")
    return src


class TestDirectoryBackupsRestoreSymmetrically:
    def test_a_directory_round_trips_through_backup_and_restore(self, backup_manager, tmp_path):
        """backup() takes a directory with copytree; restore() must put it back as a directory, not raise."""
        src = make_dir_source(tmp_path)
        backup_data = backup_manager.backup(src, bench_name="test-bench")

        (src / "a.ibd").write_text("upgraded")
        (src / "new.ibd").write_text("new file")

        backup_manager.restore(backup_data, force=True)

        assert (src / "a.ibd").read_text() == "row one"
        assert (src / "sub" / "b.ibd").read_text() == "row two"
        assert not (src / "new.ibd").exists()


class TestParkDirectory:
    def test_a_parked_directory_is_restored_by_moving_it_back(self, backup_manager, tmp_path):
        """Park moves the live directory into the session; restore moves it straight back and
        leaves nothing at the parked location."""
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"

        backup_data = backup_manager.park_directory(src, dest)

        assert not src.exists(), "park_directory must MOVE the directory, not copy it"
        assert dest.exists()

        src.mkdir(parents=True)
        (src / "upgraded.ibd").write_text("new engine wrote this")

        backup_manager.restore(backup_data, force=True)

        assert (src / "a.ibd").read_text() == "row one"
        assert not (src / "upgraded.ibd").exists()
        assert not dest.exists(), "a move-restore must leave nothing behind at the parked location"
        assert backup_data.is_restored is True

    def test_a_cross_filesystem_park_still_round_trips(self, backup_manager, tmp_path, monkeypatch):
        """shutil.move falls back to copy+rmtree when os.rename refuses (simulating two
        filesystems); park and restore must still round-trip the directory's contents."""
        import os

        real_rename = os.rename

        def cross_device_rename(src, dst):
            raise OSError(18, "Invalid cross-device link")  # errno.EXDEV

        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"

        monkeypatch.setattr(os, "rename", cross_device_rename)
        backup_data = backup_manager.park_directory(src, dest)
        assert not src.exists()
        assert (dest / "a.ibd").read_text() == "row one"

        monkeypatch.setattr(os, "rename", real_rename)
        src.mkdir(parents=True)
        backup_manager.restore(backup_data, force=True)

        assert (src / "a.ibd").read_text() == "row one"
        assert (src / "sub" / "b.ibd").read_text() == "row two"
        assert not dest.exists()

    def test_allow_restore_false_is_never_restored(self, backup_manager, tmp_path):
        """A park taken with allow_restore=False must never be moved back, same as the file path."""
        src = make_dir_source(tmp_path)
        dest = tmp_path / "backups" / "parked-datadir"

        backup_data = backup_manager.park_directory(src, dest, allow_restore=False)
        assert not src.exists()

        src.mkdir(parents=True)
        (src / "upgraded.ibd").write_text("new engine wrote this")

        result = backup_manager.restore(backup_data, force=True)

        assert result is None
        assert (src / "upgraded.ibd").exists(), "a disallowed park-restore must not touch src"
        assert dest.exists(), "and must leave the parked directory exactly where it was"
        assert backup_data.is_restored is False
