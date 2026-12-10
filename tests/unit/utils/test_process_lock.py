"""The host/bench locks: fm processes stop being blind to each other.

flock contention is between PROCESSES: two grips inside one process never contend, so an
in-process "second holder" would make every test below pass vacuously. The conflicting
holder is therefore a real subprocess running plain fcntl (no fm import, so it starts in
milliseconds), held open until the test releases it.

Defended decisions:
* shared+shared coexist (daily life unchanged); exclusive is alone in both directions
* a refusal names the holder written into the lock file
* the bench decorator locks the bench acted on, no-ops with no bench (standalone bake),
  and bench A's lock never touches bench B
* the executor takes the exclusive host grip and RELEASES it on completion, because the
  command that triggered an inline gate migration takes its own shared grip afterwards
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
import typer

from frappe_manager.utils import process_lock
from frappe_manager.utils.process_lock import acquire, bench_lock, read_holder

_HOLDER_CODE = """
import fcntl, sys
handle = open(sys.argv[1], "a")
flags = fcntl.LOCK_EX if sys.argv[2] == "exclusive" else fcntl.LOCK_SH
fcntl.flock(handle, flags)
print("held", flush=True)
sys.stdin.readline()
"""


class _Holder:
    """A real second process gripping ``path`` until released."""

    def __init__(self, path: Path, exclusive: bool):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER_CODE, str(path), "exclusive" if exclusive else "shared"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "held"

    def release(self):
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        self.proc.wait(timeout=10)


@pytest.fixture
def lock_path(tmp_path):
    path = tmp_path / "migration.lock"
    path.touch()
    return path


class TestGripSemantics:
    def test_shared_grips_coexist(self, lock_path):
        holder = _Holder(lock_path, exclusive=False)
        try:
            handle = acquire(lock_path, exclusive=False)
            assert handle is not None
            handle.close()
        finally:
            holder.release()

    def test_exclusive_is_refused_while_a_shared_grip_exists(self, lock_path):
        holder = _Holder(lock_path, exclusive=False)
        try:
            assert acquire(lock_path, exclusive=True) is None
        finally:
            holder.release()

    def test_everything_is_refused_while_an_exclusive_grip_exists(self, lock_path):
        holder = _Holder(lock_path, exclusive=True)
        try:
            assert acquire(lock_path, exclusive=False) is None
            assert acquire(lock_path, exclusive=True) is None
        finally:
            holder.release()

    def test_a_released_grip_frees_the_lock_instantly(self, lock_path):
        holder = _Holder(lock_path, exclusive=True)
        holder.release()
        handle = acquire(lock_path, exclusive=True)
        assert handle is not None
        handle.close()

    def test_the_holder_is_recorded_and_readable(self, lock_path):
        handle = acquire(lock_path, exclusive=True, holder="migration")
        assert handle is not None
        assert read_holder(lock_path).startswith("migration (pid ")
        handle.close()

    def test_the_grip_fd_is_not_inheritable(self, lock_path):
        """A child an fmx process execs or forks must never be able to keep this grip held
        past the parent's own death -- see the module docstring."""
        handle = acquire(lock_path, exclusive=True)
        assert handle is not None
        assert os.get_inheritable(handle.fileno()) is False
        handle.close()

    def test_a_sigkilled_holder_frees_the_lock_too(self, lock_path):
        """Not just a cooperative release (test_a_released_grip_frees_the_lock_instantly):
        the kernel drops the flock on SIGKILL precisely because nothing inherited its fd."""
        holder = _Holder(lock_path, exclusive=True)
        holder.proc.kill()
        holder.proc.wait(timeout=10)
        handle = acquire(lock_path, exclusive=True)
        assert handle is not None
        handle.close()


