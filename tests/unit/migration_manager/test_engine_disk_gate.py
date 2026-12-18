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
        step._verify_datadir_copy(src, dest)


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
        step._verify_datadir_copy(src, dest)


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
        step._verify_datadir_copy(src, dest)


def test_a_complete_compressed_tablespace_copy_is_accepted(step, tmp_path):
    """A ROW_FORMAT=COMPRESSED `.ibd` is sized in KEY_BLOCK_SIZE units (as small as 1 KB), not
    INNODB_PAGE_SIZE (16 KB): 73,728 bytes is 9 x 8,192, a complete KEY_BLOCK_SIZE=8 tablespace,
    and a whole-16K-page rule once rejected exactly this as "torn" (an e2e run's
    `tabCommunication.ibd`, which Frappe creates ROW_FORMAT=Compressed by default). A copy that
    reproduces the source's exact byte length must not be refused over which internal unit
    that length happens to divide evenly."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.ibd").write_bytes(b"x" * 73728)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "app.ibd").write_bytes(b"x" * 73728)  # same size both sides: a complete copy

    step._verify_datadir_copy(src, dest)  # must not raise


def test_an_ibd_file_short_of_even_the_smallest_legal_block_is_still_caught(step, tmp_path):
    """The smallest legal `.ibd` unit at all -- compressed or not -- is 1024 bytes
    (KEY_BLOCK_SIZE's own floor); a length that is not even a multiple of THAT is a file the
    copy caught mid page-write, not a complete one, and the per-file SIZE check alone cannot
    see it since the copy can report the SAME (wrong) length on both sides."""
    from frappe_manager.migration_manager.migrations.migrate_1_0_0 import INNODB_MIN_BLOCK_SIZE_BYTES

    src = tmp_path / "src"
    src.mkdir()
    (src / "app.ibd").write_bytes(b"x" * (INNODB_MIN_BLOCK_SIZE_BYTES + 1))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "app.ibd").write_bytes(b"x" * (INNODB_MIN_BLOCK_SIZE_BYTES + 1))  # same size both sides

    with pytest.raises(FrappeManagerException, match="1024-byte blocks"):
        step._verify_datadir_copy(src, dest)


def test_a_datadir_that_grows_before_the_copy_still_verifies(step, tmp_path, monkeypatch):
    """`decision["total_bytes"]` is read at gate time; a write landing between that read and
    the real `cp` (simulated here as the moment the fake copy itself runs) must not make a
    correct copy look short against that now-stale figure -- verification re-measures the
    source fresh, after the copy, and checks against THAT.
    """
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "a").write_bytes(b"x" * 100)

    monkeypatch.setattr(
        step, "_choose_disk_tier", lambda _d, _s: {"tier": "copy", "total_bytes": 100, "reflink": False}
    )

    def fake_copy(cmd, _watch_path):
        (datadir / "b").write_bytes(b"y" * 50)  # lands after the gate measured, before the copy
        shutil.copytree(datadir, Path(cmd[-1]), dirs_exist_ok=True)

    monkeypatch.setattr(step, "_run_with_disk_watch", fake_copy)

    result = step._copy_datadir_with_disk_gate(datadir)  # must not raise

    assert result["tier"] == "copy"
    assert result["total_bytes"] == 100  # the stale gate-time figure still decided the tier


def test_a_genuinely_short_datadir_copy_still_fails(step, tmp_path, monkeypatch):
    """No growth here: re-measuring fresh is not a loophole that waves a real short copy
    through just because it stopped trusting the stale gate-time number.
    """
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "a").write_bytes(b"x" * 100)

    monkeypatch.setattr(
        step, "_choose_disk_tier", lambda _d, _s: {"tier": "copy", "total_bytes": 100, "reflink": False}
    )

    def fake_copy(cmd, _watch_path):
        Path(cmd[-1]).mkdir(parents=True, exist_ok=True)  # copies nothing: a genuinely short copy

    monkeypatch.setattr(step, "_run_with_disk_watch", fake_copy)

    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._copy_datadir_with_disk_gate(datadir)


def test_a_volume_that_grows_before_the_copy_still_verifies(step, tmp_path, monkeypatch):
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.migration_timestamp = "20260101010101"

    monkeypatch.setattr(step, "_choose_volume_disk_tier", lambda _v, _s: {"tier": "copy", "total_bytes": 100})
    monkeypatch.setattr(step, "_run_container_with_disk_watch", lambda **k: None)
    monkeypatch.setattr(MigrationV100, "_volume_file_diff", staticmethod(lambda *_a: ""))

    result = step._copy_volume_with_disk_gate("fm-mariadb-data")  # must not raise

    assert result["tier"] == "copy"
    assert result["total_bytes"] == 100  # the stale gate-time figure still decided the tier


def test_a_genuinely_short_volume_copy_still_fails(step, tmp_path, monkeypatch):
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.migration_timestamp = "20260101010101"

    monkeypatch.setattr(step, "_choose_volume_disk_tier", lambda _v, _s: {"tier": "copy", "total_bytes": 100})
    monkeypatch.setattr(step, "_run_container_with_disk_watch", lambda **k: None)
    monkeypatch.setattr(MigrationV100, "_volume_file_diff", staticmethod(lambda *_a: "< 150 ibdata1\n> 100 ibdata1\n"))

    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._copy_volume_with_disk_gate("fm-mariadb-data")


def test_a_copy_attempted_while_the_engine_is_running_is_refused(step, tmp_path, monkeypatch):
    """`_copy_datadir_with_disk_gate`/`_copy_volume_with_disk_gate` trust their caller to have
    confirmed the engine stopped already (`_backup_global_db_before_upgrade` does); this pins
    that `_confirm_global_db_stopped` itself -- shared by both the forward stop and these
    copies -- is what actually refuses a still-running container.
    """
    compose_file_manager = MagicMock()
    compose_file_manager.get_container_names.return_value = {"global-db": "fm_global-db"}
    step.services_manager = MagicMock()
    step.services_manager.compose.get_all_services_status.return_value = [
        {"Name": "fm_global-db", "State": "running"}
    ]

    with pytest.raises(FrappeManagerException, match="still running"):
        step._confirm_global_db_stopped(compose_file_manager)


def test_the_datadir_backup_is_verified_in_one_walk_of_each_side(step, tmp_path, monkeypatch):
    """A GB-scale InnoDB tree is minutes of walking, under a single checklist row: this ran four
    unbounded traversals back to back (tier decision, post-copy re-measure, file count on each
    side, per-file stats). Per-file sizes subsume the count and the total, so one pass per side
    is all the evidence there ever was -- a future check that adds its own walk belongs in these
    dictionaries instead."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a").write_bytes(b"x" * 100)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "a").write_bytes(b"x" * 100)

    walks: list[Path] = []
    real_rglob = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda self, pat: (walks.append(self), real_rglob(self, pat))[1])

    step._verify_datadir_copy(src, dest)

    assert walks == [src, dest]
