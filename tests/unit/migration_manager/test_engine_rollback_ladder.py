"""The engine upgrade rollback ladder: move the upgraded datadir aside, put the pre-upgrade
backup back, verify the old engine against a pre-upgrade record, and fall back to loading the
dump into a fresh datadir if that verification fails. Nothing it does ever deletes data, and a
second failure stops with exit 1 naming every path involved (B129).
"""

import contextlib
import tarfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_exceptions import TerminalRollbackFailure
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _EngineUpgradeRollbackState
from frappe_manager.services_manager.database_service_manager import (
    DatabaseServerServiceInfo as RealDatabaseServerServiceInfo,
)
from frappe_manager.services_manager.services_exceptions import DatabaseServiceStartTimeout
from frappe_manager.utils.datadir_park import read_marker
from frappe_manager.utils.helpers import upstream_images
from frappe_manager.utils.prune import dir_size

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
    # `_confirm_global_db_stopped` asks docker directly, after `compose.stop`, whether
    # global-db is still running: an empty status list is the "stop worked" default every
    # existing test here already assumes, so only a test that overrides this is exercising the
    # "still running" refusal.
    migration.services_manager.compose.get_all_services_status.return_value = []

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
        new_image_started=True,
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
    assert "database/table list and estimated row counts match the pre-upgrade record" in printed
    assert step._engine_rollback_state is None


def test_a_stop_that_did_not_actually_stop_the_container_refuses_rather_than_parking_it_live(step, tmp_path):
    """`compose.stop` above is wrapped in `contextlib.suppress(DockerException)`, so a stop
    that times out leaves this rung running anyway -- but running against a CONTAINER docker
    still reports as `running` must not be treated the same as a successful stop: parking a
    live datadir would create exactly the hot-copy corruption the pre-upgrade backup's own read
    lock exists to prevent, just on the way back instead of forward."""
    from frappe_manager.exceptions import FrappeManagerException

    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    step._engine_rollback_state = _state(datadir, backup_dir)
    step.services_manager.compose_file_manager.get_container_names.return_value = {"global-db": "fm_mariadb"}
    step.services_manager.compose.get_all_services_status.return_value = [
        {"Name": "fm_mariadb", "State": "running"}
    ]

    with pytest.raises(FrappeManagerException, match="still running"):
        step._rollback_engine_datadir()

    # Refused before touching the live datadir at all.
    assert (datadir / "mysql_upgrade_info").read_text() == "11.8.9-MariaDB\n"


def test_the_ladders_own_stop_and_up_calls_carry_an_exec_timeout(step, tmp_path):
    """Neither call had a bound of its own before: `compose.stop`'s `timeout=120` is compose's
    OWN `--timeout` grace for the container, not a bound on the subprocess call itself, and
    `compose.up` had none at all. The host is already down at this point in the ladder, which is
    the worst place for either to simply never return."""
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    step._engine_rollback_state = _state(datadir, backup_dir)
    step._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    step._rollback_engine_datadir()

    stop_kwargs = step.services_manager.compose.stop.call_args.kwargs
    assert stop_kwargs["exec_timeout"] == migrate_mod.ENGINE_STOP_EXEC_TIMEOUT_SECONDS
    up_kwargs = step.services_manager.compose.up.call_args.kwargs
    assert up_kwargs["exec_timeout"] == migrate_mod.COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS


