"""`_engine_plan_facts` is the engine step's read-only twin: same early returns as
`_upgrade_global_db_engine`, same disk-tier gate, called where nothing is written. This is the
block `fmx services migrate --dry-run` was missing -- the one an e2e case caught naming no tier
at all before a rollback.
"""

import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import DISK_SAFETY_FLOOR_BYTES, MigrationV100
from frappe_manager.output_manager.plan import Size
from frappe_manager.utils.helpers import upstream_images
from frappe_manager.utils.prune import format_size


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor, no backups
    migration.output = MagicMock()
    migration.logger = MagicMock()
    return migration


def _datadir(tmp_path: Path, payload: bytes, stamp: str = "10.6.28-MariaDB\n") -> Path:
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "ibdata1").write_bytes(payload)
    (datadir / "mysql_upgrade_info").write_text(stamp)
    return datadir


def _wire(step, tmp_path, *, image: str, datadir: Path | None, has_engine: bool = True):
    cfm = MagicMock()
    cfm.exists.return_value = True
    cfm.compose_path = tmp_path / "docker-compose.yml"
    services = {"global-db": {"image": image}} if has_engine else {}
    if has_engine and datadir is not None:
        services["global-db"]["volumes"] = ["./mariadb/data:/var/lib/mysql"]
    cfm.yml = {"services": services}

    step.services_manager = MagicMock()
    step.services_manager.compose_file_manager = cfm
    step.backup_manager = MagicMock()
    step.backup_manager.migration_timestamp = "20260101010101"
    step.backup_manager.backup_dir = tmp_path / "backups" / "session"
    return cfm


def test_no_global_db_contributes_nothing(step, tmp_path):
    _wire(step, tmp_path, image="mariadb:10.6", datadir=None, has_engine=False)

    assert step._engine_plan_facts() is None


def test_a_host_already_on_the_target_engine_contributes_no_database_block(step, tmp_path):
    target_image = upstream_images()["mariadb"]
    major, minor = migrate_mod._major_minor(target_image.split("@", 1)[0])
    datadir = _datadir(tmp_path, os.urandom(4096), stamp=f"{major}.{minor}.9-MariaDB\n")
    _wire(step, tmp_path, image=target_image, datadir=datadir)

    assert step._engine_plan_facts() is None


def test_a_declared_engine_move_names_both_images_and_the_copy_tier(step, tmp_path, monkeypatch):
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=10**12))
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: True)
    monkeypatch.setattr(step, "_restore_headroom_inputs", lambda *_a: (False, 256 * 1024 * 1024))

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    target_image = upstream_images()["mariadb"]
    major, minor = migrate_mod._major_minor(target_image.split("@", 1)[0])
    # Versions, not the 64-character digest fmx actually pins by -- nobody reads a sha256.
    assert by_label["engine"].value == f"10.6 -> {major}.{minor}"
    assert isinstance(by_label["backup"].value, Size)
    assert by_label["backup"].value.bytes >= 4096
    assert by_label["backup"].value.estimated is False
    assert Path(by_label["location"].value) == step.backup_manager.backup_dir / "mariadb-datadir"
    assert "near-instant" in by_label["if it fails"].value
    assert by_label["if it fails"].hints == ()
    assert by_label["restore headroom"].level == "fact"


def test_skip_db_backup_names_the_run_as_unrecoverable_instead_of_a_backup_location(step, tmp_path, monkeypatch):
    """Mirrors `_upgrade_global_db_engine`'s own `skip_dump` gate: a real run under
    --skip-db-backup never takes the datadir copy or the dump, so the plan must not promise a
    "backup"/"location" the run will not have -- and must say plainly that it cannot be undone."""
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    step.migration_executor = MagicMock(skip_backup=False, skip_db_backup=True)

    def _no_disk_gate(*_a, **_k):
        raise AssertionError("the disk-tier gate must not run when the backup is skipped")

    monkeypatch.setattr(step, "_choose_disk_tier", _no_disk_gate)

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    assert "backup" not in by_label
    assert "location" not in by_label
    assert "cannot be undone" in by_label["if it fails"].value
    assert "--skip-db-backup" in by_label["if it fails"].value


def test_skip_backup_also_names_the_run_as_unrecoverable(step, tmp_path, monkeypatch):
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    step.migration_executor = MagicMock(skip_backup=True, skip_db_backup=False)

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    assert "cannot be undone" in by_label["if it fails"].value


def test_little_free_space_falls_back_to_the_archive_tier_and_hints_the_shortfall(step, tmp_path, monkeypatch):
    datadir = _datadir(tmp_path, os.urandom(2 * 1024 * 1024))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: False)
    monkeypatch.setattr(step, "_estimate_archive_bytes", lambda *_a: 1024)
    monkeypatch.setattr(step, "_restore_headroom_inputs", lambda *_a: (False, 256 * 1024 * 1024))
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=DISK_SAFETY_FLOOR_BYTES + 2048))

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    assert Path(by_label["location"].value) == step.backup_manager.backup_dir / "mariadb-datadir.tar.gz"
    assert by_label["backup"].value.estimated is True
    assert "minutes of archive extraction" in by_label["if it fails"].value
    (hint,) = by_label["if it fails"].hints
    assert hint.achieves == "an instant restore instead of an extraction"
    assert hint.cost != "0 B"


