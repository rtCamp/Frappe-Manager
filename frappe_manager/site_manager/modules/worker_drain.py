"""The one drain gate, shared by every command that disturbs RQ workers.

`fm restart`, `fm apps add`, `fm update` and `fm stop` all suspend the workers, wait for in-flight
jobs, and refuse rather than kill a job that overruns. That decision was written out by hand four
times, once per command, and the wording had already begun to drift between copies -- which
matters, because the timeout message is the one that tells an operator their work was NOT lost and
how to proceed.

Why it lives beside the orchestrator rather than under `commands/`: a command module importing
another command module is the wrong dependency direction, and it is exactly why `fm stop` grew its
own copy instead of reusing `fm update`'s.

The gate carries no policy switch. Every caller treats a timeout the same way -- nothing happens,
and `--no-drain` is the documented way through -- so "what to do on timeout" is not a parameter.
What callers DO differ on is who clears the suspend flag afterwards, which is why this returns
whether the caller owes a resume rather than resuming itself:

* `restart` / `apps add` / `update` resume after their own work completes;
* `stop` must resume BEFORE the containers go down, because `rq:suspended` is a redis key and the
  bench's redis-queue persists it (RDB `save` on a `/data` volume) -- a flag left set survives the
  stop and comes back with the bench, so `fm start` would bring up workers that process nothing.
"""

import contextlib
import os
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import typer

from frappe_manager.site_manager.modules.deploy_orchestrator import DrainQueueUnreachable, DrainUnavailable


def drain_gate(orchestrator, output, *, action: str) -> bool:
    """Suspend RQ and wait for in-flight jobs, or abort having changed nothing.

    Args:
        orchestrator: a ``DeployOrchestrator`` for the bench being acted on.
        output: the global output handler.
        action: what the caller was about to do, for the refusal message ("restart", "stop",
            "update", "install apps"). Only the verb differs between callers; the guarantee the
            message makes -- that nothing was changed -- does not.

    Returns:
        True when the workers really were suspended, i.e. when the caller owes them a resume.
        False when there was nothing to suspend, or when the image cannot be drained at all.

    Raises:
        typer.Exit: the drain ran and timed out with workers still busy. The workers are resumed
            first, so the bench is left exactly as it was found.
    """
    # Read BEFORE `drain_workers` suspends it: once this call suspends the queue, the flag looks
    # identical whether it was already held or not.
    already_suspended = orchestrator.rq_already_suspended()
    try:
        drained = orchestrator.drain_workers()
    except DrainQueueUnreachable as e:
        # Refused, not warned past: unlike an image with no fmx, there is something the operator
        # can do about a redis that doesn't answer, and proceeding silently would interrupt jobs nobody counted.
        output.display_error(f"{e} Nothing was changed, so the {action} can be retried.")
        raise typer.Exit(1) from e
    except DrainUnavailable as e:
        # Not a timeout: an image predating fmx can never be drained, and no drain_timeout can fix
        # that. Warned about and carried on, rather than making the command impossible.
        output.warning(f"{e} Continuing without a drain: in-flight jobs may be interrupted.")
        return False

    if drained:
        return True

    # Resumed BEFORE the refusal, unless it was already held when this call started: an abort
    # that leaves the queue suspended would turn a refusal into a silent outage, since the flag
    # outlives this process -- but lifting a hold this call never placed is the same mistake.
    if not already_suspended:
        orchestrator.resume_workers()
    output.display_error(
        f"Drain timed out after {orchestrator.workers_config.drain_timeout}s: workers still busy. "
        f"Nothing was changed and the workers are still running, so the {action} can be retried. "
        "Raise \\[workers].drain_timeout, wait for the jobs to finish, or re-run with --no-drain "
        "to interrupt them."
    )
    raise typer.Exit(1)