def test_a_verification_that_raises_falls_through_to_the_dump_rung_like_a_mismatch(step, tmp_path):
    """`_engine_state_snapshot` runs a real query against the just-started engine and can hang
    (now: fail) the exact same way the ping that preceded it used to: a crash-looping container
    that answers `compose.up` but never accepts a connection. Before, this call sat in an
    `else:` clause OUTSIDE the try/except guarding the start, so a `DockerException` from it
    escaped `_rollback_engine_datadir` entirely instead of falling through to the dump rung the
    way a mismatch or a start failure already do."""
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    step._restore_dump_into_server = MagicMock()
    step._engine_state_snapshot = MagicMock(
        side_effect=DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=-9),
        )
    )

    step._rollback_engine_datadir()

    step._restore_dump_into_server.assert_called_once()
    assert datadir.is_dir()  # the fresh datadir for the dump import
    mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
    assert (mismatch_dir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh datadir" in printed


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


def test_a_restored_engine_that_starts_but_never_answers_falls_through_to_the_dump_rung(step, tmp_path):
    """The container coming up is not the same as the server inside it answering: M10's
    corrupted datadir backup makes `compose up` succeed (the container starts, crash-looping)
    while `wait_till_db_start` is what times out -- never a `DockerException` from `up` itself.
    Before the ping it polls on carried its own subprocess timeout, this hung instead of
    raising, so this except clause -- the one that falls through to the dump rung -- could
    never run."""
    session_dir = step.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    step._restore_dump_into_server = MagicMock()
    # `compose up` succeeds both times; the restored engine's OWN wait_till_db_start times out,
    # the fresh engine's (for the dump rung) still answers.
    migrate_mod.MariaDBManager.return_value.wait_till_db_start.side_effect = [
        DatabaseServiceStartTimeout(150, "global-db"),
        None,
    ]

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


def test_a_crash_looping_restored_engine_reaches_the_dump_rung_without_exhausting_the_old_budget(
    tmp_path, monkeypatch
):
    """The real `MariaDBManager.wait_till_db_start` this time -- not mocked away like every test
    above -- against a docker client shaped exactly like M10's corrupted datadir: the restored
    container never answers a ping AND its RestartCount climbs between polls, because
    `restart: always` keeps recreating it. That must fail over to the dump rung after ONE
    ping, not the old 30-attempt/150s budget, and the fresh engine the dump rung starts (which
    never crash-loops here) must still be allowed to answer normally.
    """
    migration = MigrationV100.__new__(MigrationV100)
    migration.output = MagicMock()
    migration.logger = MagicMock()
    migration.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")

    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    compose_path.write_text("services: {}\n")
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = {"services": {"global-db": {"image": "mariadb:10.6"}}}
    cfm.get_container_names.return_value = {"global-db": "fm_mariadb"}
    migration.services_manager = MagicMock()
    migration.services_manager.compose_file_manager = cfm

    monkeypatch.setattr(migrate_mod, "spinner", lambda *a, **k: contextlib.nullcontext())
    # MariaDBManager is the REAL class here: only its endpoint resolution is faked, not its
    # wait loop.
    info = RealDatabaseServerServiceInfo(host="global-db", user="root", port=3306, password="pw")
    monkeypatch.setattr(
        migrate_mod, "DatabaseServerServiceInfo", MagicMock(import_from_compose_file=MagicMock(return_value=info))
    )

    docker = migration.services_manager.docker
    docker.compose.get_all_services_status.return_value = [
        {"Name": "fm_mariadb", "Service": "global-db", "State": "running"}
    ]
    # Ping: the restored engine never says "alive" (call 1); the fresh engine the dump rung
    # starts does, immediately (call 2) -- it never crash-loops, so it answers like any healthy
    # start.
    docker.compose.exec.side_effect = [
        SubprocessOutput(stdout=["ERROR 2002 (HY000)"], stderr=[], combined=["ERROR 2002 (HY000)"], exit_code=1),
        SubprocessOutput(stdout=["mysqld is alive"], stderr=[], combined=["mysqld is alive"], exit_code=0),
    ]
    # RestartCount: 0 (baseline), then 1 (climbed -- the restored container already got
    # recreated once by the time we poll again) for the restored engine; a third read (the
    # fresh engine's own baseline) is never compared against anything because its ping already
    # succeeds on the first poll, so its value does not matter.
    docker.container_inspect.side_effect = [0, 1, 1]

    session_dir = migration.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    dump_path = session_dir / "dump.sql.gz"
    dump_path.write_bytes(b"not a real dump, just a path")
    migration._engine_rollback_state = _state(datadir, backup_dir, dump_path=dump_path)
    migration._restore_dump_into_server = MagicMock()

    migration._rollback_engine_datadir()

    migration._restore_dump_into_server.assert_called_once()
    # Exactly one ping for the restored engine: the climb raised before a second attempt, let
    # alone the old 30.
    assert docker.compose.exec.call_count == 2
    mismatch_dir = session_dir / "mariadb-datadir-restored-mismatch"
    assert (mismatch_dir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in migration.output.effect.call_args_list if c.args)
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

    with pytest.raises(TerminalRollbackFailure) as exc_info:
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
    # Not yet displayed: the message rides the exception until the end of the whole unwind,
    # so display_error must not have been called with it here.
    named = exc_info.value.messages[0]
    assert str(upgraded_dir) in named
    assert str(mismatch_dir) in named
    assert str(dump_path) in named
    step.output.display_error.assert_not_called()


def test_skip_db_backup_leaves_a_warning_and_repoints_compose_at_the_new_image(step, tmp_path):
    """No pre-upgrade copy to restore from: the datadir stays on the new engine, so the
    compose a prior restore already put back must be re-pointed there too -- otherwise the
    next start pairs the OLD image with data already on the new redo log format (B131's trap).
    """
    datadir = _upgraded_datadir(tmp_path)
    before = (datadir / "mysql_upgrade_info").read_text()
    cfm = step.services_manager.compose_file_manager
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup=None,
        pre_upgrade_record=None,
        dump_path=None,
        old_image="mariadb:10.6",
        new_image_started=True,
    )

    step._rollback_engine_datadir()

    assert (datadir / "mysql_upgrade_info").read_text() == before
    assert read_marker(tmp_path / "services") is None  # never parked: nothing was moved
    assert "NOT rolled back" in step.output.warning.call_args.args[0]
    cfm.reload.assert_called_once()
    cfm.write_to_file.assert_called_once()
    assert cfm.yml["services"]["global-db"]["image"] == upstream_images()["mariadb"]


