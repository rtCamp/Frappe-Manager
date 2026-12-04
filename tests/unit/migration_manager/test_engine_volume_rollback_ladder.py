"""The named-volume rollback ladder, `_rollback_engine_volume`: the same rungs as the
bind-mount ladder in `test_engine_rollback_ladder.py` (restore, start, verify, fall back to the
dump, never destroy) but nothing is MOVED -- a docker volume has no rename -- so each park step
is a copy-then-clear instead.
"""

import contextlib
from unittest.mock import MagicMock, call

import pytest

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_exceptions import TerminalRollbackFailure
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _EngineUpgradeRollbackState
from frappe_manager.utils.datadir_park import read_marker
from frappe_manager.utils.helpers import upstream_images

PRE_UPGRADE_RECORD = {"databases": ["shop"], "tables": {"shop": {"tabUser": 3}}}
VOLUME = "fm-mariadb-data"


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
    # Same default as the bind-mount ladder's twin fixture: an empty status list is the "stop
    # worked" assumption every existing test here already makes.
    migration.services_manager.compose.get_all_services_status.return_value = []

    monkeypatch.setattr(migrate_mod, "MariaDBManager", MagicMock())
    monkeypatch.setattr(migrate_mod, "DatabaseServerServiceInfo", MagicMock())
    monkeypatch.setattr(migrate_mod, "spinner", lambda *a, **k: contextlib.nullcontext())
    # The ladder's own volume plumbing is docker I/O; it is pinned by call order/arguments
    # here, the same way `_restore_datadir_backup`'s bind-mount COPY is pinned for real in the
    # other file, never by shelling out to a live daemon in a unit test.
    migration._volume_copy = MagicMock()
    migration._volume_clear = MagicMock()
    migration._restore_volume_backup = MagicMock()
    return migration


def _state(volume_backup, *, dump_path=None):
    return _EngineUpgradeRollbackState(
        datadir=None,
        datadir_backup=None,
        volume=VOLUME,
        volume_backup=volume_backup,
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=dump_path,
        old_image="mariadb:10.6",
        new_image_started=True,
    )


def test_a_verified_restore_clears_the_marker_and_reports_success(step, tmp_path):
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    step._engine_rollback_state = _state(backup)
    step._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    step._rollback_engine_volume(step._engine_rollback_state)

    timestamp = step.backup_manager.migration_timestamp
    step._volume_copy.assert_called_once_with(VOLUME, f"{VOLUME}-upgraded-{timestamp}")
    step._volume_clear.assert_called_once_with(VOLUME)
    step._restore_volume_backup.assert_called_once_with(backup, VOLUME)
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "database/table list and estimated row counts match the pre-upgrade record" in printed
    assert step._engine_rollback_state is None


def test_the_ladders_own_stop_and_up_calls_carry_an_exec_timeout(step, tmp_path):
    """Same reasoning as the bind-mount ladder's twin test: `compose.stop`'s `timeout=120` is
    compose's OWN `--timeout` grace, not a bound on the subprocess call, and `compose.up` had no
    bound at all. The host is already down at this point, the worst place for either to hang."""
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    step._engine_rollback_state = _state(backup)
    step._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    step._rollback_engine_volume(step._engine_rollback_state)

    stop_kwargs = step.services_manager.compose.stop.call_args.kwargs
    assert stop_kwargs["exec_timeout"] == migrate_mod.ENGINE_STOP_EXEC_TIMEOUT_SECONDS
    up_kwargs = step.services_manager.compose.up.call_args.kwargs
    assert up_kwargs["exec_timeout"] == migrate_mod.COMPOSE_RECREATE_EXEC_TIMEOUT_SECONDS


def test_a_stop_that_did_not_actually_stop_the_container_refuses_rather_than_copying_it_live(step):
    """Same gap as the bind-mount ladder's twin test: a `compose.stop` whose own failure is
    suppressed must not be read as success when the container is still reported running --
    copying the live volume would create exactly the hot-copy corruption the pre-upgrade
    backup's own read lock exists to prevent, just on the way back instead of forward."""
    from frappe_manager.exceptions import FrappeManagerException

    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    step._engine_rollback_state = _state(backup)
    step.services_manager.compose_file_manager.get_container_names.return_value = {"global-db": "fm_mariadb"}
    step.services_manager.compose.get_all_services_status.return_value = [
        {"Name": "fm_mariadb", "State": "running"}
    ]

    with pytest.raises(FrappeManagerException, match="still running"):
        step._rollback_engine_volume(step._engine_rollback_state)

    step._volume_copy.assert_not_called()
    step._volume_clear.assert_not_called()


