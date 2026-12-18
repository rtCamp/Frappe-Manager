"""Host and bench locks over BSD flock (stdlib), so fm processes stop being blind to each other.

One file, two grips: any number of SHARED holders coexist; an EXCLUSIVE holder is alone,
and only when nobody holds anything. A grip vanishes the instant its process exits or dies
(kill -9 included) PROVIDED nothing else still holds the same file descriptor -- which is why
`acquire` marks its handle non-inheritable itself rather than trusting the interpreter
default: a migration that forked or exec'd a child past this lock, then got SIGKILLed, would
otherwise leave that child holding the grip under a pid this file never recorded. Acquisition
defaults to non-blocking, so a loser is refused instantly with a sentence instead of silently
waiting -- except the service tier below, which deliberately blocks instead.

Three tiers, same mechanism:

- ``locks/migration.lock`` (host): every ordinary command holds it SHARED ("don't rewrite
  shared state under me"). A SERVICES migration holds it EXCLUSIVE ("I am rewriting shared
  state"), waiting briefly (`acquire_with_wait`) rather than refusing outright, since its
  usual loser just missed another migration finishing. A BENCH migration only ever touches
  the benches it targets, so it holds the host lock SHARED too -- same as an ordinary
  command, so neither refuses the other -- plus each target bench's OWN lock EXCLUSIVE
  (below), non-blocking: a bench already busy is dropped from that run rather than refusing
  the whole batch. Wired inline in ``app_callback`` (shared, AFTER the migration gate -- a
  process conflicts with its own grips, and the gate can launch the inline migration) and
  ``MigrationExecutor.execute`` (both tiers, released in ``finally`` so the triggering
  command can then take its own shared grip).
- ``locks/bench-<name>.lock`` (per bench): the bench mutators -- and a bench migration --
  hold it EXCLUSIVE, a bench bake holds it SHARED (a long read the mutators must not rewrite
  from under). Applied with the :func:`bench_lock` decorator at each command's definition
  site. Quick readers (logs, info, shell) deliberately hold nothing.
- ``locks/service-<name>.lock`` (per shared service, e.g. ``mariadb``): held EXCLUSIVE and
  BLOCKING around `ServicesManager.reconcile_database_services`'s start/stop of one of fm's
  own shared database containers, via :func:`service_lock_scope`. Two concurrent `fm create`
  runs on a host whose mariadb is not yet up both want the SAME container started, not a
  refusal naming who got there first, so this tier queues the loser instead of letting it race
  docker for the one container name. Taken from inside a command already holding the host
  lock (and, for a bench command, its bench lock too) -- never the other way round, so lock
  order stays host, then bench, then service.

The holder writes ``operation (pid N)`` plus the epoch it claimed the grip at into the file,
so a refusal can name the culprit. That name is diagnostic only, never proof: with several
SHARED holders it carries only the most recent writer, and a dead pid does NOT mean the grip
is free -- only that whatever still holds it left no name of its own (see the CLOEXEC note
above for how). A refusal therefore never clears a lock because its recorded pid looks dead;
it only changes what it tells the operator, from "wait for it" (a guess this file cannot
make) to "that name is stale, go look at the lock file" -- see :func:`busy_reason`.
"""

import contextlib
import fcntl
import functools
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import IO

import typer

from frappe_manager import CLI_DIR

LOCKS_DIR: Path = CLI_DIR / "locks"
MIGRATION_LOCK_NAME = "migration.lock"


def migration_lock_path() -> Path:
    return LOCKS_DIR / MIGRATION_LOCK_NAME


def bench_lock_path(bench_name: str) -> Path:
    return LOCKS_DIR / f"bench-{bench_name}.lock"


def service_lock_path(service_name: str) -> Path:
    return LOCKS_DIR / f"service-{service_name}.lock"


