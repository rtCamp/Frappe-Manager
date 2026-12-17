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
    assert Path(by_label["kept at"].value) == step.backup_manager.backup_dir / "mariadb-datadir"
    assert "near-instant" in by_label["if it fails"].value
    assert by_label["if it fails"].hints == ()
    assert by_label["disk"].level == "fact"


def test_a_stopped_engine_names_itself_as_the_reason_instead_of_a_bare_could_not(step, tmp_path, monkeypatch):
    """A stopped global-db has no running replica to answer its own compose DNS name, so the
    naive query used to fail on a confusing `docker compose run` "Unknown server host" instead
    of the real, nameable cause (measured live: CI run 47880077652, M5). `_restore_headroom_inputs`
    must catch this itself with a short, specific reason, and that reason -- not a blank
    "could not be measured" -- must reach the plan card every `--yes` run actually shows.
    """
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=10**12))
    monkeypatch.setattr(step, "_probe_reflink", lambda *_a: True)
    step.services_manager.docker.compose.is_service_running.return_value = False

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    assert by_label["disk"].value.endswith(
        "what a rollback would need could not be measured: global-db is not running right now, so "
        "the redo log size a restart would need cannot be read"
    )
    step.logger.exception.assert_called_once()


class TestAirgappedEngineImagePresence:
    """`docker load` restores the engine's bytes but drops RepoDigests, so the digest-pinned
    reference `upstream_images()["mariadb"]` names fails a direct lookup even on a host that
    has it -- these pin that `_image_present_locally` and the plan built on it agree with
    `stock_image_present`'s paired-tag fallback instead of sending an air-gapped operator
    after a pull that cannot succeed.
    """

    def _only_present_by(self, *present_refs):
        return lambda ref: ref in present_refs

    def test_image_present_locally_counts_a_loaded_image_present_only_by_its_paired_tag(self, step):
        target_image = upstream_images()["mariadb"]
        paired_tag = target_image.split("@", 1)[0]
        step.services_manager = MagicMock()
        step.services_manager.docker.image_exists.side_effect = self._only_present_by(paired_tag)
        step.services_manager.docker.image_repo_digests.return_value = []

        assert step._image_present_locally(target_image) is True

    def test_image_present_locally_is_false_when_neither_digest_nor_tag_resolve(self, step):
        target_image = upstream_images()["mariadb"]
        step.services_manager = MagicMock()
        step.services_manager.docker.image_exists.return_value = False

        assert step._image_present_locally(target_image) is False

    def _plan_with_image_presence(self, step, tmp_path, monkeypatch, docker_image_exists, free=10**12):
        target_image = upstream_images()["mariadb"]
        datadir = _datadir(tmp_path, os.urandom(4096))
        _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
        monkeypatch.setattr(migrate_mod, "CLI_DIR", tmp_path)
        monkeypatch.setattr(shutil, "disk_usage", lambda _p: MagicMock(free=free))
        monkeypatch.setattr(step, "_probe_reflink", lambda *_a: True)
        # `_restore_headroom_inputs` builds a real `MariaDBManager` to read the redo log;
        # these tests are about image presence alone, so that piece is stubbed out.
        monkeypatch.setattr(migrate_mod, "MariaDBManager", MagicMock())
        monkeypatch.setattr(migrate_mod, "DatabaseServerServiceInfo", MagicMock())
        monkeypatch.setattr(step, "_innodb_log_file_size_bytes", lambda *_a: 256 * 1024 * 1024)
        step.services_manager.docker.image_exists.side_effect = docker_image_exists
        step.services_manager.docker.image_repo_digests.return_value = []
        return step._engine_plan_facts(), target_image

    def test_a_loaded_not_pulled_image_is_not_claimed_as_a_pull_and_reserves_no_bytes(
        self, step, tmp_path, monkeypatch
    ):
        target_image = upstream_images()["mariadb"]
        paired_tag = target_image.split("@", 1)[0]
        facts, target_image = self._plan_with_image_presence(
            step, tmp_path / "present", monkeypatch, self._only_present_by(paired_tag)
        )

        # reflink copy tier: the floor alone, plus the stubbed redo log and the restart constant.
        bare_needed = DISK_SAFETY_FLOOR_BYTES + 256 * 1024 * 1024 + migrate_mod.RESTORE_HEADROOM_OTHER_BYTES
        present = {f.label: f for f in facts}["disk"].value
        assert target_image not in present
        assert format_size(bare_needed) in present

        missing_facts, _ = self._plan_with_image_presence(step, tmp_path / "missing", monkeypatch, lambda _ref: False)
        missing = {f.label: f for f in missing_facts}["disk"].value
        # No bytes set aside for a fetch that is never going to happen.
        assert format_size(bare_needed + migrate_mod.ESTIMATED_MISSING_IMAGE_BYTES) in missing

    def test_a_genuinely_absent_image_is_still_claimed_as_a_pull_and_reserved(self, step, tmp_path, monkeypatch):
        """Named only where it is actionable: a host short on disk reads the breakdown, so the
        pull it still owes is part of the number it is being asked to free."""
        facts, target_image = self._plan_with_image_presence(
            step, tmp_path, monkeypatch, lambda _ref: False, free=600 * 1024 * 1024
        )

        assert f"to pull {target_image}" in {f.label: f for f in facts}["disk"].value