def test_a_verification_that_raises_falls_through_to_the_dump_rung_like_a_mismatch(step, tmp_path):
    """Same gap the bind-mount ladder had: `_engine_state_snapshot` used to sit in an `else:`
    clause OUTSIDE the try/except guarding the start, so a `DockerException` from it escaped
    `_rollback_engine_volume` entirely instead of falling through to the dump rung."""
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    dump_path = step.backup_manager.backup_dir / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    step._restore_dump_into_server = MagicMock()
    step._engine_state_snapshot = MagicMock(
        side_effect=DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=-9),
        )
    )

    step._rollback_engine_volume(step._engine_rollback_state)

    step._restore_dump_into_server.assert_called_once()
    timestamp = step.backup_manager.migration_timestamp
    assert step._volume_copy.call_args_list == [
        call(VOLUME, f"{VOLUME}-upgraded-{timestamp}"),
        call(VOLUME, f"{VOLUME}-restored-mismatch-{timestamp}"),
    ]
    assert step._volume_clear.call_count == 2
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh volume" in printed


def test_a_mismatch_parks_the_restore_and_falls_back_to_the_dump(step, tmp_path):
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    dump_path = step.backup_manager.backup_dir / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    # The restored volume answers, but not with what the pre-upgrade record expects.
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock()

    step._rollback_engine_volume(step._engine_rollback_state)

    step._restore_dump_into_server.assert_called_once()
    timestamp = step.backup_manager.migration_timestamp
    assert step._volume_copy.call_args_list == [
        call(VOLUME, f"{VOLUME}-upgraded-{timestamp}"),
        call(VOLUME, f"{VOLUME}-restored-mismatch-{timestamp}"),
    ]
    assert step._volume_clear.call_count == 2  # once after each park: upgraded, then mismatch
    assert read_marker(tmp_path / "services") is None
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh volume" in printed


def test_a_failed_start_of_the_restored_engine_falls_through_to_the_dump_rung(step, tmp_path):
    """The restored volume's own engine refusing to start is the SAME unusable-restore outcome
    a verification mismatch is: it must fall through to the dump rung, not escape
    `_rollback_engine_volume` as an unhandled exception."""
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    dump_path = step.backup_manager.backup_dir / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    step._restore_dump_into_server = MagicMock()
    start_failure = DockerException(
        ["docker", "compose", "up", "global-db"],
        SubprocessOutput(stdout=[], stderr=["old engine refused the volume"], combined=[], exit_code=1),
    )
    step.services_manager.compose.up.side_effect = [start_failure, None]

    step._rollback_engine_volume(step._engine_rollback_state)

    step._restore_dump_into_server.assert_called_once()
    assert step._volume_clear.call_count == 2
    assert read_marker(tmp_path / "services") is None


def test_a_second_failure_stops_destroys_nothing_and_names_all_three_paths(step, tmp_path):
    backup = {"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0}
    dump_path = step.backup_manager.backup_dir / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock(side_effect=RuntimeError("source failed"))

    with pytest.raises(TerminalRollbackFailure) as exc_info:
        step._rollback_engine_volume(step._engine_rollback_state)

    timestamp = step.backup_manager.migration_timestamp
    upgraded_volume = f"{VOLUME}-upgraded-{timestamp}"
    mismatch_volume = f"{VOLUME}-restored-mismatch-{timestamp}"
    # The marker is left standing: the data is genuinely unresolved, so the next engine start
    # must keep refusing rather than silently starting over whatever is at the canonical name.
    marker = read_marker(tmp_path / "services")
    assert marker is not None
    # Not yet displayed: the message rides the exception until the end of the whole unwind.
    named = exc_info.value.messages[0]
    assert upgraded_volume in named
    assert mismatch_volume in named
    assert str(dump_path) in named
    step.output.display_error.assert_not_called()


def test_skip_db_backup_leaves_a_warning_and_repoints_compose_at_the_new_image(step, tmp_path):
    """Same trap as the bind-mount ladder's twin test: no backup to restore the volume from,
    so the compose must be re-pointed at the new image rather than left on the old one.
    """
    cfm = step.services_manager.compose_file_manager
    step._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=None, datadir_backup=None, volume=VOLUME, volume_backup=None, dump_path=None, old_image="mariadb:10.6"
    )

    step._rollback_engine_volume(step._engine_rollback_state)

    step._volume_copy.assert_not_called()
    step._volume_clear.assert_not_called()
    assert read_marker(tmp_path / "services") is None  # never parked: nothing was touched
    assert "NOT rolled back" in step.output.warning.call_args.args[0]
    cfm.reload.assert_called_once()
    cfm.write_to_file.assert_called_once()
    assert cfm.yml["services"]["global-db"]["image"] == upstream_images()["mariadb"]


