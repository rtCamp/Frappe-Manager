# Draining and pausing jobs

Stopping, restarting, updating or deploying a bench can land in the middle of a job a worker is still running. This page is about that moment: what fmx does with the job that is in flight, not what happens to jobs still waiting in a queue (see [Background jobs and workers](background-jobs.md) for queues, worker containers and the scheduler).

## Draining workers safely

`fmx restart` treats in-flight jobs explicitly. Workers drain by default:

| Mode | What happens to a running job | Speed |
|---|---|---|
| `fmx restart mybench` (default) | never killed: workers are suspended via a Redis flag, fmx waits for every in-flight job to finish (stale workers skipped, bounded by [`[workers].drain_timeout`](../reference/configuration/deploy.md#workers)), then restarts and resumes; if jobs are still running when the budget expires, fmx resumes the workers and aborts the restart (exit 1, nothing restarted) | normal |
| `fmx restart mybench --no-drain` | interrupted, and fmx says so: SIGUSR1 to each worker; a worker that has not exited within [`[workers].kill_timeout`](../reference/configuration/deploy.md#workers) is escalated to a supervisor stop (SIGTERM, then SIGKILL when the stop grace expires); the job is marked failed or retried | fast, lossy |
| `fmx restart mybench --force` | killed immediately along with everything else (supervisor stop + start) | fastest, lossiest |

The gate is shared, not restart-specific: every command below suspends workers through the same Redis flag, waits out the same stale-skip and drain budget, and aborts its own operation rather than kill a job that overruns.

| Command | Drains by default | `--no-drain` |
|---|---|---|
| `fmx restart` | yes | interrupts in-flight jobs |
| `fmx stop` | yes (its own `--drain`/`--no-drain`) | interrupts in-flight jobs; a timed-out drain leaves the bench running, not half-stopped |
| `fmx update` | yes | interrupts in-flight jobs |
| `fmx apps add` | yes | interrupts in-flight jobs |
| `fmx switch` | yes | suspends RQ immediately rather than skipping the suspend, since the suspend must survive until migrate or the swap |

`[workers].drain = false` still skips the suspend entirely, same as it always has.

Raising the budget is `[workers].drain_timeout` in the [configuration reference](../reference/configuration/deploy.md#workers); the alternative is `--no-drain`. Only genuinely busy workers count against the gate: a worker holding no job that stops responding is declared stale once it passes [`[workers].stale_timeout`](../reference/configuration/deploy.md#workers) and skipped, so a dead worker cannot block restarts.

The supervisor stop grace (`stopwaitsecs`) is a separate safety net, and it only applies when a still-busy worker is sent a stop signal (`--no-drain`, `--force`, or the escalation above): supervisor SIGKILLs the worker at that ceiling.

For the built-in workers fmx sets it a minute past the queue's own job timeout, so an overrunning job hits RQ's timeout first: 360 seconds on `short-worker`, 1560 on `long-worker`.

A custom worker gets its `timeout` verbatim, so set that above the longest job you enqueue on its queue.

**The suspend flag outlives the restart.** Draining suspends RQ through a persistent Redis key, so workers that come back mid-drain come back suspended, and fmx resumes them at the end. That is also why an aborted drain resumes explicitly rather than relying on the restart.

**An image without fmx cannot be drained.** The drain runs inside the frappe container, so an image predating fmx has nothing to run: `fmx restart`/`stop`/`update`/`apps add`/`jobs pause` warn and continue undrained instead of reporting a phantom timeout.

`fmx switch` is the one exception: it aborts instead, before any backup or migrate, since draining is what keeps in-flight jobs off a schema the deploy is about to change.

`fmx self update-images` installs an image that can drain.

**Where docker fits.** These paths restart processes inside running containers.

`fmx restart mybench --recreate` is the one that replaces the containers themselves, rather than restarting the process in place, which is the only way a new image pulled under the same tag, or a compose/env change, actually takes effect.

Before recreating, it re-pins the workers to the deployed image so a stale pin cannot survive the recreate; see [the switch pipeline](../deploy/pipeline.md#the-switch-pipeline) for where that pin is set.

It drains first, same as a plain restart and subject to the same table above, unless combined with `--force`; docker's own stop timeout then applies to everything inside the old container (100 seconds, or 0 with `--force`) before SIGKILL.

**Interrupted jobs are visible.** A job killed by `--no-drain`/`--force` lands in RQ's failed-job registry; `fmx shell mybench -c "fmx rq status"` reports the failed count per queue.

**A bench left with jobs paused says so.** If a command that suspends workers is killed before it resumes them (a crash, `kill -9`, or a Ctrl-C past the point of no return), the next bench-changing command (`fmx start`, `fmx restart`, `fmx update`, `fmx switch`, and the rest) reports it rather than silently draining an already-suspended queue.

It reports: "Background jobs on BENCH are paused, and no fmx command is running on it."

Nothing is lost, but nothing is being processed either, emails, scheduled jobs and backups included, until you run the fix it names: `fmx jobs resume BENCH`.

`fmx info` shows this under a `leftovers` section, and `fmx list` marks the bench, so a stuck bench does not go unnoticed between runs.

A pause started with `fmx jobs pause` (below) is exempt from all of this: it is recorded on the bench, `fmx info` shows it as `jobs  paused by you, <date>` instead of a leftover, and no command warns about it.

!!! tip "Combine with database migrations"
    ```bash
    fmx shell mybench -c "fmx restart --migrate"
    ```

    Drains workers (fmx drains by default, bounded at 300 seconds), migrates the database, then restarts all services.

**See also:** [Inside the bench container](../reference/bench-container.md) for the in-container restart options (maintenance mode, per-service restarts, drain tuning)

---

## Pausing workers

`fmx jobs pause BENCH` suspends RQ from the host, with no shell needed: it waits for in-flight jobs the same way `fmx restart` does (`--no-drain` skips the wait), then records the pause on the bench so it survives `fmx stop`/`fmx start`/`fmx switch` and shows up in `fmx info` as `jobs  paused by you, <date>` instead of being reported as a leftover.

A switch only ever resumes the suspension it raised itself, on every outcome (success, abort, or a parked switch dismissed/finished/rolled back): your own pause stays in place until `fmx jobs resume` lifts it.

Nothing new starts until `fmx jobs resume BENCH` runs, which refuses on a bench with a parked switch (its own hold takes precedence, so finish, roll back or dismiss the switch first).

If jobs turn out to already be running when you call it (Redis was never actually suspended, or recovered on its own, while the record still says paused), `fmx jobs resume` clears that stale record and says so, rather than answering "not paused" and leaving `fmx info` reporting "paused by you" with nothing able to clear it.

```bash
fmx jobs pause mybench
# ... perform manual database work, or anything else that must not race a job ...
fmx jobs resume mybench
```

The in-container `fmx rq suspend`/`fmx rq resume` still work for a quick manual toggle, but carry none of that: no wait for in-flight jobs, no record, and no `fmx info` row.

```bash
fmx shell mybench -c "fmx rq suspend"
# ...
fmx shell mybench -c "fmx rq resume"
```

!!! info "Existing jobs complete"
    Either way, suspended workers finish their current job, then wait. They don't interrupt in-flight work.

## See also

- [Background jobs and workers](background-jobs.md): queues, worker containers, the scheduler and concurrency