def acquire(
    path: Path, exclusive: bool, holder: str | None = None, *, blocking: bool = False
) -> "IO[str] | None":
    """Grip on ``path``; the open handle IS the grip.

    Non-blocking by default: returns the handle (keep it referenced; closing it -- or the
    process dying -- releases the grip) or ``None`` when a conflicting holder exists.
    ``blocking=True`` waits for the grip instead of refusing immediately -- for a caller whose
    loser wants the SAME outcome the winner is already producing (two starts of one shared
    container), rather than a sentence naming who is busy. ``holder`` is recorded in the file
    for :func:`read_holder`, alongside the pid and the epoch it was claimed at --
    :func:`busy_reason` needs both, since a live pid alone is not proof of identity on a
    long-lived host: the OS can hand a dead holder's number to something unrelated.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    handle = path.open("r+")
    # CPython already defaults a freshly opened fd to non-inheritable (PEP 446); made
    # explicit here because the whole module leans on it. A child that inherits this fd
    # across an exec or a fork keeps the flock held long after the fmx process that opened
    # it is gone, which then looks indistinguishable from a permanently wedged lock.
    os.set_inheritable(handle.fileno(), False)
    flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not blocking:
        flags |= fcntl.LOCK_NB
    try:
        fcntl.flock(handle, flags)
    except OSError:
        handle.close()
        return None
    if holder is not None:
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{holder} (pid {os.getpid()})\nepoch={time.time()}\n")
            handle.flush()
        except OSError:
            pass  # the grip is what matters; the name in the file is diagnostic only
    return handle


def acquire_with_wait(path: Path, exclusive: bool, holder: str | None, timeout: float, poll_interval: float = 0.2) -> "IO[str] | None":
    """`acquire`, retried by polling for up to `timeout` seconds before giving up.

    Still bounded: each attempt stays LOCK_NB (see `acquire`), so a holder that never
    releases is refused after `timeout` seconds, never hung waiting on the kernel. For the
    one caller where "someone just finished a moment ago" is common enough that an instant
    refusal is a false negative the operator only has to retype -- a few seconds of polling
    turns that into a silent success instead of a second invocation.
    """
    deadline = time.monotonic() + timeout
    while True:
        handle = acquire(path, exclusive=exclusive, holder=holder)
        if handle is not None:
            return handle
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll_interval)


def read_holder(path: Path) -> str | None:
    """Best-effort DISPLAY name of who holds ``path``: the first line only (see the
    shared-holders and dead-pid caveats in the module docstring). The epoch line below it is
    bookkeeping for :func:`busy_reason`, not meant for an operator to read."""
    try:
        first_line = path.read_text().splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    return first_line or None


_HOLDER_PID_RE = re.compile(r"\(pid (\d+)\)")
# Clock skew between our epoch stamp and whatever psutil derives a process's start time from,
# not a grace period for anything to finish -- see _pid_is_dead.
_PID_REUSE_SLACK_SECONDS = 2.0


def _holder_pid(holder_text: str | None) -> int | None:
    if holder_text is None:
        return None
    match = _HOLDER_PID_RE.search(holder_text)
    return int(match.group(1)) if match else None


def _read_epoch(path: Path) -> float | None:
    """The epoch line `acquire` writes beside the holder name, or ``None`` for a file this
    module did not write (an older lock, a hand-crafted test fixture) -- callers must treat a
    missing epoch as "cannot tell", never as license to assume a pid is still the holder."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return None
    for line in lines[1:]:
        if line.startswith("epoch="):
            try:
                return float(line[len("epoch=") :])
            except ValueError:
                return None
    return None


def _pid_is_dead(pid: int, claimed_at: float | None) -> bool:
    """Best-effort: True only when `pid` is confirmed gone, or confirmed reused by something
    that started AFTER `claimed_at` -- never on a bare "not found" without being sure that is
    what it means. Never touches the flock itself: this only decides what a refusal message
    says, per the module docstring's "the name is diagnostic, never proof".
    """
    try:
        import psutil

        proc = psutil.Process(pid)
    except ImportError:
        return False  # cannot check at all; never guess
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False  # permission denied or a race mid-check; never guess dead
    if claimed_at is not None and proc.create_time() > claimed_at + _PID_REUSE_SLACK_SECONDS:
        return True  # a DIFFERENT process now wears this pid
    return False


def busy_reason(path: Path, *, default: str, alive_suffix: str) -> str:
    """'<culprit> <alive_suffix>' naming who a refused `acquire()` on `path` was refused by,
    or the honest alternative when that name's own pid is confirmed gone: the flock itself is
    exact (acquire() really did just fail), but the holder may have exec'd or forked a child
    past this guard before this fix shipped, or simply exited while something else already
    took the grip -- so "wait for it to finish" is a guess this cannot make. Telling the
    operator the name is stale and where to look beats confidently telling them to wait on
    nothing.
    """
    holder_text = read_holder(path)
    culprit = holder_text or default
    pid = _holder_pid(holder_text)
    if pid is not None and _pid_is_dead(pid, _read_epoch(path)):
        return (
            f"{culprit} is recorded as the holder, but that process is not running -- the "
            f"name may be stale (a lock a child inherits stays held after the process that "
            f"claimed it exits). Check what is still using {path}, then clear the file by "
            f"hand once you are sure nothing is."
        )
    return f"{culprit} {alive_suffix}"


def busy_operation(bench_name: str) -> str | None:
    """The operation holding `bench_name` right now ("create", "restart"), or None.

    For listing, not for deciding: a menu that offers a bench a command will then refuse is
    what this exists to label, and the label is allowed to be a moment stale -- a create can
    finish while the menu is on screen. Anything that ACTS takes the lock itself and is refused
    by the flock, which is exact.

    Reads rather than grips, deliberately: taking the lock to ask would make listing benches a
    writer, and would queue behind the very operation it wants to report. A holder whose own pid
    is gone reads as free, the same judgement `busy_reason` makes.
    """
    path = bench_lock_path(bench_name)
    holder_text = read_holder(path)
    if not holder_text:
        return None
    pid = _holder_pid(holder_text)
    if pid is not None and _pid_is_dead(pid, _read_epoch(path)):
        return None
    return holder_text.split(" (pid", 1)[0].strip() or None


