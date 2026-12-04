"""`FLUSH TABLES WITH READ LOCK`, held across the pre-upgrade datadir/volume copy
(`_held_global_db_read_lock` in migrate_1_0_0.py): acquired before the copy, released after --
including when the copy itself raises -- and skipped entirely when the engine container is not
actually running. `_copy_datadir_with_disk_gate`/`_copy_volume_with_disk_gate` both hold it
across their own copy AND the pre-upgrade state snapshot, so the two describe one instant.

The lock session is a real subprocess, never mocked away: `subprocess.Popen` is redirected to a
tiny python script standing in for `docker compose exec -T ... mariadb`, driven over real OS
pipes, so the actual threading/timeout machinery in `_held_global_db_read_lock` runs for real --
only the "is this actually `mariadb`" part is faked.
"""

import contextlib
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

# Stands in for the real `mariadb` CLI: prints the acquire marker once it sees the FLUSH
# statement, then blocks (reading stdin) until it sees UNLOCK, or stdin closes, then exits 0.
_FAKE_MARIADB = """
import sys
for line in sys.stdin:
    if "FLUSH TABLES" in line:
        print("FM_PRE_UPGRADE_LOCK_ACQUIRED", flush=True)
    if "UNLOCK TABLES" in line:
        break
"""

# Never prints anything and never exits on its own -- stands in for a FLUSH TABLES WITH READ
# LOCK blocked by a long-running write that never returns.
_FAKE_MARIADB_NEVER_ACQUIRES = """
import sys
for line in sys.stdin:
    pass
"""

# Exits immediately without printing anything -- stands in for FLUSH TABLES itself failing
# (a permissions error, say) before the session ever gets to confirm the lock.
_FAKE_MARIADB_DIES_IMMEDIATELY = "import sys\n"


def _step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    migration.output = MagicMock()
    return migration


def _database_manager(*, running=True):
    manager = MagicMock()
    manager._is_service_running.return_value = running
    manager.run_on_compose_service = "global-db"
    manager.docker_client.compose.docker_compose_cmd = ["docker", "compose", "-f", "/x/docker-compose.yml"]
    manager.database_server_info = MagicMock(user="root", password="secret", host="global-db", port=3306)
    return manager


def _patch_popen(monkeypatch, script: str):
    """Redirects every `subprocess.Popen` call `_held_global_db_read_lock` makes to a real
    python subprocess running `script` instead of the real argv it built -- the argv itself is
    captured and asserted on separately; this drives the acquire/release state machine against
    a REAL process and REAL pipes, not a mock standing in for one.
    """
    captured_argv = []
    processes = []
    real_popen = subprocess.Popen  # `migrate_mod.subprocess` IS the `subprocess` module itself,
    # so patching its `Popen` attribute below is global -- this fake must call the ORIGINAL,
    # never `subprocess.Popen` again, or it recurses into itself.

    def _fake_popen(argv, **kwargs):
        captured_argv.append(argv)
        process = real_popen([sys.executable, "-u", "-c", script], **kwargs)  # noqa: S603
        processes.append(process)
        return process

    monkeypatch.setattr(migrate_mod.subprocess, "Popen", _fake_popen)
    return captured_argv, processes


def test_the_lock_command_execs_into_the_running_container_with_stdin_as_a_pipe(monkeypatch):
    step = _step()
    captured_argv, _ = _patch_popen(monkeypatch, _FAKE_MARIADB)
    manager = _database_manager()

    with step._held_global_db_read_lock(manager):
        pass

    argv = captured_argv[0]
    assert argv[:4] == manager.docker_client.compose.docker_compose_cmd
    assert argv[-12:] == [
        "exec",
        "-T",
        "global-db",
        "/usr/bin/mariadb",
        "-u",
        "root",
        "-psecret",
        "-h",
        "global-db",
        "-P",
        "3306",
        "--unbuffered",
    ]


def test_the_copy_runs_only_after_the_lock_is_confirmed_acquired(monkeypatch):
    step = _step()
    _patch_popen(monkeypatch, _FAKE_MARIADB)
    manager = _database_manager()
    events = []

    with step._held_global_db_read_lock(manager):
        events.append("copy")

    assert events == ["copy"]