def test_no_rollback_state_at_all_is_a_silent_no_op(step):
    """The engine step never ran this migration (no upgrade was needed, or it never got far
    enough to touch the live engine): nothing to undo, and nothing to say about it."""
    step._engine_rollback_state = None

    step._rollback_engine_datadir()

    step.output.warning.assert_not_called()
    step.output.display_error.assert_not_called()


def test_rollback_engine_datadir_dispatches_to_the_volume_ladder_for_a_volume_state(step):
    """`_rollback_engine_datadir` is the one entry point `_undo_admin_tools_and_config_services`
    calls; it must route a volume-shaped state to the volume ladder, never the bind-mount one."""
    state = _state({"tier": "copy", "volume": f"{VOLUME}-pre-upgrade-TS", "total_bytes": 0})
    step._engine_rollback_state = state
    step._rollback_engine_volume = MagicMock()
    step._rollback_datadir_bind_mount = MagicMock()

    step._rollback_engine_datadir()

    step._rollback_engine_volume.assert_called_once_with(state)
    step._rollback_datadir_bind_mount.assert_not_called()


def test_archive_tier_parks_stream_straight_to_a_host_archive_and_skip_the_redundant_mismatch_copy(
    step, tmp_path, monkeypatch
):
    """Same archive-tier economics as the bind-mount ladder, for the same reason: docker's own
    volume storage is the scarce resource that tier was chosen over (`_choose_volume_disk_tier`
    picks it precisely because there is no room for one more full-size volume), so a park here
    must never create a second one either. The upgraded volume is streamed straight to a
    host-side archive (never `_volume_copy`, which would make a full volume); the
    restored-but-unverified copy is not parked as a volume at all, since it is exactly the
    pre-upgrade archive already kept.
    """
    archive_path = tmp_path / "backups" / "mariadb-volume.tar.gz"
    backup = {"tier": "archive", "path": archive_path, "total_bytes": 999}
    dump_path = tmp_path / "backups" / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    step._archive_rollback_park_volume = MagicMock()
    # The restored volume answers, but not with what the pre-upgrade record expects.
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock()

    step._rollback_engine_volume(step._engine_rollback_state)

    # The upgraded park streamed straight to a host archive -- never a second full volume.
    step._archive_rollback_park_volume.assert_called_once()
    archive_call_args = step._archive_rollback_park_volume.call_args.args
    assert archive_call_args[0] == VOLUME
    assert archive_call_args[1] == step.backup_manager.backup_dir / "mariadb-volume-upgraded.tar.gz"
    # `_volume_copy` never ran at all: not for the upgraded park (archived instead) and not
    # for a mismatch park (skipped -- the archive already holds that data).
    step._volume_copy.assert_not_called()
    # The live volume was still cleared twice: once after the archive park, once after the
    # mismatch is found and discarded rather than copied anywhere.
    assert step._volume_clear.call_args_list == [call(VOLUME), call(VOLUME)]
    step._restore_dump_into_server.assert_called_once()
    printed = " ".join(str(c.args[0]) for c in step.output.effect.call_args_list if c.args)
    assert "loading the pre-upgrade dump into a fresh volume" in printed


def test_archive_tier_second_failure_names_the_kept_archive_for_the_skipped_mismatch_park(
    step, tmp_path, monkeypatch
):
    """Nothing destroyed still has to hold when BOTH rungs fail: the operator reads one
    message naming every path worth recovering from by hand, and the mismatch park that this
    tier never made must be named by what it would have held instead -- the pre-upgrade
    archive, which is still sitting right there.
    """
    archive_path = tmp_path / "backups" / "mariadb-volume.tar.gz"
    backup = {"tier": "archive", "path": archive_path, "total_bytes": 999}
    dump_path = tmp_path / "backups" / "dump.sql.gz"
    dump_path.parent.mkdir(parents=True)
    dump_path.write_bytes(b"not a real dump, just a path")
    step._engine_rollback_state = _state(backup, dump_path=dump_path)
    step._archive_rollback_park_volume = MagicMock()
    step._engine_state_snapshot = MagicMock(return_value={"databases": [], "tables": {}})
    step._restore_dump_into_server = MagicMock(side_effect=RuntimeError("source failed"))

    with pytest.raises(TerminalRollbackFailure) as exc_info:
        step._rollback_engine_volume(step._engine_rollback_state)

    named = exc_info.value.messages[0]
    assert str(step.backup_manager.backup_dir / "mariadb-volume-upgraded.tar.gz") in named
    assert str(archive_path) in named  # where the skipped mismatch park's evidence still lives
    assert str(dump_path) in named