def test_a_refusal_before_the_new_image_ever_started_leaves_the_datadir_untouched(step, tmp_path):
    """The disk gate (or a disk-watch kill mid-copy) raises inside `_backup_global_db_before_upgrade`,
    stopped before the image rewrite: `datadir_backup` is None but `dump_path` is set, from the
    dump taken earlier while the engine still ran -- the same shape `--skip-db-backup` leaves,
    which the `datadir_backup is None and dump_path is None` skip above does NOT catch. Parking
    and reloading here would destroy the one untouched copy to "recover" from a risk the run
    never took."""
    datadir = _upgraded_datadir(tmp_path)  # name is historical here: nothing ever reached it
    before = (datadir / "mysql_upgrade_info").read_text()
    dump_path = tmp_path / "dump.sql.gz"
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup=None,
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=dump_path,
        old_image="mariadb:10.6",
        new_image_started=False,
    )

    step._rollback_engine_datadir()

    assert (datadir / "mysql_upgrade_info").read_text() == before
    assert read_marker(tmp_path / "services") is None  # never parked: nothing was moved
    assert not (step.backup_manager.backup_dir / "mariadb-datadir-upgraded").exists()
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "untouched" in printed and "mariadb:10.6" in printed
    step.output.warning.assert_not_called()
    step.output.display_error.assert_not_called()
    assert step._engine_rollback_state is None


def test_a_refusal_before_the_new_image_ever_started_actually_restarts_the_old_engine(step, tmp_path):
    """The datadir is untouched, but the container itself may be mid-shutdown from an
    interrupted `compose stop` (Ctrl-C) -- a later, untargeted `compose up` elsewhere
    (`_start_restored_global_stack`) can see it as still "running" and do nothing, leaving the
    host dark once the pending SIGTERM finishes it off. This pins the restart as targeted and
    explicit here, not left to that later call."""
    datadir = _upgraded_datadir(tmp_path)
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup=None,
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=tmp_path / "dump.sql.gz",
        old_image="mariadb:10.6",
        new_image_started=False,
    )

    step._rollback_engine_datadir()

    step.services_manager.compose.stop.assert_called_once_with(
        services=["global-db"], timeout=120, exec_timeout=migrate_mod.ENGINE_STOP_EXEC_TIMEOUT_SECONDS
    )
    step.services_manager.compose.up.assert_called_once_with(
        services=["global-db"],
        force_recreate=True,
        detach=True,
        pull="missing",
        exec_timeout=migrate_mod.COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS,
    )
    assert "the global database engine" in step.rollback_reverted