def test_the_lock_is_released_even_when_the_copy_raises(monkeypatch):
    step = _step()
    _, processes = _patch_popen(monkeypatch, _FAKE_MARIADB)
    manager = _database_manager()

    with pytest.raises(RuntimeError, match="boom"):
        with step._held_global_db_read_lock(manager):
            raise RuntimeError("boom")

    # UNLOCK TABLES + closing stdin is what lets the fake client's `for line in sys.stdin`
    # loop break and exit; if the release never ran it would still be blocked on stdin.
    assert processes[0].wait(timeout=5) == 0


def test_a_lock_that_never_acquires_refuses_the_copy_without_running_it(monkeypatch):
    step = _step()
    monkeypatch.setattr(migrate_mod, "GLOBAL_DB_READ_LOCK_ACQUIRE_TIMEOUT_SECONDS", 0.3)
    _patch_popen(monkeypatch, _FAKE_MARIADB_NEVER_ACQUIRES)
    manager = _database_manager()

    with pytest.raises(FrappeManagerException, match="Could not take FLUSH TABLES WITH READ LOCK"):
        with step._held_global_db_read_lock(manager):
            raise AssertionError("must not run: the lock was never confirmed acquired")


def test_a_lock_session_that_exits_immediately_refuses_the_copy(monkeypatch):
    step = _step()
    monkeypatch.setattr(migrate_mod, "GLOBAL_DB_READ_LOCK_ACQUIRE_TIMEOUT_SECONDS", 5)
    _patch_popen(monkeypatch, _FAKE_MARIADB_DIES_IMMEDIATELY)
    manager = _database_manager()

    with pytest.raises(FrappeManagerException, match="Could not take FLUSH TABLES WITH READ LOCK"):
        with step._held_global_db_read_lock(manager):
            raise AssertionError("must not run: the client exited before confirming")


def test_no_lock_is_attempted_when_the_engine_container_is_not_running(monkeypatch):
    step = _step()
    popen = MagicMock()
    monkeypatch.setattr(migrate_mod.subprocess, "Popen", popen)
    manager = _database_manager(running=False)
    events = []

    with step._held_global_db_read_lock(manager):
        events.append("copy")

    assert events == ["copy"]
    popen.assert_not_called()


# ------------------------------------------------- both copy gates hold it the same way


def test_copy_datadir_with_disk_gate_holds_the_lock_across_the_copy_and_the_snapshot(tmp_path, monkeypatch):
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    events = []

    @contextlib.contextmanager
    def fake_lock(_manager):
        events.append("lock")
        yield
        events.append("unlock")

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(
        step, "_choose_disk_tier", lambda _d, _s: {"tier": "copy", "total_bytes": 10, "reflink": False}
    )
    monkeypatch.setattr(step, "_run_with_disk_watch", lambda *a, **k: events.append("copy"))
    monkeypatch.setattr(step, "_verify_datadir_copy", lambda *a, **k: events.append("verify"))
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: events.append("snapshot") or {"databases": []})

    manager = MagicMock()
    result = step._copy_datadir_with_disk_gate(datadir, manager)

    assert events == ["lock", "copy", "snapshot", "unlock", "verify"]
    assert result["tier"] == "copy"
    assert step._pre_upgrade_record == {"databases": []}


def test_copy_volume_with_disk_gate_holds_the_lock_across_the_copy_and_the_snapshot(tmp_path, monkeypatch):
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.migration_timestamp = "20260101010101"
    events = []

    @contextlib.contextmanager
    def fake_lock(_manager):
        events.append("lock")
        yield
        events.append("unlock")

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(step, "_choose_volume_disk_tier", lambda _v, _s: {"tier": "copy", "total_bytes": 10})
    monkeypatch.setattr(step, "_run_container_with_disk_watch", lambda **k: events.append("copy"))
    monkeypatch.setattr(step, "_volume_total_bytes", lambda _v: 10)
    monkeypatch.setattr(step, "_verify_volume_copy", lambda *a, **k: events.append("verify"))
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: events.append("snapshot") or {"databases": []})

    manager = MagicMock()
    result = step._copy_volume_with_disk_gate("fm-mariadb-data", manager)

    assert events == ["lock", "copy", "snapshot", "unlock", "verify"]
    assert result["tier"] == "copy"
    assert step._pre_upgrade_record == {"databases": []}