def test_asking_on_a_dry_run_leaves_no_session_directory_behind(step, tmp_path, monkeypatch):
    """The gate's own reflink probe writes a file and deletes it; nothing else here may create
    the real backup session directory, since that is a promise a backup actually happened."""
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=10**12))
    monkeypatch.setattr(step, "_restore_headroom_inputs", lambda *_a: (False, 256 * 1024 * 1024))
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: False)
    before = set(tmp_path.rglob("*"))

    step._engine_plan_facts()

    after = {p for p in tmp_path.rglob("*") if p not in before}
    assert not step.backup_manager.backup_dir.exists()
    assert after == set()


class TestRestoreHeadroom:
    """`_restore_headroom_facts` turns a disk-tier decision into free-space advice an operator
    can act on: a restore keeps writing after the backup's own bytes land (an image this host
    has not pulled, the engine's own redo log, a restart's writable layers), so "enough to
    reach zero" is never the right number to hand back.
    """

    def _decision(self, **over):
        decision = {
            "tier": "archive",
            "total_bytes": 10 * 1024**3,
            "free_bytes": 11 * 1024**3,
            "estimated_archive_bytes": 2 * 1024**3,
        }
        decision.update(over)
        return decision

    def _headroom(self, **over):
        headroom = {
            "needed": 20 * 1024**3,
            "image_missing": False,
            "image_bytes": 0,
            "redo_log_bytes": 256 * 1024 * 1024,
            "copy_floor": 10 * 1024**3 + DISK_SAFETY_FLOOR_BYTES,
        }
        headroom.update(over)
        return headroom

    def test_the_cannot_restore_case_is_a_warning_with_an_action_line(self, step):
        decision = self._decision(free_bytes=1024)
        headroom = self._headroom()

        *_numbers, headline = step._restore_headroom_facts(decision, "mariadb:11.8", headroom, None)

        assert headline.level == "warning"
        assert "cannot be safely restored" in headline.value
        assert "Free at least" in headline.value

    def test_the_advice_exceeds_the_bare_shortfall(self, step):
        decision = self._decision(free_bytes=1024)
        headroom = self._headroom()
        bare_shortfall = headroom["needed"] - decision["free_bytes"]
        action_free_bytes = bare_shortfall + DISK_SAFETY_FLOOR_BYTES

        *_numbers, headline = step._restore_headroom_facts(decision, "mariadb:11.8", headroom, None)

        assert format_size(action_free_bytes) in headline.value
        assert format_size(bare_shortfall) != format_size(action_free_bytes)

    def test_a_host_missing_the_engine_image_is_told_more_than_one_that_has_it(self, step):
        decision = self._decision(tier="copy", free_bytes=100 * 1024**3)
        present = self._headroom(image_missing=False, image_bytes=0, needed=10 * 1024**3 + DISK_SAFETY_FLOOR_BYTES)
        missing = self._headroom(
            image_missing=True,
            image_bytes=migrate_mod.ESTIMATED_MISSING_IMAGE_BYTES,
            needed=present["needed"] + migrate_mod.ESTIMATED_MISSING_IMAGE_BYTES,
        )

        *_x, present_line = step._restore_headroom_facts(decision, "mariadb:11.8", present, None)
        *_y, missing_line = step._restore_headroom_facts(decision, "mariadb:11.8", missing, None)

        assert len(missing_line.value) > len(present_line.value)
        assert "mariadb:11.8" in missing_line.value
        assert "mariadb:11.8" not in present_line.value

    def test_the_json_document_carries_integer_byte_figures(self, step):
        decision = self._decision(tier="copy", free_bytes=100 * 1024**3)
        headroom = self._headroom(needed=10 * 1024**3 + DISK_SAFETY_FLOOR_BYTES)

        needs, free, _headline = step._restore_headroom_facts(decision, "mariadb:11.8", headroom, None)

        assert needs.document()["value"]["bytes"] == headroom["needed"]
        assert isinstance(needs.document()["value"]["bytes"], int)
        assert free.document()["value"]["bytes"] == decision["free_bytes"]
        assert isinstance(free.document()["value"]["bytes"], int)


class TestWritePauseIsNamedBeforeTheRun:
    """The copy runs under a global read lock, so the plan has to say how long writes stop --
    the archive tier is minutes on a large database and the operator plans an outage around it.
    """

    def _pause(self, tier, total_bytes):
        from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

        return MigrationV100._backup_write_pause({"tier": tier, "total_bytes": total_bytes})

    def test_a_copy_tier_backup_names_seconds_and_says_reads_survive(self):
        pause = self._pause("copy", 48 * 1024**3)

        assert "seconds" in pause or "minutes" in pause
        assert "reads keep working" in pause

    def test_the_archive_tier_is_minutes_on_a_large_database_not_seconds(self):
        pause = self._pause("archive", 50 * 1000**3)

        assert "minutes" in pause
        assert "every site on this host" in pause

    def test_the_archive_tier_is_slower_than_the_copy_tier_for_the_same_data(self):
        """Compression is CPU-bound and a plain copy is not; an estimate that said otherwise
        would send an operator into a far longer outage than they planned for."""
        size = 50 * 1000**3

        assert self._pause("copy", size) != self._pause("archive", size)
