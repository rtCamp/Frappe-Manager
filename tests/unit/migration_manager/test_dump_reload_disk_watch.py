"""The rollback ladder's deepest rung, `_restore_dump_into_server`: loading the whole-engine
dump into a fresh, empty datadir once the physical restore has already failed once. Below this
there is nothing but telling the operator to recover by hand, so a hang here is the worst hang
in the product (B129's captured 36-minute wedge under ENOSPC).

Two things this covers:

1. A pre-flight refusal when free space cannot fit what the dump will become once loaded --
   measured against the pre-upgrade datadir's OWN size when it exists, never the dump's much
   smaller compressed text size, which would pass and still wedge.
2. A disk floor hit DURING the load fails fast and kills the wedged engine instead of letting
   InnoDB retry a redo/undo write under ENOSPC forever, naming the half-loaded, inconsistent
   state this leaves behind rather than pretending nothing happened.

What a live ENOSPC run alone can prove: that InnoDB really does retry forever under ENOSPC
(rather than erroring), and that `docker kill` on the container actually unwedges it -- neither
is reproducible without a real disk filling up under a real engine.
"""

import gzip
import threading
from unittest.mock import MagicMock

import pytest

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import (
    DISK_SAFETY_FLOOR_BYTES,
    DUMP_RELOAD_SIZE_FALLBACK_MULTIPLIER,
    MigrationV100,
)


def _dump(tmp_path, body=b"-- dump\n"):
    path = tmp_path / "global-db-all-databases.sql.gz"
    with gzip.open(path, "wb") as fh:
        fh.write(body)
    return path


def _step():
    step = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    step.services_manager = MagicMock()
    return step


def test_refuses_to_start_against_the_measured_pre_upgrade_datadir_size(tmp_path, monkeypatch):
    """The dump's own text is tiny; the datadir it rebuilds is not. Comparing against the dump
    size alone would pass this and still wedge the way the captured hang did -- the refusal must
    use the measured pre-upgrade datadir size instead.
    """
    step = _step()
    dump = _dump(tmp_path)
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    tiny_free = 10 * 1024 * 1024  # 10 MiB
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=tiny_free))
    manager = MagicMock()

    measured_datadir_bytes = 40 * 1024**3  # 40 GiB, far larger than the dump's own few bytes

    with pytest.raises(FrappeManagerException) as excinfo:
        step._restore_dump_into_server(
            manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=measured_datadir_bytes
        )

    message = str(excinfo.value)
    assert "40.5 GB" in message  # names the basis: measured datadir size + the safety floor
    assert "10.0 MB" in message  # and what is actually free
    manager.db_run_query.assert_not_called()
    step.services_manager.compose.cp.assert_not_called()


def test_refuses_using_a_multiple_of_the_dump_size_with_no_datadir_measurement(tmp_path, monkeypatch):
    """`--skip-db-backup` can skip the datadir/volume copy while a dump still exists from an
    earlier run; with no direct measurement to go on, the refusal falls back to a multiple of
    the dump's own size rather than comparing 1:1 against it.
    """
    step = _step()
    dump = _dump(tmp_path, body=b"x" * 1024)
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    dump_bytes = dump.stat().st_size
    # Free space fits the dump's own size twice over, but not `DUMP_RELOAD_SIZE_FALLBACK_MULTIPLIER`
    # times it plus the safety floor -- the refusal must use the multiplier, not the bare size.
    free_bytes = dump_bytes * 2
    assert free_bytes < DISK_SAFETY_FLOOR_BYTES + dump_bytes * DUMP_RELOAD_SIZE_FALLBACK_MULTIPLIER
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=free_bytes))
    manager = MagicMock()

    with pytest.raises(FrappeManagerException):
        step._restore_dump_into_server(manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=None)

    manager.db_run_query.assert_not_called()


