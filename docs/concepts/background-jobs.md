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

**Queued jobs survive a stop.** The queue lives in its own Redis container, on the named volume `fm__<bench>__redis-queue-data`. `fmx stop` and a plain `fmx restart` never touch that volume, so anything already enqueued, waiting for a worker, is still there when the bench comes back; nothing in the queue is lost just because the bench was down.

That Redis also carries realtime, not only the queue: Frappe's socketio reads the same `redis_queue` URL, so moving the queue to an external server (`fmx update --redis-queue`) takes realtime with it too, not just background jobs.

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
    A plain `fmx restart` drains workers first and aborts rather than kill a long job that exceeds the drain budget. If you must restart immediately, `--no-drain` interrupts the job (see [draining workers safely](draining-and-pausing-jobs.md#draining-workers-safely)).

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

**A bench left with the scheduler paused says so too.** `maintenance_mode` already stops the scheduler, so a switch, restart, update, `apps add` or stop pauses Frappe's `pause_scheduler` config key alongside it as a belt.

A kill that leaves it set with no fmx command holding the bench's lock is reported the same way jobs-paused is: "The scheduler is paused for BENCH, and no fmx command holds its lock."

Emails, scheduled jobs and backups stop until you run the fix it names: `fmx shell BENCH -c 'bench --site SITE set-config -g pause_scheduler 0'`.

`fmx info` lists it under `leftovers`, same as the other checks on this page.

---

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

## See also

- [Draining and pausing jobs](draining-and-pausing-jobs.md): what happens to a job already running when you stop, restart or deploy
- [Inside the bench container](../reference/bench-container.md): in-container restart and drain options
