# Background jobs and workers (/understand/background-jobs)

Slow work, sending bulk email, building a report, importing a CSV, runs in its own container instead of blocking a web request. Frappe enqueues it onto RQ (Redis Queue); dedicated worker containers pull from specific queues and run it, independently of the web server.

## What runs where [#what-runs-where]

A **job** is an enqueued Python task. A **queue** is a named channel holding jobs. A **worker** is a container process that pulls jobs off a queue and runs them. fmx gives every bench two built-in worker containers, `short-worker` and `long-worker`, plus one more container per custom queue an app declares.

A separate `schedule` container runs Frappe's scheduler tick; it enqueues jobs on a timer but never runs one itself, so it isn't a worker in this sense even though it looks like one.

### Why two built-in workers instead of one [#why-two-built-in-workers]

`short-worker` pulls from `short` then `default`; `long-worker` pulls from `long`, then `default`, then `short`. Splitting them exists to stop a long-running job from blocking a quick one: a backup import sitting in `long` can't make a password-reset email in `default` wait behind it, because the email has its own worker free to pick it up. `long-worker` still services `default`/`short` when `long` is empty, so idle capacity isn't wasted, but only when nothing on its own priority queue is waiting.

### Why a queued job survives a stop [#why-a-queued-job-survives-a-stop]

The queue itself lives in its own Redis container, on a volume that neither a stop nor a plain restart ever touches. A job that's already enqueued and waiting for a worker is still there when the bench comes back; stopping a bench empties nothing.

That same Redis also carries realtime updates, not only the queue, so moving the job queue to an external Redis server takes socketio's realtime channel with it too. A queue migration is never "just the queue" for that reason.

## The scheduler [#the-scheduler]

Frappe apps declare scheduled events in their own code (hourly, daily, cron expressions); the scheduler container's only job is checking what's due and enqueuing it onto the same RQ queues the short/long workers already serve. It never runs a job itself, which is why pausing it stops emails and backups from being *scheduled*, not from being processed once they're already enqueued.

Because a paused scheduler silently stops all of that, fmx treats it as something worth noticing rather than a quiet no-op: a restart, update or stop pauses it deliberately as a safety measure alongside maintenance mode, and a scheduler left paused with no fmx command actually holding the bench is reported as a leftover rather than left to go unnoticed.

Adding a site to a running bench recreates `schedule` too, named explicitly alongside `nginx` (whose own `depends_on` on `frappe` and `socketio` pulls those two along in the same recreate): all three carry the new site's hostname in their `extra_hosts`, and only a recreated container picks up a changed one. Left out, the scheduler would go on enqueuing jobs that resolve every OTHER site's domain but the one just added. The worker tier is not part of this recreate; a site add does not touch it.

## Worker concurrency [#worker-concurrency]

How many RQ processes run inside a worker container is read once, at container startup, by the process supervisor managing it. That's why changing it needs the worker containers recreated, not merely restarted: a plain restart only restarts the process inside the same container, and the container was already told how many processes to run when it was created.

`fmx update --reconfigure-workers` regenerates `docker-compose.workers.yml` from the bench config every time it runs, whether or not any setting actually changed; only the queue containers whose own supervisor config actually moved get recreated.

The order matters more than it looks: `fmx update` writes each worker's supervisor config before it recreates the containers, not after. A container started against the old config comes up with the old answer and only picks up the new one when its supervisor next reloads, which is why an update that also moved redis or changed the restart policy could leave the workers idle for up to five minutes while the queue filled.

## See also [#see-also]

- [Draining and pausing jobs](/understand/draining-and-pausing-jobs): what happens to a job already running when you stop, restart or deploy
- [Custom worker queues](/lookup/configuration/bench-basics): the exact config shape and validation rules
- [Inside the bench container](/lookup/bench-container): in-container restart and queue-status commands