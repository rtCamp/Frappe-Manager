"""Unit tests for `frappe_manager.utils.subprocess.stream_command_output`.

Contract defended here:

* Every stdout/stderr line the reader threads queue is yielded, in arrival
  order, and the ("exit_code", ...) item is always yielded last with the child's
  real exit status.
* The drain loop is BOUNDED. A reader thread can wedge permanently (observed in
  production: blocked inside logging's flush while the rotating file handler
  gzips a rotated log under its lock), so its `finally: queue.put(None)` never
  runs. The old `iter(q.get, None)` drain had no timeout and froze fm forever.
  After the child has exited, the drain must give up on missing sentinels within
  DRAIN_GRACE_PERIOD_AFTER_EXIT, warn, and still yield the exit code.
* The bound must NOT be a wall-clock cap on the command: while the child is
  still running (`process.poll() is None`) an arbitrarily quiet command keeps
  waiting. `fm create` is silent for minutes and must not be cut short.
* An opt-in `timeout` kills a child still running past its deadline (SIGKILL): a
  probe racing a crash-looping container otherwise hangs the CALLER forever, not
  just the drain loop -- measured live, over 480s against a corrupted datadir
  restore. `timeout=None` (the default) must leave every assertion above
  unchanged -- no caller that never asked for a bound may get one.

The bounded-drain tests drive the generator with a fake Popen/Queue/Thread trio
plus a fake monotonic clock, so they exercise the real production constants
without spending real time and without launching a real subprocess. The
`timeout` kill itself additionally gets ONE real-subprocess test: a fake
`process.kill()` proves the deadline check fires, not that SIGKILL actually
reaches and stops a real wedged child.
"""

from queue import Empty
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.utils import subprocess as subprocess_utils

# Script marker: this q.get() call should raise Empty (and burn its timeout).
EMPTY = object()


class FakeClock:
    """Monotonic clock stand-in advanced explicitly by the fake queue."""

    def __init__(self, start: float = 1000.0):
        self.start = start
        self.now = start

    def __call__(self) -> float:
        return self.now

    @property
    def elapsed(self) -> float:
        return self.now - self.start


class FakeQueue:
    """Queue stand-in replaying a scripted sequence of gets."""

    def __init__(self, script, clock: FakeClock):
        self._script = list(script)
        self._clock = clock
        self.empty_waits = 0

    def get(self, timeout=None):
        if not self._script:
            raise AssertionError("drain loop consumed the whole script and is still asking for more")
        item = self._script.pop(0)
        if item is EMPTY:
            self.empty_waits += 1
            self._clock.now += timeout
            raise Empty
        return item


class FakeProcess:
    """Popen stand-in: alive for the first `alive_polls` poll() calls."""

    def __init__(self, returncode: int = 0, alive_polls: int = 0):
        self.stdout = MagicMock(name="stdout")
        self.stderr = MagicMock(name="stderr")
        self.returncode = returncode
        self.alive_polls = alive_polls
        self.polls = 0
        self.waited = False
        self.kill_calls = 0

    def poll(self):
        self.polls += 1
        if self.polls <= self.alive_polls:
            return None
        return self.returncode

    def kill(self):
        self.kill_calls += 1

    def wait(self):
        self.waited = True
        return self.returncode


def drive(script, *, returncode: int = 0, alive_polls: int = 0, timeout: float | None = None, on_timeout=None):
    """Run stream_command_output against the scripted fake queue.

    Returns (yielded_items, process, fake_queue, clock, fake_logger).
    """
    clock = FakeClock()
    process = FakeProcess(returncode=returncode, alive_polls=alive_polls)
    queue = FakeQueue(script, clock)
    fake_logger = MagicMock(name="logger")

    with patch.multiple(
        subprocess_utils,
        Popen=MagicMock(return_value=process),
        Queue=MagicMock(return_value=queue),
        Thread=MagicMock(name="Thread"),
        monotonic=clock,
        logger=fake_logger,
    ):
        items = list(subprocess_utils.stream_command_output(["fake-cmd"], timeout=timeout, on_timeout=on_timeout))

    return items, process, queue, clock, fake_logger


