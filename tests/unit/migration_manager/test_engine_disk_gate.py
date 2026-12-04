"""The three-tier disk gate `_upgrade_global_db_engine` consults before copying the datadir:
room for a full copy, room only for a compressed archive, or a clean refusal -- chosen from real
sizes and free space, never assumed.
"""

import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import DISK_SAFETY_FLOOR_BYTES, MigrationV100


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    return migration


def _datadir(tmp_path: Path, payload: bytes) -> Path:
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "ibdata1").write_bytes(payload)
    (datadir / "mysql_upgrade_info").write_text("11.8.9-MariaDB\n")
    return datadir


def test_ample_free_space_chooses_the_full_copy_tier(step, tmp_path, monkeypatch):
    datadir = _datadir(tmp_path, os.urandom(4096))
    session_dir = tmp_path / "session"
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=10**12))
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: False)

    decision = step._choose_disk_tier(datadir, session_dir)

    assert decision["tier"] == "copy"
    assert decision["total_bytes"] >= 4096


def test_reflink_support_makes_a_full_copy_cheap_even_with_little_free_space(step, tmp_path, monkeypatch):
    """Reflink shares extents with the source, so tier one barely spends new space: only the
    safety floor has to fit, not the datadir's own size."""
    datadir = _datadir(tmp_path, os.urandom(4096))
    session_dir = tmp_path / "session"
    just_over_floor = DISK_SAFETY_FLOOR_BYTES + 1024
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=just_over_floor))
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: True)

    decision = step._choose_disk_tier(datadir, session_dir)

    assert decision["tier"] == "copy"
    assert decision["reflink"] is True


def test_moderate_free_space_falls_back_to_the_archive_tier(step, tmp_path, monkeypatch):
    """No reflink and not enough room for a full copy, but enough for the (smaller) compressed
    archive: the archive size is sampled through gzip, not assumed from a ratio."""
    datadir = _datadir(tmp_path, os.urandom(2 * 1024 * 1024))
    session_dir = tmp_path / "session"
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: False)
    monkeypatch.setattr(step, "_estimate_archive_bytes", lambda *_a: 1024)
    free_bytes = DISK_SAFETY_FLOOR_BYTES + 2048  # fits the archive estimate, not the full copy
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=free_bytes))

    decision = step._choose_disk_tier(datadir, session_dir)

    assert decision["tier"] == "archive"
    assert decision["estimated_archive_bytes"] == 1024


def test_too_little_free_space_for_either_tier_refuses_and_names_skip_db_backup(step, tmp_path, monkeypatch):
    datadir = _datadir(tmp_path, os.urandom(4096))
    session_dir = tmp_path / "session"
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: False)
    monkeypatch.setattr(step, "_estimate_archive_bytes", lambda *_a: 10**9)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=1024))

    with pytest.raises(FrappeManagerException, match="--skip-db-backup"):
        step._choose_disk_tier(datadir, session_dir)


def test_the_archive_size_estimate_is_sampled_through_gzip_not_assumed(step, tmp_path):
    """Real, highly-compressible bytes must estimate far below their raw size; the estimate is
    computed from an actual gzip pass over a sample, not a fixed ratio."""
    datadir = _datadir(tmp_path, b"\x00" * (4 * 1024 * 1024))
    total_bytes = sum(p.stat().st_size for p in datadir.rglob("*") if p.is_file())

    estimate = step._estimate_archive_bytes(datadir, total_bytes)

    assert estimate < total_bytes / 10


def test_reflink_probe_fails_closed_on_a_filesystem_that_refuses_it(step, tmp_path, monkeypatch):
    """ext4 refuses `--reflink`; the probe must read that as unsupported rather than raising."""
    datadir = _datadir(tmp_path, b"x")
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    fake_result = MagicMock(returncode=1)
    monkeypatch.setattr(
        "frappe_manager.migration_manager.migrations.migrate_1_0_0.subprocess.run",
        lambda *a, **k: fake_result,
    )

    assert step._probe_reflink(datadir, session_dir) is False


def test_copy_tier_verification_catches_a_short_copy(step, tmp_path):
    """File count and byte count must match the source; a truncated copy must not pass as a
    verified pre-upgrade backup."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 100)
    (src / "b").write_bytes(b"y" * 100)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "a").write_bytes(b"x" * 100)  # "b" never made it across

    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._verify_datadir_copy(src, dest, total_bytes=200)


def test_copy_tier_verification_catches_a_missing_version_stamp(step, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    stamp_text = "11.8.9-MariaDB\n"
    (src / "mysql_upgrade_info").write_text(stamp_text)
    dest = tmp_path / "dest"
    dest.mkdir()
    # Same file count and byte count as the source, so only the stamp-presence check can fire.
    (dest / "other-file").write_text(stamp_text)

    with pytest.raises(FrappeManagerException, match="mysql_upgrade_info"):
        step._verify_datadir_copy(src, dest, total_bytes=len(stamp_text))


def test_per_file_size_mismatch_is_caught_even_when_the_aggregate_total_still_matches(step, tmp_path):
    """Two files wrong by the same amount in opposite directions keep the aggregate byte total
    identical to the source -- the file-count/byte-total check alone would pass this copy."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 100)
    (src / "b").write_bytes(b"y" * 100)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "a").write_bytes(b"x" * 90)  # 10 bytes short
    (dest / "b").write_bytes(b"y" * 110)  # 10 bytes long -- same aggregate total (200)

    with pytest.raises(FrappeManagerException, match="the source has it at"):
        step._verify_datadir_copy(src, dest, total_bytes=200)


def test_an_ibd_file_not_aligned_to_a_whole_innodb_page_is_caught(step, tmp_path):
    """A `.ibd` tablespace file caught mid page-write by the copy has a length that is not a
    whole number of InnoDB's fixed page size -- a torn write the per-file SIZE check alone
    cannot see, since the copy can report the SAME (wrong) length on both sides."""
    from frappe_manager.migration_manager.migrations.migrate_1_0_0 import INNODB_PAGE_SIZE_BYTES

    src = tmp_path / "src"
    src.mkdir()
    (src / "app.ibd").write_bytes(b"x" * (INNODB_PAGE_SIZE_BYTES + 1))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "app.ibd").write_bytes(b"x" * (INNODB_PAGE_SIZE_BYTES + 1))  # same size both sides

    with pytest.raises(FrappeManagerException, match="InnoDB pages"):
        step._verify_datadir_copy(src, dest, total_bytes=INNODB_PAGE_SIZE_BYTES + 1)