def test_volume_case_watches_the_live_container_not_the_host_dump_directory(tmp_path, monkeypatch):
    """A named volume (macOS, or a legacy Linux install) lives inside the Docker Desktop VM, not
    on a host path `shutil.disk_usage` can read -- watching the dump's own host directory here
    would be worse than no watch at all, since it would look protected while watching nothing
    the engine actually writes to.
    """

    def _must_not_stat_host_path(_path):
        raise AssertionError("the volume case must not fall back to a host disk_usage() call")

    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", _must_not_stat_host_path)

    step = _step()
    dump = _dump(tmp_path)
    manager = MagicMock()
    manager.docker_client.compose.exec.return_value.stdout = [
        "Filesystem     1K-blocks     Used Available Use% Mounted on",
        "overlay         83066576 42051224  36739928  54% /var/lib/mysql",
    ]

    step._restore_dump_into_server(manager, dump, volume="fm-mariadb-data", pre_upgrade_datadir_bytes=0)

    manager.docker_client.compose.exec.assert_called_with(
        manager.run_on_compose_service,
        command="df -Pk /var/lib/mysql",
        stream=False,
        expected_failure=True,
        exec_timeout=migrate_mod.LIVE_ENGINE_FREE_BYTES_PROBE_EXEC_TIMEOUT_SECONDS,
    )
    assert manager.db_run_query.call_count == 2  # the `source` load, then FLUSH PRIVILEGES


def test_mid_load_disk_floor_breach_kills_the_engine_and_fails_fast(monkeypatch):
    """The measured failure: InnoDB retries a redo/undo write under ENOSPC forever instead of
    erroring, so both the client and the server sit idle -- killing only the local client
    subprocess would leave the server wedged exactly like the captured 36-minute hang. The
    container itself has to die, and the operator has to be told the fresh datadir is now
    half-loaded, not the empty one the rung started from.
    """
    step = _step()
    manager = MagicMock()
    allow_query_to_unblock = threading.Event()

    def blocking_query(*_args, **_kwargs):
        # Stands in for the client sitting in poll_schedule_timeout alongside a wedged server:
        # it does not return until the watcher has killed the container.
        assert allow_query_to_unblock.wait(timeout=5), "the watcher never killed the container"
        raise migrate_mod.DockerException(["docker", "compose", "exec"], MagicMock(exit_code=137))

    manager.db_run_query.side_effect = blocking_query

    kill_calls = []

    def fake_run_command(cmd, **kwargs):
        kill_calls.append(cmd)
        allow_query_to_unblock.set()
        return None

    monkeypatch.setattr(migrate_mod, "run_command_with_exit_code", fake_run_command)

    with pytest.raises(FrappeManagerException) as excinfo:
        step._run_query_with_disk_watch(
            manager,
            "source /tmp/dump.sql",
            watch_free_bytes=lambda: DISK_SAFETY_FLOOR_BYTES - 1,
            container_name="fm_global-db",
        )

    assert kill_calls == [["docker", "kill", "fm_global-db"]]
    message = str(excinfo.value)
    assert "safety floor" in message
    assert "PARTIALLY LOADED" in message
    assert "do not start the engine against it as-is" in message


def test_a_successful_dump_load_flushes_privileges_so_the_restored_server_can_authenticate(tmp_path, monkeypatch):
    """MariaDB reads grant tables into memory only at startup or on FLUSH PRIVILEGES. The
    datadir/volume rungs above this one restart the engine after restoring, which reloads grants
    for free -- this rung is the one case that sources a dump into a server ALREADY running, so
    nothing else makes it reread what the dump just restored to disk. Pinned against the real
    command string, not a mock's echo: without this, every site's connect fails Access denied
    against an otherwise-healthy engine (measured: case M10, 500 for 240s, never recovering).
    """
    step = _step()
    dump = _dump(tmp_path)
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=10 * 1024**3))
    manager = MagicMock()

    step._restore_dump_into_server(manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=0)

    calls = manager.db_run_query.call_args_list
    assert len(calls) == 2
    assert "source " in calls[0].args[0]
    assert calls[1].args[0] == "'FLUSH PRIVILEGES;'"


def test_a_failed_dump_load_never_reaches_the_flush(tmp_path, monkeypatch):
    """A `source` that fails leaves the fresh datadir in an unknown state -- flushing privileges
    against it would claim a success that never happened."""
    step = _step()
    dump = _dump(tmp_path)
    datadir = tmp_path / "datadir"
    datadir.mkdir()
    monkeypatch.setattr(migrate_mod.shutil, "disk_usage", lambda _p: MagicMock(free=10 * 1024**3))
    manager = MagicMock()
    manager.db_run_query.side_effect = migrate_mod.DockerException(["docker", "compose", "exec"], MagicMock(exit_code=1))

    with pytest.raises(migrate_mod.DockerException):
        step._restore_dump_into_server(manager, dump, datadir=datadir, pre_upgrade_datadir_bytes=0)

    manager.db_run_query.assert_called_once()  # the failed `source` attempt, no flush after it