@pytest.mark.unit
class TestStreamCommandOutputHappyPath:
    def test_yields_stdout_and_stderr_then_exit_code(self):
        items = list(subprocess_utils.stream_command_output(["/bin/sh", "-c", "echo out; echo err 1>&2"]))

        assert items[-1] == ("exit_code", b"0")
        assert ("stdout", b"out") in items
        assert ("stderr", b"err") in items
        assert len(items) == 3

    def test_command_with_no_output_yields_only_exit_code(self):
        items = list(subprocess_utils.stream_command_output(["/bin/sh", "-c", ":"]))

        assert items == [("exit_code", b"0")]

    def test_non_zero_exit_code_is_reported(self):
        items = list(subprocess_utils.stream_command_output(["/bin/sh", "-c", "echo bye; exit 7"]))

        assert items == [("stdout", b"bye"), ("exit_code", b"7")]

    def test_multiple_lines_are_yielded_in_arrival_order(self):
        # Fake queue => deterministic ordering, unlike two real reader threads.
        script = [
            ("stdout", b"one"),
            ("stderr", b"two"),
            ("stdout", b"three"),
            None,
            None,
        ]
        items, process, _queue, _clock, _logger = drive(script, returncode=0)

        assert items == [
            ("stdout", b"one"),
            ("stderr", b"two"),
            ("stdout", b"three"),
            ("exit_code", b"0"),
        ]
        assert process.waited

    def test_sentinels_are_not_yielded_as_output(self):
        items, _process, _queue, _clock, _logger = drive([None, ("stdout", b"tail"), None])

        assert items == [("stdout", b"tail"), ("exit_code", b"0")]


@pytest.mark.unit
class TestStreamCommandOutputWedgedReader:
    @pytest.mark.timeout(30)
    def test_wedged_reader_after_exit_still_yields_exit_code(self):
        """REGRESSION: one reader never posts its sentinel and the child exited.

        The old unbounded `iter(q.get, None)` drain blocked here forever.
        """
        # One sentinel arrives, the second never does; then the queue is silent
        # for far longer than the grace period.
        script = [("stdout", b"partial"), None] + [EMPTY] * 60
        items, process, queue, clock, fake_logger = drive(script, returncode=5)

        assert items == [("stdout", b"partial"), ("exit_code", b"5")]
        assert process.waited
        # Gave up only after the full grace period, not on the first Empty.
        assert clock.elapsed >= subprocess_utils.DRAIN_GRACE_PERIOD_AFTER_EXIT
        assert queue.empty_waits >= 2
        # And said why, naming the wedged reader thread.
        assert fake_logger.warning.call_count == 1
        message = fake_logger.warning.call_args.args[0]
        assert "wedged" in message

    @pytest.mark.timeout(30)
    def test_both_readers_wedged_still_yields_exit_code(self):
        items, process, _queue, _clock, fake_logger = drive([EMPTY] * 60, returncode=0)

        assert items == [("exit_code", b"0")]
        assert process.waited
        assert fake_logger.warning.call_count == 1


@pytest.mark.unit
class TestStreamCommandOutputQuietRunningChild:
    @pytest.mark.timeout(30)
    def test_quiet_but_running_child_is_not_cut_short(self):
        """A long-running silent command must never be abandoned.

        The child stays alive (poll() -> None) through 30 idle polls, i.e. well
        past DRAIN_GRACE_PERIOD_AFTER_EXIT of fake time, and only then produces
        its output. All of it must still be delivered.
        """
        idle_polls = 30
        script = [EMPTY] * idle_polls + [("stdout", b"late"), None, None]
        items, process, queue, clock, fake_logger = drive(script, returncode=0, alive_polls=idle_polls)

        assert items == [("stdout", b"late"), ("exit_code", b"0")]
        assert queue.empty_waits == idle_polls
        # Waited far longer than the post-exit grace period, because the child
        # was still running the whole time.
        assert clock.elapsed > subprocess_utils.DRAIN_GRACE_PERIOD_AFTER_EXIT
        assert process.waited
        fake_logger.warning.assert_not_called()

    @pytest.mark.timeout(30)
    def test_grace_period_only_starts_once_the_child_has_exited(self):
        # Alive for 5 idle polls, then exited; the sentinels arrive during the
        # grace window that follows, so nothing is dropped and nothing is warned.
        script = [EMPTY] * 5 + [EMPTY, ("stderr", b"flush"), None, None]
        items, _process, _queue, _clock, fake_logger = drive(script, returncode=1, alive_polls=5)

        assert items == [("stderr", b"flush"), ("exit_code", b"1")]
        fake_logger.warning.assert_not_called()


