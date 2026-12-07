"""`undo_services_migrate` end to end: the engine datadir rollback must finish BEFORE anything
tries to start the restored stack, or the old engine's very first start happens against data it
cannot read (the still-upgraded files) and nothing is left afterwards to retry the start. This
pins the ordering directly, rather than through each half in isolation, which is exactly how the
bug slipped past the ladder tests and the rename-rollback tests on their own.
"""

import contextlib
from unittest.mock import MagicMock

import pytest

from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_exceptions import TerminalRollbackFailure
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100, _EngineUpgradeRollbackState

PRE_UPGRADE_RECORD = {"databases": ["shop"], "tables": {"shop": {"tabUser": 3}}}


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


@pytest.fixture
def migration(tmp_path, monkeypatch):
    m = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    m.output = MagicMock()
    m.logger = MagicMock()
    m._was_running = set()
    m._old_subnets = {}
    m.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")

    compose_path = tmp_path / "services" / "docker-compose.yml"
    compose_path.parent.mkdir(parents=True)
    compose_path.write_text("services:\n  global-db:\n    image: mariadb:10.6\n")
    cfm = MagicMock()
    cfm.compose_path = compose_path
    cfm.yml = {"services": {"global-db": {"image": "mariadb:10.6"}}}
    cfm.get_all_images.return_value = {
        "global-db": {"name": "mariadb", "tag": "10.6", "digest": None, "image": "mariadb:10.6"}
    }
    cfm.is_service_profile_disabled.return_value = False
    m.services_manager = MagicMock()
    m.services_manager.compose_file_manager = cfm
    m.benches_manager = MagicMock()
    m.benches_manager.get_all_benches.return_value = {}

    monkeypatch.setattr(migrate_mod, "MariaDBManager", MagicMock())
    monkeypatch.setattr(migrate_mod, "DatabaseServerServiceInfo", MagicMock())
    monkeypatch.setattr(migrate_mod, "spinner", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", MagicMock())
    return m


def test_the_datadir_is_rolled_back_before_any_full_stack_start(migration, tmp_path):
    """Pins the bug directly: the full-stack start that used to live at the tail of
    `_undo_service_rename_services` ran BEFORE the engine datadir rollback, so the old
    engine's first start was against the still-upgraded files. Every `compose.up` call here
    -- including the engine-specific one -- must see the RESTORED datadir marker, and the
    engine-specific start must happen strictly before the full-stack start."""
    session_dir = migration.backup_manager.backup_dir
    datadir = _upgraded_datadir(tmp_path)
    backup_dir = _pre_upgrade_copy(session_dir)
    migration._engine_rollback_state = _EngineUpgradeRollbackState(
        datadir=datadir,
        datadir_backup={"tier": "copy", "path": backup_dir, "total_bytes": 0},
        pre_upgrade_record=PRE_UPGRADE_RECORD,
        dump_path=None,
        old_image="mariadb:10.6",
        new_image_started=True,
    )
    migration._engine_state_snapshot = MagicMock(return_value=PRE_UPGRADE_RECORD)

    calls = []

    def record_up(*, services=(), **kwargs):
        calls.append((tuple(services), (datadir / "mysql_upgrade_info").read_text()))

    migration.services_manager.compose.up.side_effect = record_up

    migration.undo_services_migrate()

    # The engine-specific start happens first, the full-stack start last.
    assert [services for services, _ in calls] == [("global-db",), ()]
    # By EVERY `up` call -- including the first, engine-specific one -- the datadir already
    # reads the restored (pre-upgrade) marker, never the upgraded one.
    assert all(content == "10.6.28-MariaDB\n" for _, content in calls)
    # The ladder itself reports success: the ordering fix did not break the happy path.
    printed = " ".join(str(c.args[0]) for c in migration.output.effect.call_args_list if c.args)
    assert "database/table list and estimated row counts match the pre-upgrade record" in printed


def test_an_exhausted_engine_ladder_still_lets_the_full_stack_start_run(migration):
    """The engine ladder raising `TerminalRollbackFailure` must not abandon restarting the
    rest of the stack: that restart is independent unwinding, not a retry of the engine."""
    migration._engine_rollback_state = object()  # any non-None value marks engine_was_stopped
    migration._undo_admin_tools_and_config_services = MagicMock(
        side_effect=TerminalRollbackFailure("Nothing destroyed: recover the engine by hand.")
    )

    with pytest.raises(TerminalRollbackFailure) as exc_info:
        migration.undo_services_migrate()

    migration.services_manager.compose.up.assert_called_once_with(
        services=[], detach=True, pull="never", stream=False
    )
    assert exc_info.value.messages == ["Nothing destroyed: recover the engine by hand."]


def test_a_docker_failure_restarting_the_stack_is_combined_with_the_ladders_own_failure(migration):
    """Two failures in one unwind: the stack refusing to start after the engine ladder already
    exhausted itself must be reported ALONGSIDE that failure, never replacing it."""
    from frappe_manager.docker.docker_exceptions import DockerException
    from frappe_manager.docker.subprocess_output import SubprocessOutput

    migration._engine_rollback_state = object()
    migration._undo_admin_tools_and_config_services = MagicMock(
        side_effect=TerminalRollbackFailure("The engine ladder exhausted itself.")
    )
    migration.services_manager.compose.up.side_effect = DockerException(
        ["docker", "compose", "up"],
        SubprocessOutput(stdout=[], stderr=["Cannot connect to the Docker daemon"], combined=[], exit_code=1),
    )

    with pytest.raises(TerminalRollbackFailure) as exc_info:
        migration.undo_services_migrate()

    assert exc_info.value.messages[0] == "The engine ladder exhausted itself."
    assert "would not" in exc_info.value.messages[1]
    assert len(exc_info.value.messages) == 2