def test_skip_db_backup_names_the_run_as_unrecoverable_instead_of_a_backup_location(step, tmp_path, monkeypatch):
    """Mirrors `_upgrade_global_db_engine`'s own `skip_dump` gate: a real run under
    --skip-db-backup never takes the datadir copy or the dump, so the plan must not promise a
    "backup"/"kept at" the run will not have -- and must say plainly that it cannot be undone."""
    datadir = _datadir(tmp_path, os.urandom(4096))
    _wire(step, tmp_path, image="mariadb:10.6", datadir=datadir)
    step.migration_executor = MagicMock(skip_backup=False, skip_db_backup=True)

    def _no_disk_gate(*_a, **_k):
        raise AssertionError("the disk-tier gate must not run when the backup is skipped")

    monkeypatch.setattr(step, "_choose_disk_tier", _no_disk_gate)

    facts = step._engine_plan_facts()

    by_label = {f.label: f for f in facts}
    assert "backup" not in by_label
    assert "kept at" not in by_label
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
    assert Path(by_label["kept at"].value) == step.backup_manager.backup_dir / "mariadb-datadir.tar.gz"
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
    """`_restore_headroom_facts` turns a disk-tier decision into one `disk` row an operator can
    act on: what is free and WHERE, what taking the backup costs now, and what a rollback would
    still need later -- a restore keeps writing after the backup's own bytes land (an image this
    host has not pulled, the engine's own redo log, a restart's writable layers), so "enough to
    reach zero" is never the right number to hand back.
    """

    WHERE = "where docker keeps its volumes (not the host disk, on macOS)"

    def _decision(self, **over):
        decision = {
            "tier": "archive",
            "total_bytes": 10 * 1024**3,
            "free_bytes": 11 * 1024**3,
            "estimated_archive_bytes": 2 * 1024**3,
            "take_bytes": 2 * 1024**3 + DISK_SAFETY_FLOOR_BYTES,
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

        (headline,) = step._restore_headroom_facts(decision, "mariadb:11.8", self._headroom(), None, self.WHERE)

        assert headline.level == "warning"
        assert "cannot be safely restored" in headline.value
        assert "Free at least" in headline.value

    def test_the_advice_exceeds_the_bare_shortfall(self, step):
        decision = self._decision(free_bytes=1024)
        headroom = self._headroom()
        bare_shortfall = headroom["needed"] - decision["free_bytes"]
        action_free_bytes = bare_shortfall + DISK_SAFETY_FLOOR_BYTES

        (headline,) = step._restore_headroom_facts(decision, "mariadb:11.8", headroom, None, self.WHERE)

        assert format_size(action_free_bytes) in headline.value
        assert format_size(bare_shortfall) != format_size(action_free_bytes)

    def test_a_host_with_room_is_told_both_costs_against_the_one_free_figure(self, step):
        """The pairing the three-row version lost: what the backup costs NOW and what a rollback
        needs LATER, both beside the free space they are measured against, and the disk named."""
        decision = self._decision(tier="copy", free_bytes=100 * 1024**3, take_bytes=10 * 1024**3)
        headroom = self._headroom(needed=10 * 1024**3 + DISK_SAFETY_FLOOR_BYTES)

        (row,) = step._restore_headroom_facts(decision, "mariadb:11.8", headroom, None, self.WHERE)

        assert row.label == "disk"
        assert format_size(decision["free_bytes"]) in row.value
        assert format_size(decision["take_bytes"]) in row.value
        assert format_size(headroom["needed"]) in row.value
        assert self.WHERE in row.value

    def test_the_breakdown_is_kept_for_the_host_that_can_act_on_it(self, step):
        """512/redo/256 is arithmetic nobody acts on with 100 GB free; it is the whole argument
        on a host that is short, so it survives in that branch alone."""
        headroom = self._headroom(redo_log_bytes=96 * 1024 * 1024)

        (ample,) = step._restore_headroom_facts(
            self._decision(tier="copy", free_bytes=100 * 1024**3), "mariadb:11.8", headroom, None, self.WHERE
        )
        (short,) = step._restore_headroom_facts(
            self._decision(free_bytes=1024), "mariadb:11.8", headroom, None, self.WHERE
        )

        assert "redo log" not in ample.value
        assert "redo log" in short.value

    def test_a_host_missing_the_engine_image_is_told_so_where_it_matters(self, step):
        decision = self._decision(free_bytes=1024)
        present = self._headroom(image_missing=False, image_bytes=0)
        missing = self._headroom(
            image_missing=True,
            image_bytes=migrate_mod.ESTIMATED_MISSING_IMAGE_BYTES,
            needed=present["needed"] + migrate_mod.ESTIMATED_MISSING_IMAGE_BYTES,
        )

        (present_line,) = step._restore_headroom_facts(decision, "mariadb:11.8", present, None, self.WHERE)
        (missing_line,) = step._restore_headroom_facts(decision, "mariadb:11.8", missing, None, self.WHERE)

        assert "mariadb:11.8" in missing_line.value
        assert "mariadb:11.8" not in present_line.value

    def test_an_unmeasurable_rollback_still_reports_what_the_backup_costs(self, step):
        """The measurement that fails is the ROLLBACK's; what taking the backup needs was
        measured by the gate and must not vanish with it."""
        decision = self._decision(tier="copy", free_bytes=100 * 1024**3, take_bytes=10 * 1024**3)

        (row,) = step._restore_headroom_facts(
            decision, "mariadb:11.8", None, RuntimeError("global-db is not running\nstack trace"), self.WHERE
        )

        assert format_size(decision["take_bytes"]) in row.value
        assert "global-db is not running" in row.value
        assert "stack trace" not in row.value