@contextmanager
def _signal_scoped(output, undo: Callable[[], None], what: str) -> Iterator[None]:
    """Run ``undo`` if the block is left for ANY reason, signals included, then re-raise.

    SCOPED, never process-wide, and the difference matters. A global signal-to-exception handler
    would make every long destructive command unwind instead of dying, and two of those unwinds
    are worse than death: `fm migrate` defaults to `--on-failure=prompt`, which would prompt into
    the terminal SIGHUP has just taken away, and `fm switch` would begin a rollback measured in
    minutes. SIGTERM is normally followed by SIGKILL after a grace period (docker stop gives ten
    seconds), so a long unwind is truncated -- a partially rolled-back bench is worse than a
    merely half-finished one. The undos here are a single container exec each, fast enough to
    finish inside any grace period.

    Without this, the state a wait holds simply leaks: fm installs no SIGINT/SIGTERM/SIGHUP
    handlers (`main.py` touches only SIGPIPE), `atexit` does not run on signal death, so neither
    `finally` nor the registered cleanup gets a turn. Locks are the exception and need no help --
    they are BSD `flock`, which the kernel releases when the process dies.
    """
    fired = False

    def handler(signum, _frame):
        nonlocal fired
        if fired:
            # A second signal is an escape hatch, not a second cleanup: someone is pressing Ctrl-C
            # again because the undo itself is stuck. Restore default disposition and re-deliver the signal.
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        fired = True
        # KeyboardInterrupt, not a bespoke class: it's what Ctrl-C already raises, so SIGTERM and
        # SIGHUP take the identical path, and it's a BaseException fm's `except Exception` arms won't swallow.
        raise KeyboardInterrupt(f"signal {signum}")

    previous: dict = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # ValueError off the main thread, OSError for a signal the platform lacks. A no-op install
        # is survivable (the `finally` paths still run for exceptions); a crash here would not be.
        with contextlib.suppress(ValueError, OSError):
            previous[sig] = signal.signal(sig, handler)

    try:
        yield
    except BaseException:
        output.info(f"Interrupted: {what}")
        undo()
        raise
    finally:
        for sig, old in previous.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, old)


@contextmanager
def frappe_maintenance_mode(orchestrator, output) -> Iterator[None]:
    """Hold frappe's own ``maintenance_mode`` for the block, and clear EACH of it and
    ``pause_scheduler`` at the end ONLY if this call is the one that turned THAT key on.

    Named for the mechanism, not the effect, because fm has a second unrelated thing called
    maintenance: `fm maintenance` writes an nginx 503 block and does NOT touch this flag. This one
    is `bench set-config maintenance_mode`, which also makes `is_scheduler_inactive` true
    (frappe/utils/scheduler.py) -- that is why it stops the scheduler enqueuing, and why it is the
    lever for emptying a queue rather than merely freezing it.

    `pause_scheduler` is set alongside it going ON (see `pause` below for why both), but each key's
    OWN prior state gates its OWN clear going off -- not one flag keyed off `maintenance_mode`
    alone. A bench can have `maintenance_mode` on (operator's own, or an earlier leftover) while
    `pause_scheduler` is still off, or the reverse; deciding both off one already-on read used to
    leave whichever key did NOT match that read either wrongly cleared or wrongly left set.
    """
    maintenance_already_on = orchestrator.maintenance_mode_already_on()
    scheduler_already_on = orchestrator.scheduler_paused_already_on()

    def pause(value: int) -> None:
        # BOTH keys, always together, going ON. `maintenance_mode` alone already makes
        # `is_scheduler_inactive` true, but `pause_scheduler` is the one that names what fm
        # actually wants (the scheduler stops enqueuing). Setting both also survives an operator
        # clearing one by hand mid-operation.
        orchestrator.set_maintenance_mode(value)
        orchestrator.set_scheduler_paused(value)

    def undo() -> None:
        # Independent clears going OFF: each key's own prior state decides whether THIS call may
        # drop it, regardless of what the other key was doing when this block started.
        if not maintenance_already_on:
            orchestrator.set_maintenance_mode(0)
        if not scheduler_already_on:
            orchestrator.set_scheduler_paused(0)

    pause(1)
    with _signal_scoped(output, undo, "resuming producers"):
        yield
    undo()


@contextmanager
def rq_suspended(orchestrator, output, *, action: str) -> Iterator[None]:
    """Hold RQ's suspend flag for the block, and clear it at the end ONLY if this call is the one
    that set it.

    A bench can already be suspended when this runs -- a parked switch's hold, or an earlier
    leftover -- and this must not lift a hold it never placed, any more than it may leave one it
    DID place. ``orchestrator.rq_already_suspended()`` is read before the drain, not after, since
    the drain's own suspend would otherwise make every call look pre-existing.

    Named after the flag itself (`rq:suspended`, a redis key) rather than a vague worker state,
    because the key outliving the process is the whole hazard: workers alive and consuming
    nothing is a silent outage, and it survives a restart of the bench.

    Replaces the hand-written `drained = drain_gate(...)` plus `try/finally: resume` pair each
    caller carried, so a new caller cannot forget the resume.
    """
    already_suspended = orchestrator.rq_already_suspended()
    drained = drain_gate(orchestrator, output, action=action)

    def undo() -> None:
        if drained and not already_suspended:
            orchestrator.resume_workers()

    with _signal_scoped(output, undo, "resuming RQ workers"):
        yield
    undo()