def test_a_restart_that_fails_is_reported_incomplete_not_a_silent_promise(step, tmp_path):
    """SIGINT mid-stop, then the restart ALSO fails: the operator must be told the engine is
    down, not reassured it "will come back up" when nothing actually brought it back."""
    datadir = _upgraded_datadir(tmp_path)
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup=None,
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=tmp_path / "dump.sql.gz",
        old_image="mariadb:10.6",
        new_image_started=False,
    )
    step.services_manager.compose.up.side_effect = DockerException(
        ["docker", "compose", "up"],
        SubprocessOutput(stdout=[], stderr=["boom"], combined=[], exit_code=1),
    )

    step._rollback_engine_datadir()

    assert any("did not come back up" in entry for entry in step.rollback_incomplete)
    effects = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "will come back up" not in effects
    step.output.warning.assert_called_once()
    assert step._engine_rollback_state is None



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
    # Plenty of headroom at the fake datadir, pinned rather than left to the real test
    # machine's free space: this test is about the `-e` flag, not the disk watch -- a real
    # bind-mount path lets `shutil.disk_usage` answer at all instead of hitting the live-
    # container `df` probe, which a bare MagicMock can't satisfy.
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=10 * 1024**3))

    step._restore_dump_into_server(manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=0)

    sent = manager.db_run_query.call_args_list[0].args[0]
    assert not sent.lstrip("'\"").startswith("-e"), f"a second -e reached mysql: {sent}"
    assert "source " in sent


def test_the_dump_load_opts_out_of_the_short_query_bound(tmp_path, monkeypatch):
    """`db_run_query`'s own default bounds a short admin query, but a whole-engine dump load at
    the ladder's deepest rung can honestly run for a long time against a big engine -- the same
    reason `db_export`/`db_import` stay unbounded. A tight bound here would turn a slow-but-
    honest restore into a false failure with no rung left to fall back to."""
    import gzip as _gzip

    from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

    dump = tmp_path / "global-db-all-databases.sql.gz"
    with _gzip.open(dump, "wb") as fh:
        fh.write(b"-- dump\n")

    step = MigrationV100.__new__(MigrationV100)
    step.services_manager = MagicMock()
    manager = MagicMock()
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=10 * 1024**3))

    step._restore_dump_into_server(manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=0)

    assert manager.db_run_query.call_args_list[0].kwargs["exec_timeout"] is None


def test_archive_tier_restore_extracts_without_double_nesting(tmp_path):
    """`_copy_datadir_with_disk_gate`'s archive is `tar -czf dest -C datadir.parent
    datadir.name`, so its one top-level member is already named after the canonical path.
    Extracting into `canonical_path` itself, instead of its PARENT, used to nest that member
    one level deeper (`canonical_path/data/...`), leaving the engine started against an
    effectively empty datadir -- caught live: every archive-tier verification mismatched for
    exactly this reason, burning the rung for nothing."""
    datadir = tmp_path / "services" / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "mysql_upgrade_info").write_text("10.6.28-MariaDB\n")
    (datadir / "ibdata1").write_bytes(b"x" * 4096)

    archive = tmp_path / "mariadb-datadir.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(datadir, arcname=datadir.name)

    migrate_mod.shutil.rmtree(datadir)  # the park having moved the live datadir aside first

    MigrationV100._restore_datadir_backup({"tier": "archive", "path": archive}, datadir)

    assert (datadir / "mysql_upgrade_info").read_text() == "10.6.28-MariaDB\n"
    assert (datadir / "ibdata1").is_file()
    assert not (datadir / "data").exists()  # the double-nesting this guards against