class TestBenchLockDecorator:
    def _decorated(self, calls, **deco_kwargs):
        @bench_lock(**deco_kwargs)
        def command(ctx, benchname=None, address=None):
            calls.append(benchname or address)
            return "ran"

        return command

    def test_the_command_runs_and_the_grip_is_released_afterwards(self, tmp_path):
        calls = []
        command = self._decorated(calls, operation="switch")

        assert command(MagicMock(), benchname="shop") == "ran"

        assert calls == ["shop"]
        # released: an exclusive grip on the same bench succeeds immediately
        handle = acquire(process_lock.bench_lock_path("shop"), exclusive=True)
        assert handle is not None
        handle.close()

    def test_a_busy_bench_is_refused_naming_the_holder(self, tmp_path):
        holder = _Holder(process_lock.bench_lock_path("shop"), exclusive=True)
        process_lock.bench_lock_path("shop").write_text("bake (pid 4242)")
        calls = []
        command = self._decorated(calls, operation="switch")

        try:
            with pytest.raises(typer.Exit):
                command(MagicMock(), benchname="shop")
        finally:
            holder.release()

        assert calls == []

    def test_bench_a_never_fences_bench_b(self, tmp_path):
        holder = _Holder(process_lock.bench_lock_path("a.localhost"), exclusive=True)
        calls = []
        command = self._decorated(calls, operation="restart")

        try:
            assert command(MagicMock(), benchname="b.localhost") == "ran"
        finally:
            holder.release()

    def test_no_bench_means_no_bench_lock(self, tmp_path):
        """A standalone bake acts on no bench; there is nothing to lock and nothing that
        could refuse it."""
        calls = []
        command = self._decorated(calls, shared=True, operation="bake")

        assert command(MagicMock(), benchname=None) == "ran"

    def test_a_shared_holder_does_not_fence_another_shared_holder(self, tmp_path):
        """Two bakes on one bench may overlap; only mutators are alone."""
        holder = _Holder(process_lock.bench_lock_path("shop"), exclusive=False)
        calls = []
        command = self._decorated(calls, shared=True, operation="bake")

        try:
            assert command(MagicMock(), benchname="shop") == "ran"
        finally:
            holder.release()


class TestBusyReason:
    """A refusal names what it actually knows (see the module docstring): a live holder gets
    told to wait, a holder whose recorded pid is gone gets told that name may be stale,
    naming the lock file -- never a claim that clearing it is automatic or safe."""

    def test_names_a_live_holder_and_the_wait_advice(self, lock_path):
        lock_path.write_text(f"switch (pid {os.getpid()})\nepoch={time.time()}\n")
        reason = process_lock.busy_reason(lock_path, default="x", alive_suffix="is running. Let it finish, then re-run.")
        assert reason == f"switch (pid {os.getpid()}) is running. Let it finish, then re-run."

    def test_names_a_dead_holder_and_the_lock_file_instead_of_wait_advice(self, lock_path):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=10)
        lock_path.write_text(f"switch (pid {dead.pid})\nepoch={time.time()}\n")

        reason = process_lock.busy_reason(lock_path, default="x", alive_suffix="is running. Let it finish, then re-run.")

        assert f"switch (pid {dead.pid})" in reason
        assert "is recorded as the holder, but that process is not running" in reason
        assert str(lock_path) in reason
        assert "Let it finish" not in reason

    def test_a_holder_with_no_recorded_pid_is_never_called_dead(self, lock_path):
        """An older or hand-written lock file (no epoch, no parseable pid) cannot be checked
        at all -- treated as alive rather than guessed at."""
        lock_path.write_text("another fmx operation")
        reason = process_lock.busy_reason(lock_path, default="x", alive_suffix="is running. Let it finish, then re-run.")
        assert reason == "another fmx operation is running. Let it finish, then re-run."