def _check_bench_leftovers(bench_name: str, ctx: typer.Context | None) -> None:
    """Hook for `site_manager.modules.leftovers`, run right after an exclusive grip, so a
    mutating command never has to call it itself.

    Never raises and never refuses the command: whatever breaks here, the command's own work
    hits the same failure on its own terms moments later.
    """
    try:
        services_manager = ctx.obj.get("services") if ctx is not None and ctx.obj else None
        if services_manager is None:
            return
        from frappe_manager.output_manager import get_global_output_handler
        from frappe_manager.site_manager.modules import leftovers
        from frappe_manager.site_manager.site import Bench

        bench = Bench.get_object(bench_name, services_manager)
        leftovers.check_and_warn(bench, get_global_output_handler(), lock_held_by_caller=True)
    except Exception as e:
        from frappe_manager.logger import get_logger

        get_logger(component="leftovers").debug(f"leftovers check skipped for {bench_name}: {e}")


def _acquire_or_refuse(bench_name: str, *, exclusive: bool, operation: str, ctx: typer.Context | None) -> "IO[str]":
    """Grip `bench_name`'s lock or raise `typer.Exit(1)` naming the current holder.

    Shared by the `@bench_lock` decorator and `bench_lock_scope` below it, so a refusal reads
    identically whichever form a command used to take the grip.
    """
    path = bench_lock_path(bench_name)
    handle = acquire(path, exclusive=exclusive, holder=operation)
    if handle is None:
        from frappe_manager.output_manager import get_global_output_handler

        get_global_output_handler().display_error(
            f"Bench {bench_name} is busy: "
            + busy_reason(path, default="another fmx operation", alive_suffix="is running on it. Let it finish, then re-run.")
        )
        raise typer.Exit(1)
    if exclusive:
        _check_bench_leftovers(bench_name, ctx)
    return handle


def bench_lock(param: str = "benchname", shared: bool = False, operation: str | None = None):
    """Hold this bench's lock for the decorated command's whole run.

    ``param`` names the command argument carrying the bench (its typer callback has
    already resolved pickers, BENCH/SITE addresses and legacy names by the time the
    wrapper runs, so the value here is a plain bench name). ``None`` -- a standalone
    bake, nothing bench-scoped at all -- means there is nothing to lock: no bench, no
    bench lock.

    Mutators take the default EXCLUSIVE grip; a long reader like bake passes
    ``shared=True``. The grip is released when the command returns, raises, or dies.

    Not for a command whose bench only exists after its OWN body resolves it (`ssl
    add`/`remove`: the same argument is an external domain under `--standalone`, so the
    decorator would lock a "bench" that is really a domain) -- use :func:`bench_lock_scope`
    there instead, once the body knows which mode it is in.
    """

    def decorate(fn):
        op = operation or fn.__name__

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            bench_name = kwargs.get(param)
            handle = None
            if bench_name:
                handle = _acquire_or_refuse(
                    str(bench_name), exclusive=not shared, operation=op, ctx=kwargs.get("ctx")
                )
            try:
                return fn(*args, **kwargs)
            finally:
                if handle is not None:
                    handle.close()

        return wrapper

    return decorate


@contextlib.contextmanager
def bench_lock_scope(
    bench_name: str | None, *, shared: bool = False, operation: str, ctx: typer.Context | None = None
) -> Iterator["IO[str] | None"]:
    """The `@bench_lock` decorator's grip, taken inline instead of at the call boundary.

    For a command that only learns its bench name partway through its own body (`ssl
    add`/`remove`: `address` is a bench under bench mode but an external domain under
    `--standalone`, so the decorator cannot tell which lock -- or whether any lock at all --
    is correct before the body has sorted that out itself). ``bench_name`` falsy means nothing
    resolved (a refused address); there is nothing to lock.
    """
    if not bench_name:
        yield None
        return
    handle = _acquire_or_refuse(bench_name, exclusive=not shared, operation=operation, ctx=ctx)
    try:
        yield handle
    finally:
        handle.close()


@contextlib.contextmanager
def service_lock_scope(service_name: str) -> Iterator[None]:
    """BLOCKING exclusive grip around starting or stopping one of fm's OWN shared services
    (``locks/service-<name>.lock`` -- mariadb, postgres, ...), so two fm processes bringing up
    the SAME shared container (two concurrent `fm create` runs on a host whose mariadb was not
    yet running, say) queue one behind the other instead of both racing docker's daemon for the
    one container name and one of them losing with a bare "name already in use".

    Deliberately not :func:`bench_lock_scope`'s instant refusal: a bench command's loser is
    told who is busy because its own job is bench-specific and waiting would not help it.  Here
    both callers want the exact same outcome -- one running container for that service -- so
    the loser just waits its turn and then finds the work already done.
    """
    handle = acquire(service_lock_path(service_name), exclusive=True, holder=service_name, blocking=True)
    if handle is None:
        # A blocking flock only returns None on a genuine OSError (not on contention, which it
        # waits out), so this is an actual filesystem problem, not another holder.
        raise RuntimeError(f"Could not grip the {service_name} service lock")
    try:
        yield
    finally:
        handle.close()
