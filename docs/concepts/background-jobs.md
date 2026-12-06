# Background jobs and workers

Slow work, sending bulk email, building a report, importing a CSV, runs in its own container instead of blocking a web request. Frappe enqueues it onto RQ (Redis Queue); dedicated worker containers pull from specific queues and run it.

## What runs where

Worker containers run independently from the web server and process jobs asynchronously:

- **Jobs**: Enqueued Python tasks (sending email, generating reports, processing imports)
- **Queues**: Named channels holding jobs (default, short, long, custom app queues)
- **Workers**: Container processes that pull jobs from queues and execute them

FM runs each worker in its own container:

1. **Built-in workers**: `short-worker` and `long-worker` containers (always present)
2. **Custom queues**: one `<name>-worker` container per entry in the `workers` key of `common_site_config.json`

A separate `schedule` container runs [Frappe's scheduler](#the-scheduler); it enqueues jobs but is not a worker itself.

!!! tip "Quick operations"
    **Restart workers (leave web running):**
    ```bash
    fmx restart mybench --workers --no-web
    ```
    
    **View worker logs** (every worker program writes to `logs/worker.log`, with tracebacks in `logs/worker.error.log`, both in the bench workspace):
    ```bash
    fmx shell mybench -c "tail -f logs/worker.log"
    ```
    
    **Check job status inside bench:**
    ```bash
    fmx shell mybench -c "fmx rq status"
    ```

---

## Worker types

FM creates these worker containers for every bench:

### `short-worker` {#short-worker}

**Queues:** `short`, then `default` (the order is the priority order RQ pulls in)  
**Concurrency:** `background_workers` processes (default 1)  
**Job timeout:** 300 seconds for both queues (Frappe's default)  
**Purpose:** Quick background tasks (seconds to few minutes)

Handles jobs like:

- Sending individual emails
- Small data exports
- Cache invalidation
- Quick notifications

**Why separate from long-worker:** Prevents long-running jobs from blocking quick tasks.

---

### `long-worker` {#long-worker}

**Queues:** `long`, then `default`, then `short`  
**Concurrency:** `background_workers` processes (default 1)  
**Job timeout:** 1500 seconds on `long`, 300 on `default`/`short` (Frappe's defaults)  
**Purpose:** Long-running background tasks (minutes to hours); it also picks up `default`/`short` jobs, but only when `long` has nothing waiting

Handles jobs like:

- Bulk email sends
- Large report generation
- Data imports/exports (CSV, Excel)
- Backup operations

!!! warning "Interrupting long jobs"
    A plain `fmx restart` drains workers first and aborts rather than kill a long job that exceeds the drain budget. If you must restart immediately, `--no-drain` interrupts the job (see [draining workers safely](#draining-workers-safely)).

---

### Custom app workers {#custom-app-workers}

Define custom queues in `common_site_config.json` under the `workers` key:

```json
{
    "workers": {
        "myqueue": {
            "timeout": 5000,
            "background_workers": 1
        }
    }
}
```

FM turns each entry into a supervisor program (`bench worker --queue myqueue`, where `--queue` is bench's own flag) plus a dedicated container, generated when the bench's workers are (re)configured. Container name format: `fm__<benchname>__myqueue-worker` (dots in the bench name become underscores).

- `timeout` (default 300) does double duty: Frappe reads it as the job timeout for that queue, and fmx renders it as the worker's supervisor stop grace (`stopwaitsecs`).
- `background_workers` overrides the process count for this queue only. Omit it and the global `background_workers` applies.

fmx validates the `workers` key before it reaches the supervisor template, so a mistake fails the regeneration loudly instead of producing a container that only breaks once it is running:

- queue names take letters, digits, `-` and `_`, and must start with a letter or a digit;
- `default`, `short`, `long` and `schedule` are reserved: they would collide with the built-in programs;
- `timeout` and `background_workers` must be at least 1, and no other key is accepted inside an entry.

Adding or removing a queue changes the set of containers, so it needs a regeneration pass: `fmx update mybench --reconfigure-workers`. Removed queues have their container stopped and their supervisor conf deleted.

**See also:** [Frappe Framework: Background Jobs](https://frappeframework.com/docs/user/en/python-api/background-jobs)

---

## The scheduler {#the-scheduler}

The `schedule` container runs `bench schedule`, Frappe's scheduler tick (a single process; it is not a queue worker).

At each tick it checks the `scheduler_events` declared in every installed app's `hooks.py` (hourly, daily, weekly, monthly, cron expressions) and **enqueues** the due jobs onto the RQ queues. The short/long workers pick up and run what it enqueues.

**A bench left with the scheduler paused says so too.** `maintenance_mode` already stops the scheduler, so a switch, restart, update, `apps add` or stop pauses Frappe's `pause_scheduler` config key alongside it as a belt; a kill that leaves it set with no fmx command holding the bench's lock is reported the same way jobs-paused is: "The scheduler is paused for BENCH, and no fmx command holds its lock." Emails, scheduled jobs and backups stop until you run the fix it names: `fmx shell BENCH -c 'bench --site SITE set-config -g pause_scheduler 0'`. `fmx info` lists it under `leftovers`, same as the other checks on this page.

---

## Draining workers safely

`fmx restart` treats in-flight jobs explicitly. Workers drain by default:

| Mode | What happens to a running job | Speed |
|---|---|---|
| `fmx restart mybench` (default) | never killed: workers are suspended via a Redis flag, fmx waits for every in-flight job to finish (stale workers skipped, bounded at 300 seconds), then restarts and resumes; if jobs are still running when the budget expires, fmx resumes the workers and aborts the restart (exit 1, nothing restarted) | normal |
| `fmx restart mybench --no-drain` | interrupted, and fmx says so: SIGINT to each worker; a worker still busy after 15 seconds (tunable via `[workers].kill_timeout`) gets a second SIGINT, escalating to a supervisor stop only if that doesn't end it; RQ marks the job failed (or retries it) the next time a worker cleans up, within about 10 minutes | fast, lossy |
| `fmx restart mybench --force` | killed immediately along with everything else (supervisor stop + start) | fastest, lossiest |

The gate is shared, not restart-specific: `fmx stop`, `fmx apps add`, `fmx update` and the `fmx switch` deploy pipeline all suspend workers and wait the same way before touching them, and each aborts its own operation rather than killing a job that overruns. `fmx stop` is the one to know about, because a stop that waits is surprising: it drains by default, carries its own `--drain`/`--no-drain`, and on timeout leaves the bench *running* rather than half-stopped.

`fmx switch`'s own `--no-drain` differs from the others: because the suspend has to survive until a migrate runs or the swap replaces the containers, it suspends RQ immediately (no wait) rather than skipping the suspend outright the way `restart`/`stop`/`update`/`apps add --no-drain` do, and a migrating switch interrupts the running jobs itself (the same SIGINT ladder) before `bench migrate` starts, instead of leaving it to the swap the way a non-migrating switch does. `[workers].drain = false` still skips the suspend entirely, same as it always has.

Raising the budget is `[workers].drain_timeout` in the [configuration reference](../reference/configuration.md#workers); the alternative is `--no-drain`. Only genuinely busy workers count against the gate: a worker holding no job that stops responding is declared stale after 15 seconds (`[workers].stale_timeout`) and skipped, so a dead worker cannot block restarts.

The supervisor stop grace (`stopwaitsecs`) is a separate safety net, and it only applies when a still-busy worker is sent a stop signal (`--no-drain`, `--force`, or the escalation above): supervisor SIGKILLs the worker at that ceiling. For the built-in workers fmx sets it a minute past the queue's own job timeout, so an overrunning job hits RQ's timeout first: 360 seconds on `short-worker`, 1560 on `long-worker`. A custom worker gets its `timeout` verbatim, so set that above the longest job you enqueue on its queue.

**The suspend flag outlives the restart.** Draining suspends RQ through a persistent Redis key, so workers that come back mid-drain come back suspended, and fmx resumes them at the end. That is also why an aborted drain resumes explicitly rather than relying on the restart.

**An image without fmx cannot be drained.** The drain runs inside the frappe container, so an image predating fmx has nothing to run: `fmx restart`/`stop`/`update`/`apps add`/`jobs pause` warn and continue undrained instead of reporting a phantom timeout. `fmx switch` is the one exception: it aborts instead, before any backup or migrate, since draining is what keeps in-flight jobs off a schema the deploy is about to change. `fmx self update-images` installs an image that can drain.

**Where docker fits.** These paths restart processes inside running containers. `fmx restart mybench --recreate` is the one that replaces the containers themselves, rather than restarting the process in place, which is the only way a new image pulled under the same tag, or a compose/env change, actually takes effect. Before recreating, it re-pins the workers to the image recorded as deployed, the same guard `fmx start` and `fmx update` already apply whenever they bring up an existing workers compose, so a stale pin (left behind by, say, a failed rolling switch) cannot survive a `--recreate` and leave the workers on a different image than the web tier. It drains first, same as a plain restart and subject to the same table above, unless combined with `--force`; docker's own stop timeout then applies to everything inside the old container (100 seconds, or 0 with `--force`) before SIGKILL.

**Interrupted jobs are visible.** A job killed by `--no-drain`/`--force` lands in RQ's failed-job registry; `fmx shell mybench -c "fmx rq status"` reports the failed count per queue.

**A bench left with jobs paused says so.** If a command that suspends workers is killed before it resumes them (a crash, `kill -9`, or a Ctrl-C past the point of no return), the next bench-changing command (`fmx start`, `fmx restart`, `fmx update`, `fmx switch`, and the rest) reports it rather than silently draining an already-suspended queue: "Background jobs on BENCH are paused, and no fmx command is running on it." Nothing is lost, but nothing is being processed either, emails, scheduled jobs and backups included, until you run the fix it names: `fmx jobs resume BENCH`. `fmx info` shows this under a `leftovers` section, and `fmx list` marks the bench, so a stuck bench does not go unnoticed between runs. A pause started with `fmx jobs pause` (below) is exempt from all of this: it is recorded on the bench, `fmx info` shows it as `jobs  paused by you, <date>` instead of a leftover, and no command warns about it.

!!! tip "Combine with database migrations"
    ```bash
    fmx shell mybench -c "fmx restart --migrate"
    ```

    Drains workers (fmx drains by default, bounded at 300 seconds), migrates the database, then restarts all services.

**See also:** [fmx guide](../guides/fmx.md) for the in-container restart options (maintenance mode, per-service restarts, drain tuning)

---

## Pausing workers

`fmx jobs pause BENCH` suspends RQ from the host, with no shell needed: it waits for in-flight jobs the same way `fmx restart` does (`--no-drain` skips the wait), then records the pause on the bench so it survives `fmx stop`/`fmx start`/`fmx switch` and shows up in `fmx info` as `jobs  paused by you, <date>` instead of being reported as a leftover. A switch only ever resumes the suspension it raised itself, on every outcome (success, abort, or a parked switch dismissed/finished/rolled back): your own pause stays in place until `fmx jobs resume` lifts it. Nothing new starts until `fmx jobs resume BENCH` runs, which refuses on a bench with a parked switch (its own hold takes precedence, so finish, roll back or dismiss the switch first). If jobs turn out to already be running when you call it (Redis was never actually suspended, or recovered on its own, while the record still says paused), `fmx jobs resume` clears that stale record and says so, rather than answering "not paused" and leaving `fmx info` reporting "paused by you" with nothing able to clear it.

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

## RQ Worker Concurrency

The `background_workers` setting in `common_site_config.json` (defaults to `1`) controls how many RQ worker processes run inside each worker container. It reaches the container as `numprocs` in the generated supervisor conf, which supervisord reads once, at startup, so changing it takes three steps:

```bash
fmx shell mybench -c "bench set-config -g background_workers 2"
fmx update mybench --reconfigure-workers --yes   # regenerates the supervisor confs from the new value and recreates the workers
```

A plain `fmx restart` is not enough on its own: it restarts the supervisor programs inside the running containers, and supervisord keeps the process count it booted with.

**Effect:**

- `short-worker` runs 2 processes
- `long-worker` runs 2 processes
- Custom workers run 2 processes each, unless they set their own `background_workers` in the `workers` dict

!!! tip "When to increase"
    Increase if you see job queues building up during peak hours. Monitor with:
    
    ```bash
    fmx shell mybench -c "fmx rq status"
    ```