@pytest.mark.unit
class TestStreamCommandOutputGraceDeadlineBoundary:
    """Where exactly the post-exit grace period ends.

    The grace deadline is armed on the first idle poll after the child has exited and
    is then compared against the clock on every later idle poll. The boundary decides
    whether a reader that is merely slow (a big final flush) still gets its output
    delivered, or is declared wedged and truncated: ON the deadline the drain gives up
    and warns, so anything the reader posts from then on is lost. Poll interval and
    grace period are exact multiples, so the deadline really is landed on, never
    stepped over.
    """

    # First idle poll arms the deadline (clock + grace); this many polls later the
    # clock reads exactly the deadline.
    POLLS_TO_DEADLINE = int(subprocess_utils.DRAIN_GRACE_PERIOD_AFTER_EXIT / subprocess_utils.DRAIN_POLL_INTERVAL) + 1

    @pytest.mark.timeout(30)
    def test_output_posted_at_the_deadline_is_dropped(self):
        script = [EMPTY] * self.POLLS_TO_DEADLINE + [("stdout", b"too-late"), None, None]
        items, process, queue, clock, fake_logger = drive(script, returncode=0)

        # Gave up ON the deadline: the queued line is never reached.
        assert items == [("exit_code", b"0")]
        assert queue.empty_waits == self.POLLS_TO_DEADLINE
        assert clock.elapsed == pytest.approx(
            subprocess_utils.DRAIN_GRACE_PERIOD_AFTER_EXIT + subprocess_utils.DRAIN_POLL_INTERVAL
        )
        assert process.waited
        assert fake_logger.warning.call_count == 1
        assert "Trailing output may be missing" in fake_logger.warning.call_args.args[0]

    @pytest.mark.timeout(30)
    def test_output_posted_one_poll_before_the_deadline_is_still_delivered(self):
        script = [EMPTY] * (self.POLLS_TO_DEADLINE - 1) + [("stdout", b"just-in-time"), None, None]
        items, process, queue, clock, fake_logger = drive(script, returncode=0)

        assert items == [("stdout", b"just-in-time"), ("exit_code", b"0")]
        assert queue.empty_waits == self.POLLS_TO_DEADLINE - 1
        assert clock.elapsed == pytest.approx(subprocess_utils.DRAIN_GRACE_PERIOD_AFTER_EXIT)
        assert process.waited
        # Nothing was truncated, so nothing is warned about.
        fake_logger.warning.assert_not_called()


@pytest.mark.unit
class TestStreamCommandOutputTimeout:
    """`timeout` bounds a child that is still running when it elapses -- a probe racing a
    crash-looping container has nothing else to escape on, since `process.poll() is None`
    alone would otherwise keep the drain loop waiting the same way a legitimately quiet,
    still-healthy command does.
    """

    POLLS_TO_DEADLINE = 3
    TIMEOUT = POLLS_TO_DEADLINE * subprocess_utils.DRAIN_POLL_INTERVAL

    @pytest.mark.timeout(30)
    def test_kill_fires_on_the_poll_that_reaches_the_deadline_not_before(self):
        script = [EMPTY] * (self.POLLS_TO_DEADLINE - 1) + [EMPTY, None, None]
        items, process, _queue, clock, fake_logger = drive(
            script, returncode=0, alive_polls=self.POLLS_TO_DEADLINE, timeout=self.TIMEOUT
        )

        assert process.kill_calls == 1
        assert clock.elapsed == pytest.approx(self.TIMEOUT)
        assert items == [("exit_code", b"0")]
        assert process.waited
        assert fake_logger.warning.call_count == 1
        assert f"{self.TIMEOUT}" in fake_logger.warning.call_args.args[0]

    @pytest.mark.timeout(30)
    def test_kill_fires_only_once_even_if_the_child_keeps_looking_alive(self):
        # Still alive (per poll()) for two whole idle polls past the deadline: a real SIGKILL
        # does not make the next poll() answer instantly, and a second kill() is redundant.
        script = [EMPTY] * (self.POLLS_TO_DEADLINE + 2) + [None, None]
        items, process, _queue, _clock, _fake_logger = drive(
            script, returncode=0, alive_polls=self.POLLS_TO_DEADLINE + 2, timeout=self.TIMEOUT
        )

        assert process.kill_calls == 1
        assert items == [("exit_code", b"0")]

    @pytest.mark.timeout(30)
    def test_timeout_none_never_kills_a_quiet_running_child(self):
        """The default: no caller asked for a bound, so none is applied, no matter how long the
        child stays quiet and alive -- the exact case `fm create` depends on."""
        idle_polls = 30
        script = [EMPTY] * idle_polls + [("stdout", b"late"), None, None]
        items, process, _queue, _clock, _fake_logger = drive(
            script, returncode=0, alive_polls=idle_polls, timeout=None
        )

        assert process.kill_calls == 0
        assert items == [("stdout", b"late"), ("exit_code", b"0")]


