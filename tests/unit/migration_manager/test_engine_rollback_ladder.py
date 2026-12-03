"""The engine upgrade rollback ladder: move the upgraded datadir aside, put the pre-upgrade
backup back, verify the old engine against a pre-upgrade record, and fall back to loading the
dump into a fresh datadir if that verification fails. Nothing it does ever deletes data, and a
second failure stops with exit 1 naming every path involved (B129).
"""

import contextlib
from unittest.mock import MagicMock

import pytest
import typer

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _EngineUpgradeRollbackState
from frappe_manager.utils.datadir_park import read_marker

PRE_UPGRADE_RECORD = {"databases": ["shop"], "tables": {"shop": {"tabUser": 3}}}


@pytest.fixture
def step(tmp_path, monkeypatch):
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    migration.output = MagicMock()
    migration.logger = MagicMock()
    migration.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")

    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    compose_path.write_text("services: {}\n")
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = {"services": {"global-db": {"image": "mariadb:10.6"}}}
    migration.services_manager = MagicMock()
    migration.services_manager.compose_file_manager = cfm

    monkeypatch.setattr(migrate_mod, "MariaDBManager", MagicMock())
    monkeypatch.setattr(migrate_mod, "DatabaseServerServiceInfo", MagicMock())
    monkeypatch.setattr(migrate_mod, "spinner", lambda *a, **k: contextlib.nullcontext())
    return migration


def _upgraded_datadir(tmp_path):
    datadir = tmp_path / "services" / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "mysql_upgrade_info").write_text("11.8.9-MariaDB\n")
    return datadir


def _pre_upgrade_copy(session_dir):
    backup_dir = session_dir / "mariadb-datadir"
    backup_dir.mkdir(parents=True)
    (backup_dir / "mysql_upgrade_info").write_text("10.6.28-MariaDB\n")
    return backup_dir


def _state(datadir, backup_dir, *, dump_path=None):
    return _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup={"tier": "copy", "path": backup_dir, "total_bytes": 0},
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=dump_path,
        old_image="mariadb:10.6",
    )


def test_a_verified_restore_clears_the_marker_and_reports_success(step, tmp_path):
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    step._engine_rollback_state = _state(datadir, backup_dir)
    step._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    step._rollback_engine_datadir()

    assert (datadir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "verified against the pre-upgrade record" in printed
    assert step._engine_rollback_state is None


def test_a_mismatch_parks_the_restore_and_falls_back_to_the_dump(step, tmp_path):
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    # The restored copy answers, but not with what the pre-upgrade record expects.
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock()

    step._rollback_engine_datadir()

    step._restore_dump_into_server.assert_called_once()
    assert datadir.is_dir()  # the fresh datadir for the dump import
    mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
    assert (mismatch_dir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    upgraded_dir = session_dir / "mariadb-datadir-upgraded"
    assert (upgraded_dir / "mysql_upgrade_info").read_text() == "11.8.9-MariaDB\n"
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh datadir" in printed


def test_a_failed_start_of_the_restored_engine_falls_through_to_the_dump_rung(step, tmp_path):
    """The restored datadir's own engine refusing to start -- the old engine rejecting the
    still-new-format files, a port clash, anything `docker compose up` can raise -- is the
    SAME unusable-restore outcome a verification mismatch is. It must fall through to the
    dump rung, not escape `_rollback_engine_datadir` as an unhandled exception."""
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    step._restore_dump_into_server = MagicMock()
    start_failure = DockerException(
        ["docker", "compose", "up", "global-db"],
        SubprocessOutput(stdout=[], stderr=["old engine refused the datadir"], combined=[], exit_code=1),
    )
    # First `compose.up` -- the restored datadir's own engine -- fails to start; the second
    # -- the fresh datadir for the dump rung -- succeeds.
    step.services_manager.compose.up.side_effect = [start_failure, None]

    step._rollback_engine_datadir()

    step._restore_dump_into_server.assert_called_once()
    assert datadir.is_dir()  # the fresh datadir for the dump import
    mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
    assert (mismatch_dir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    upgraded_dir = session_dir / "mariadb-datadir-upgraded"
    assert (upgraded_dir / "mysql_upgrade_info").read_text() == "11.8.9-MariaDB\n"
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh datadir" in printed


def test_a_second_failure_stops_destroys_nothing_and_names_all_three_paths(step, tmp_path):
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock(side_effect=RuntimeError("source failed"))

    with pytest.raises(typer.Exit):
        step._rollback_engine_datadir()

    upgraded_dir = session_dir / "mariadb-datadir-upgraded"
    mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
    assert upgraded_dir.is_dir()
    assert mismatch_dir.is_dir()
    assert dump_path.is_file()
    # The marker is left standing: the data is genuinely unresolved, so the next engine start
    # must keep refusing rather than silently starting over whatever is at the canonical path.
    marker = read_marker(tmp_path / "services")
    assert marker is not None
    named = step.output.display_error.call_args.args[0]
    assert str(upgraded_dir) in named
    assert str(mismatch_dir) in named
    assert str(dump_path) in named


def test_skip_db_backup_leaves_a_warning_and_does_not_touch_the_datadir(step, tmp_path):
    datadir = _upgraded_datadir(tmp_path)
    before = (datadir / "mysql_upgrade_info").read_text()
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir, datadir_backup=None, pre_upgrade_record=None, dump_path=None, old_image="mariadb:10.6"
    )

    step._rollback_engine_datadir()

    assert (datadir / "mysql_upgrade_info").read_text() == before
    assert read_marker(tmp_path / "services") is None  # never parked: nothing was moved
    assert "NOT rolled back" in step.output.warning.call_args.args[0]


def test_no_rollback_state_at_all_is_a_silent_no_op(step, tmp_path):
    """The engine step never ran this migration (no upgrade was needed, or it never got far
    enough to touch the live engine): nothing to undo, and nothing to say about it."""
    step._rollback_engine_datadir()

    step.output.warning.assert_not_called()
    step.output.display_error.assert_not_called()


def test_the_dump_load_does_not_duplicate_the_e_flag(tmp_path, monkeypatch):
    """`db_run_query` supplies `-e` itself. A second one made mysql read the quoted path as a
    database name, so the ladder's deepest rung failed on every host with "Unknown database".
    """
    import gzip as _gzip

    from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

    dump = tmp_path / "global-db-all-databases.sql.gz"
    with _gzip.open(dump, "wb") as fh:
        fh.write(b"-- dump\n")

    step = MigrationV100.__new__(MigrationV100)
    step.services_manager = MagicMock()
    manager = MagicMock()

    step._restore_dump_into_server(manager, dump)

    sent = manager.db_run_query.call_args.args[0]
    assert not sent.lstrip("'\"").startswith("-e"), f"a second -e reached mysql: {sent}"
    assert "source " in sent