class TestPidIsDead:
    """A pid alone is not proof of identity on a long-lived host; the epoch recorded
    alongside it is what tells a reused pid apart from the same long-running process."""

    def test_a_live_pid_claimed_before_it_started_is_a_different_process(self):
        import psutil

        my_create_time = psutil.Process(os.getpid()).create_time()
        assert process_lock._pid_is_dead(os.getpid(), my_create_time - 1000) is True

    def test_a_live_pid_claimed_after_it_started_is_the_same_process(self):
        import psutil

        my_create_time = psutil.Process(os.getpid()).create_time()
        assert process_lock._pid_is_dead(os.getpid(), my_create_time + 1) is False

    def test_a_gone_pid_is_dead_regardless_of_epoch(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait(timeout=10)
        assert process_lock._pid_is_dead(dead.pid, None) is True


class TestAcquireWithWait:
    """The SERVICES tier's only caller of `acquire_with_wait`: bounded polling, not a
    blocking `flock()` -- a holder that never releases is still refused, just later."""

    def test_returns_immediately_when_uncontended(self, lock_path):
        start = time.monotonic()
        handle = process_lock.acquire_with_wait(lock_path, exclusive=True, holder="migration", timeout=5.0)
        elapsed = time.monotonic() - start
        assert handle is not None
        assert elapsed < 1.0
        handle.close()

    def test_gives_up_after_the_timeout_while_the_holder_stays(self, lock_path):
        holder = _Holder(lock_path, exclusive=True)
        try:
            start = time.monotonic()
            handle = process_lock.acquire_with_wait(
                lock_path, exclusive=True, holder="migration", timeout=0.3, poll_interval=0.05
            )
            elapsed = time.monotonic() - start
        finally:
            holder.release()
        assert handle is None
        assert elapsed >= 0.3

    def test_succeeds_once_the_holder_releases_within_the_window(self, lock_path):
        holder = _Holder(lock_path, exclusive=True)
        timer = threading.Timer(0.1, holder.release)
        timer.start()
        try:
            handle = process_lock.acquire_with_wait(
                lock_path, exclusive=True, holder="migration", timeout=2.0, poll_interval=0.05
            )
        finally:
            timer.join()
        assert handle is not None
        handle.close()


class TestExecutorHostGrip:
    """Which host grip `MigrationExecutor.execute` takes depends on the TIER: the services
    tier rewrites shared state and takes the host lock EXCLUSIVE (waiting briefly, see
    TestAcquireWithWait); the bench tier only ever touches its own targets and is covered
    separately in TestExecutorBenchGrip."""

    @pytest.fixture
    def mock_fm_config(self):
        return MagicMock()

    def _executor(self, mock_fm_config, mock_output, *, migrate_global_services=True, target_benches=None):
        from frappe_manager.migration_manager.migration_executor import MigrationExecutor
        from frappe_manager.migration_manager.version import Version

        mock_fm_config.version = Version("0.19.0")
        with (
            patch("frappe_manager.migration_manager.migration_executor.get_current_fm_version", return_value="0.19.0"),
            patch("frappe_manager.migration_manager.migration_executor.get_logger"),
        ):
            return MigrationExecutor(
                mock_fm_config,
                output_handler=mock_output,
                migrate_global_services=migrate_global_services,
                target_benches=target_benches,
            )

    def test_a_busy_host_refuses_the_services_migration_after_waiting(self, mock_fm_config):
        output = Mock()
        executor = self._executor(mock_fm_config, output)
        holder = _Holder(process_lock.migration_lock_path(), exclusive=False)
        process_lock.migration_lock_path().write_text("bake (pid 7)")

        try:
            with (
                patch.object(executor, "_execute") as run,
                # Real _HOST_LOCK_WAIT_SECONDS would make this test wait 5s for a holder
                # that this test never releases; the bound itself is covered directly by
                # TestAcquireWithWait above.
                patch("frappe_manager.migration_manager.migration_executor._HOST_LOCK_WAIT_SECONDS", 0.05),
            ):
                assert executor.execute() is False
        finally:
            holder.release()

        run.assert_not_called()
        assert "bake (pid 7)" in output.display_error.call_args.args[0]

    def test_the_exclusive_grip_is_released_after_the_run(self, mock_fm_config):
        """The command behind an inline gate migration takes its own SHARED grip next; a
        grip that rode to process exit would refuse the very command that migrated."""
        executor = self._executor(mock_fm_config, Mock())

        with patch.object(executor, "_execute", return_value=True):
            assert executor.execute() is True

        handle = acquire(process_lock.migration_lock_path(), exclusive=True)
        assert handle is not None
        handle.close()

    def test_services_tier_still_excludes_every_ordinary_command(self, mock_fm_config):
        """Unlike the bench tier (TestExecutorBenchGrip), the services tier's exclusive grip
        refuses an ordinary command's own SHARED acquire for the run's whole duration."""
        executor = self._executor(mock_fm_config, Mock())

        def _mid_run():
            assert process_lock.acquire(process_lock.migration_lock_path(), exclusive=False, holder="shell") is None
            return True

        with patch.object(executor, "_execute", side_effect=_mid_run):
            assert executor.execute() is True


class TestServiceLockScope:
    """The third lock tier: BLOCKING instead of refusing, because two concurrent `fm create`
    runs starting fm's OWN mariadb want the SAME outcome, not a sentence naming who is busy
    -- the fix for a shared-service start race (two hosts' `docker compose up mariadb` landing
    at once and one losing with a bare container-name conflict)."""

    def test_a_blocking_acquire_waits_for_the_holder_then_succeeds(self, tmp_path):
        path = tmp_path / "service-mariadb.lock"
        holder = _Holder(path, exclusive=True)
        released_at = []

        def release_soon():
            time.sleep(0.3)
            released_at.append(time.monotonic())
            holder.release()

        thread = threading.Thread(target=release_soon)
        started_at = time.monotonic()
        thread.start()

        handle = acquire(path, exclusive=True, blocking=True)
        acquired_at = time.monotonic()
        thread.join(timeout=10)

        assert handle is not None
        handle.close()
        # Proves it WAITED rather than returning None instantly like the non-blocking default.
        assert acquired_at - started_at >= 0.25
        assert released_at and acquired_at >= released_at[0]

    def test_two_starts_of_the_same_service_queue_instead_of_both_proceeding_at_once(self, tmp_path, monkeypatch):
        """The actual shape of the bug: two `fm create` processes both reconciling mariadb at
        once. `service_lock_scope` must let only one run its critical section at a time."""
        monkeypatch.setattr(process_lock, "LOCKS_DIR", tmp_path)
        order = []

        def first():
            with process_lock.service_lock_scope("mariadb"):
                order.append("first-in")
                time.sleep(0.2)
                order.append("first-out")

        def second():
            time.sleep(0.05)  # starts after `first` has the grip
            with process_lock.service_lock_scope("mariadb"):
                order.append("second-in")

        t1 = threading.Thread(target=first)
        t2 = threading.Thread(target=second)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        # The loser's "in" never lands between the winner's "in" and "out".
        assert order == ["first-in", "first-out", "second-in"]

    def test_a_failed_grip_is_reported_rather_than_silently_skipped(self, tmp_path, monkeypatch):
        """A blocking acquire returning None means a real filesystem problem, not contention
        (contention waits); the scope must not pretend the lock was taken."""
        monkeypatch.setattr(process_lock, "acquire", lambda *a, **k: None)

        with pytest.raises(RuntimeError):
            with process_lock.service_lock_scope("mariadb"):
                pass


class TestExecutorBenchGrip:
    """The bench tier takes the host lock SHARED (an ordinary command's own grip) plus each
    target bench's own lock EXCLUSIVE, so a bench migration never fences an unrelated bench
    or an unrelated command -- only the SAME bench, and only for mutators of it."""

    @pytest.fixture
    def mock_fm_config(self):
        from frappe_manager.migration_manager.version import Version

        config = MagicMock()
        config.get_system_migration_version.return_value = Version("0.19.0")
        return config

    def _executor(self, mock_fm_config, mock_output, *, target_benches):
        from frappe_manager.migration_manager.migration_executor import MigrationExecutor

        with (
            patch("frappe_manager.migration_manager.migration_executor.get_current_fm_version", return_value="0.19.0"),
            patch("frappe_manager.migration_manager.migration_executor.get_logger"),
        ):
            return MigrationExecutor(mock_fm_config, output_handler=mock_output, target_benches=target_benches)

    def test_an_ordinary_command_is_not_refused_while_a_bench_migrates(self, mock_fm_config):
        executor = self._executor(mock_fm_config, Mock(), target_benches=["shop"])

        def _mid_run():
            ordinary = process_lock.acquire(process_lock.migration_lock_path(), exclusive=False, holder="shell")
            assert ordinary is not None
            ordinary.close()
            return True

        with patch.object(executor, "_execute", side_effect=_mid_run):
            assert executor.execute() is True

    def test_two_bench_migrations_of_different_benches_both_proceed(self, mock_fm_config):
        executor = self._executor(mock_fm_config, Mock(), target_benches=["a.localhost"])

        def _mid_run():
            other = process_lock.acquire(process_lock.bench_lock_path("b.localhost"), exclusive=True, holder="migration")
            assert other is not None
            other.close()
            return True

        with patch.object(executor, "_execute", side_effect=_mid_run):
            assert executor.execute() is True
        assert executor.locked_out_benches == {}

    def test_two_bench_migrations_of_the_same_bench_do_not_both_proceed(self, mock_fm_config):
        executor_a = self._executor(mock_fm_config, Mock(), target_benches=["shop"])
        executor_b = self._executor(mock_fm_config, Mock(), target_benches=["shop"])

        def _mid_run():
            # Real `execute()`/`_execute()` on B, not a mock: proves B's run is a genuine
            # no-op (nothing discovered or touched), not just an assertion about the lock.
            with patch(
                "frappe_manager.migration_manager.migration_validator.MigrationBenches"
            ) as benches_cls:
                benches_cls.return_value.get_all_benches.return_value = {}
                assert executor_b.execute() is True
            assert "shop" in executor_b.locked_out_benches
            assert executor_b.migrations == []
            return True

        with patch.object(executor_a, "_execute", side_effect=_mid_run):
            assert executor_a.execute() is True
        assert executor_a.locked_out_benches == {}

    def test_a_busy_bench_is_dropped_from_the_run_not_the_whole_batch(self, mock_fm_config):
        """'migrate all' with one bench already busy still migrates every OTHER bench --
        refusing the batch would make one stuck bench hold the rest hostage."""
        output = Mock()
        executor = self._executor(mock_fm_config, output, target_benches=["a.localhost", "b.localhost"])
        holder = _Holder(process_lock.bench_lock_path("a.localhost"), exclusive=True)

        try:
            with patch.object(executor, "_execute", return_value=True) as run:
                assert executor.execute() is True
        finally:
            holder.release()

        run.assert_called_once()
        assert "a.localhost" in executor.locked_out_benches
        assert executor.target_benches == ["b.localhost"]
        assert "Bench a.localhost is busy" in output.display_error.call_args.args[0]

    def test_a_busy_services_migration_refuses_the_whole_bench_run(self, mock_fm_config):
        """The bench tier's SHARED host-lock acquire fails only while the host-wide
        exclusive grip is held -- i.e. a services migration, never an ordinary command."""
        output = Mock()
        executor = self._executor(mock_fm_config, output, target_benches=["shop"])
        holder = _Holder(process_lock.migration_lock_path(), exclusive=True)
        process_lock.migration_lock_path().write_text("services migrate (pid 9)")

        try:
            with patch.object(executor, "_execute") as run:
                assert executor.execute() is False
        finally:
            holder.release()

        run.assert_not_called()
        assert "services migrate (pid 9)" in output.display_error.call_args.args[0]
