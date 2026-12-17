# Inside the bench container (/lookup/bench-container)

`fmx` names two different programs. On your machine it is the host CLI. Inside a bench container (via `fmx shell`) it is a separate, much smaller service manager that controls the supervisor-run processes (web, workers, scheduler, socket server). Every `fmx ...` command on this page is the in-container one, run after `fmx shell`.

```
Your terminal
    │  fmx (host CLI)
    ▼
frappe container
    │  fmx (in-container service manager)
    ▼
supervisord → frappe · short-worker · long-worker · schedule · socketio
```

```bash
# from your machine: first fmx is host CLI, second is in-container
fmx shell mybench -c "fmx status"
# or open the shell first
fmx shell mybench
# then run the in-container fmx directly; it's already on PATH
fmx status
```

## Services it controls [#services-fmx-controls]

| Name | What it is |
|---|---|
| `frappe` | Gunicorn web server |
| `short-worker` | RQ worker, short background jobs |
| `long-worker` | RQ worker, long-running jobs |
| `schedule` | Frappe scheduler |
| `socketio` | Socket.IO server |

## `fmx status` [#fmx-status-see-what-is-running]

| Form | Shows |
|---|---|
| `fmx status` | supervisor state of every service, live RQ: suspend flag, queue depths, registered workers |
| `fmx status --verbose` | adds PID, uptime, current job per worker, queue assignments |

## `fmx start` [#fmx-start-start-services]

```bash
fmx start                            # everything
fmx start schedule                   # one service
fmx start short-worker -p short-worker_1   # one process instance
```

## `fmx stop` [#fmx-stop-stop-services]

```bash
# everything; workers get a grace window
fmx stop
# workers only, web stays up
fmx stop short-worker long-worker
# one process instance
fmx stop long-worker -p long-worker_1
# longer grace window
fmx stop long-worker --worker-kill-timeout 30 --worker-kill-poll 2
```

| Fact | Detail |
|---|---|
| `frappe`, `schedule`, `socketio` | stop immediately |
| Workers, default | each sent SIGINT (RQ warm shutdown), force-killed via supervisor past `--worker-kill-timeout` (default matches [`[workers].kill_timeout`](/lookup/configuration/deploy#workers)), polled every `--worker-kill-poll` ([`kill_poll`](/lookup/configuration/deploy#workers)). A job outlasting the window is interrupted |
| `--drain-workers` | opt-in: sets a Redis suspend flag, waits for every worker to finish its current job first. Unbounded wait by default; idle longer than `--skip-stale-timeout` (matches [`stale_timeout`](/lookup/configuration/deploy#workers)) is skipped as stale. Wait timing out resumes workers and aborts instead of stopping mid-job |
| `--drain-workers --drain-workers-timeout 600` | bound the wait instead of unbounded |
| `--drain-workers --drain-workers-poll 10` | poll less often (default every 5s) |

## `fmx restart` [#fmx-restart-restart-services]

The most-used command: stops then starts the targeted services in parallel. **Draining is the default.**

| Mode | Command | Behavior |
|---|---|---|
| Safe (default) | `fmx restart` | workers stop taking new jobs, fmx waits for in-flight jobs (bounded 300s, `--drain-workers-timeout` tunes it, `0` = indefinite), then restarts. A job outlasting the deadline aborts the restart instead of being interrupted. Idle workers past `--skip-stale-timeout` (15s) are skipped |
| Fast (dev) | `fmx restart --no-drain-workers` | skips the drain: SIGINT, then supervisor stop if still running. Any in-flight job may be interrupted |
| With DB migration | `fmx restart --migrate` | suspend workers → wait for in-flight jobs → `bench migrate` (override with `--migrate-command`) → restart all. A failed migration aborts and starts back whatever it had stopped |
| With maintenance page | `fmx restart --migrate --maintenance-mode drain --maintenance-mode migrate` | as above, plus `maintenance_mode=1` in `common_site_config.json` per phase; always cleared on completion, even on a crash |
| Specific services only | `fmx restart short-worker long-worker` | leaves web and socketio running |
| Kill window, no-drain path only | `fmx restart --no-drain-workers --worker-kill-timeout 30 --worker-kill-poll 2` | with a drain, workers stop through supervisor and these two flags do nothing |

<Callout type="info" title="The host and in-container restart share one drain guarantee">
`fmx restart BENCH` on the host owns the drain (suspends workers through fmx's RQ controller, waits up to [`[workers].drain_timeout`](/lookup/configuration/deploy#workers), aborts rather than kill an outlasting job), then calls the in-container fmx with `--no-drain-workers` so nothing waits twice. Run in-container yourself and you get the same drain, same default, scoped to that container; the suspend flag lives in Redis, so a worker restarted mid-drain comes back suspended until resume. The same gate guards `fmx switch`.
</Callout>

## `fmx rq`: manage RQ workers directly [#fmx-rq-manage-rq-workers-directly]

```bash
fmx rq suspend           # stop workers picking up new jobs
fmx rq status            # suspend state and queue depths
fmx rq status --verbose  # active job per worker
fmx rq resume            # workers process again immediately
```

<Callout type="idea" title="Suspend before a manual SQL migration or app patch">
So no background job touches the database while you're making changes.
</Callout>

## Global options [#global-options]

| Flag | Description |
|---|---|
| `--verbose` / `-v` | more detail in status output |
| `--debug` | full stack traces on errors |
| `--version` | print fmx version |

## Where it comes from [#where-the-in-container-fmx-comes-from]

| Fact | Detail |
|---|---|
| Built into | the `ghcr.io/rtcamp/frappe-manager-frappe` image; not installed separately |
| Source | `Docker/frappe/fmx/` in the repository |
| Transport | Unix socket at `/fm-sockets/{service}.sock`; the `fm-sockets` Docker volume is shared across the bench's containers so any of them can drive supervisor through it |

## VS Code integration [#vs-code-integration]

`fmx code mybench`'s generated `.vscode/tasks.json` includes an `fm-kill-port` task (on an `--editor zed` run the same commands are the `build` step of `.zed/debug.json`'s web configuration):

```bash
fmx stop frappe && sleep 2
```

Stops Gunicorn before the VS Code debugger attaches, since the debugger needs to bind port 80 itself.

**See also:** [Workspace layout](/lookup/workspace), [Background jobs and workers](/understand/background-jobs)