def test_a_datadir_that_grows_between_the_tier_decision_and_the_lock_still_verifies(tmp_path, monkeypatch):
    """`decision["total_bytes"]` is read before the lock; a write landing in the gap (simulated
    here as the moment the fake lock itself takes hold, mirroring the real FLUSH TABLES race)
    must not make a correct copy look short against that now-stale figure.
    """
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "a").write_bytes(b"x" * 100)

    @contextlib.contextmanager
    def fake_lock(_manager):
        (datadir / "b").write_bytes(b"y" * 50)  # lands after the gate measured, before the copy
        yield

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(
        step, "_choose_disk_tier", lambda _d, _s: {"tier": "copy", "total_bytes": 100, "reflink": False}
    )

    def fake_copy(cmd, _watch_path):
        shutil.copytree(datadir, Path(cmd[-1]), dirs_exist_ok=True)

    monkeypatch.setattr(step, "_run_with_disk_watch", fake_copy)
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: {"databases": []})

    manager = MagicMock()
    result = step._copy_datadir_with_disk_gate(datadir, manager)  # must not raise

    assert result["tier"] == "copy"
    assert result["total_bytes"] == 100  # the stale gate-time figure still decided the tier


def test_a_genuinely_short_datadir_copy_still_fails(tmp_path, monkeypatch):
    """No growth here: re-measuring fresh is not a loophole that waves a real short copy
    through just because it stopped trusting the stale gate-time number.
    """
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    datadir = tmp_path / "mariadb" / "data"
    datadir.mkdir(parents=True)
    (datadir / "a").write_bytes(b"x" * 100)

    @contextlib.contextmanager
    def fake_lock(_manager):
        yield

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(
        step, "_choose_disk_tier", lambda _d, _s: {"tier": "copy", "total_bytes": 100, "reflink": False}
    )

    def fake_copy(cmd, _watch_path):
        Path(cmd[-1]).mkdir(parents=True, exist_ok=True)  # copies nothing: a genuinely short copy

    monkeypatch.setattr(step, "_run_with_disk_watch", fake_copy)
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: {"databases": []})

    manager = MagicMock()
    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._copy_datadir_with_disk_gate(datadir, manager)


def test_a_volume_that_grows_between_the_tier_decision_and_the_lock_still_verifies(tmp_path, monkeypatch):
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.migration_timestamp = "20260101010101"

    @contextlib.contextmanager
    def fake_lock(_manager):
        yield

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(step, "_choose_volume_disk_tier", lambda _v, _s: {"tier": "copy", "total_bytes": 100})
    monkeypatch.setattr(step, "_run_container_with_disk_watch", lambda **k: None)
    # Both the source re-measurement and `_verify_volume_copy`'s own destination read go
    # through this same name; one fixed value for both stands in for "the copy actually
    # matches the grown source", regardless of which volume name asks.
    monkeypatch.setattr(MigrationV100, "_volume_total_bytes", staticmethod(lambda _v: 150))
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: {"databases": []})

    manager = MagicMock()
    result = step._copy_volume_with_disk_gate("fm-mariadb-data", manager)  # must not raise

    assert result["tier"] == "copy"
    assert result["total_bytes"] == 100  # the stale gate-time figure still decided the tier


def test_a_genuinely_short_volume_copy_still_fails(tmp_path, monkeypatch):
    step = _step()
    step.backup_manager = MagicMock()
    step.backup_manager.backup_dir = tmp_path / "backups"
    step.backup_manager.migration_timestamp = "20260101010101"
    backup_volume = "fm-mariadb-data-pre-upgrade-20260101010101"

    @contextlib.contextmanager
    def fake_lock(_manager):
        yield

    def total_bytes_for(volume_name):
        return 100 if volume_name == backup_volume else 150  # the destination is genuinely short

    monkeypatch.setattr(step, "_held_global_db_read_lock", fake_lock)
    monkeypatch.setattr(step, "_choose_volume_disk_tier", lambda _v, _s: {"tier": "copy", "total_bytes": 100})
    monkeypatch.setattr(step, "_run_container_with_disk_watch", lambda **k: None)
    monkeypatch.setattr(MigrationV100, "_volume_total_bytes", staticmethod(total_bytes_for))
    monkeypatch.setattr(step, "_engine_state_snapshot", lambda _m: {"databases": []})

    manager = MagicMock()
    with pytest.raises(FrappeManagerException, match="does not match its source"):
        step._copy_volume_with_disk_gate("fm-mariadb-data", manager)