def _archive_tier_state(tmp_path, step, *, datadir_payload=b"\x00" * (300 * 1024)):
    """Builds a REAL archive-tier fixture: a live (upgraded) datadir, a pre-upgrade archive
    made exactly the way the forward path makes one, and a real (small, valid) gzip dump --
    all real files, so `dir_size`-based free-space arithmetic reflects what the ladder
    actually does to disk, not a number asserted past it.
    """
    datadir = _upgraded_datadir(tmp_path)
    (datadir / "ibdata1").write_bytes(datadir_payload)  # highly compressible, like a real datadir
    datadir_total_bytes = dir_size(datadir)

    session_dir = step.backup_manager.backup_dir
    session_dir.mkdir(parents=True, exist_ok=True)
    archive = session_dir / "mariadb-datadir.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(datadir, arcname=datadir.name)

    import gzip as gzip_module

    dump_path = session_dir / "dump.sql.gz"
    with gzip_module.open(dump_path, "wb") as f:
        f.write(b"-- every database\n")

    state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup={"tier": "archive", "path": archive, "total_bytes": datadir_total_bytes},
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=dump_path,
        old_image="mariadb:10.6",
        new_image_started=True,
    )
    return state, datadir_total_bytes, archive, dump_path


def test_archive_tier_verified_restore_compresses_the_upgraded_park_instead_of_keeping_it_full_size(
    step, tmp_path
):
    """A verified restore never reaches the dump rung, but the upgraded datadir is still
    parked (and, on this tier, compressed) BEFORE verification runs -- so this checks the park
    shrinks regardless of how the restore turns out."""
    state, _total, _archive, _dump = _archive_tier_state(tmp_path, step)
    step._engine_rollback_state = state
    step._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    step._rollback_engine_datadir()

    session_dir = step.backup_manager.backup_dir
    assert (session_dir / "mariadb-datadir-upgraded.tar.gz").is_file()
    assert not (session_dir / "mariadb-datadir-upgraded").exists()  # not kept full-size
    assert step.rollback_reverted == ["the global database engine"]


def test_archive_tier_mismatch_skips_the_redundant_park_so_the_dump_rung_still_fits(step, tmp_path, monkeypatch):
    """Case M8, scaled down: an archive-tier host (chosen because there is no room for a
    second full-size copy of the datadir) whose rollback hits a verification mismatch. Keeping
    the upgraded park AND the restored-but-unverified park in full -- the ladder's behaviour
    before this fix -- would leave less free than the dump rung's own refusal threshold; this
    host only has room for the dump rung because neither park is kept at full size.
    """
    state, datadir_total_bytes, archive, dump_path = _archive_tier_state(tmp_path, step)
    step._engine_rollback_state = state
    # The restored copy answers, but not with what the pre-upgrade record expects.
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})

    floor = 32 * 1024
    monkeypatch.setattr(migrate_mod, "DISK_SAFETY_FLOOR_BYTES", floor)
    required_at_dump_rung = floor + datadir_total_bytes

    root = tmp_path
    margin = 8 * 1024
    root_bytes_before_ladder_runs = dir_size(root)  # live datadir + archive + dump, untouched
    # Exactly the archive tier's own promise: room for ONE extra full-size copy of the
    # datadir plus the dump rung's floor -- not for two.
    simulated_total = root_bytes_before_ladder_runs + required_at_dump_rung + margin
    monkeypatch.setattr(
        migrate_mod.shutil, "disk_usage", lambda _p: SimpleNamespace(free=simulated_total - dir_size(root))
    )

    step._rollback_engine_datadir()

    session_dir = step.backup_manager.backup_dir
    assert step.rollback_reverted == ["the global database engine"]
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "pre-upgrade dump into a fresh datadir" in printed
    # Nothing destroyed, but nothing duplicated either: no second full-size copy was kept.
    assert not (session_dir / "mariadb-datadir-restored-mismatch").exists()

    # Had BOTH parks instead been kept at full, uncompressed size (the ladder's behaviour
    # before this fix) rather than one compressed and the other skipped, free space at the
    # dump rung would have been short by very nearly a whole extra datadir -- clearly under
    # its own refusal threshold, where this run's real free space clears it.
    old_scheme_free = simulated_total - root_bytes_before_ladder_runs - datadir_total_bytes
    assert old_scheme_free < required_at_dump_rung