@pytest.mark.unit
class TestStreamCommandOutputOnTimeoutCallback:
    """SIGKILL only ever reaches the command this module started -- never anything THAT
    command went on to start (a `docker compose run`'s own container, say). `on_timeout` is
    the only way such a caller can reach the real thing once the CLI watching it is dead."""

    POLLS_TO_DEADLINE = 3
    TIMEOUT = POLLS_TO_DEADLINE * subprocess_utils.DRAIN_POLL_INTERVAL

    @pytest.mark.timeout(30)
    def test_on_timeout_fires_exactly_once_right_after_the_kill(self):
        script = [EMPTY] * (self.POLLS_TO_DEADLINE - 1) + [EMPTY, None, None]
        cleanup = MagicMock(name="on_timeout")
        items, process, _queue, _clock, _fake_logger = drive(
            script,
            returncode=0,
            alive_polls=self.POLLS_TO_DEADLINE,
            timeout=self.TIMEOUT,
            on_timeout=cleanup,
        )

        assert process.kill_calls == 1
        cleanup.assert_called_once_with()
        assert items == [("exit_code", b"0")]

    @pytest.mark.timeout(30)
    def test_on_timeout_is_never_called_when_no_timeout_fires(self):
        idle_polls = 5
        script = [EMPTY] * idle_polls + [("stdout", b"late"), None, None]
        cleanup = MagicMock(name="on_timeout")
        items, process, _queue, _clock, _fake_logger = drive(
            script, returncode=0, alive_polls=idle_polls, timeout=None, on_timeout=cleanup
        )

        assert process.kill_calls == 0
        cleanup.assert_not_called()
        assert items == [("stdout", b"late"), ("exit_code", b"0")]

    @pytest.mark.timeout(30)
    def test_a_failing_on_timeout_callback_is_logged_and_swallowed(self):
        """Cleanup is best-effort: a container `docker rm -f` could not reach must not also
        crash the command that was already failing."""
        script = [EMPTY] * (self.POLLS_TO_DEADLINE - 1) + [EMPTY, None, None]
        cleanup = MagicMock(name="on_timeout", side_effect=RuntimeError("daemon unreachable"))
        items, process, _queue, _clock, fake_logger = drive(
            script,
            returncode=0,
            alive_polls=self.POLLS_TO_DEADLINE,
            timeout=self.TIMEOUT,
            on_timeout=cleanup,
        )

        cleanup.assert_called_once_with()
        assert items == [("exit_code", b"0")]
        assert any("daemon unreachable" in str(c) for c in fake_logger.warning.call_args_list)


@pytest.mark.unit
class TestStreamCommandOutputRealTimeoutKillsAWedgedChild:
    """The one test here that does NOT use the fake Popen/Queue/Thread harness: the fake
    `process.kill()` above proves the deadline-check fires, not that SIGKILL actually reaches
    and stops a real child. `sleep 30` stands in for a crash-looping container's own `docker
    compose run` -- unbounded before this change, measured live to hang over 480s.
    """

    @pytest.mark.timeout(15)
    def test_a_real_child_still_running_past_its_deadline_is_killed(self):
        start = subprocess_utils.monotonic()
        items = list(subprocess_utils.stream_command_output(["sleep", "30"], timeout=1))
        elapsed = subprocess_utils.monotonic() - start

        assert elapsed < 10
        exit_code = int(items[-1][1].decode())
        # SIGKILL on POSIX; the exact negative value is the signal number, not a program choice.
        assert exit_code < 0

    @pytest.mark.timeout(15)
    def test_on_timeout_runs_against_a_real_killed_child_not_just_a_fake_one(self):
        """The fake-harness tests above prove the CALL happens; this is the one test that lets
        a real SIGKILL actually land before on_timeout runs, which is the only thing a mock
        cannot stand in for."""
        cleanup = MagicMock(name="on_timeout")
        list(subprocess_utils.stream_command_output(["sleep", "30"], timeout=1, on_timeout=cleanup))

        cleanup.assert_called_once_with()

