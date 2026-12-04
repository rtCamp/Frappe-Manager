# Inside the bench container

`fmx` names two different programs. On your machine it is the host CLI you install. Inside a bench container (after `fmx shell`) it is a separate, much smaller in-container service manager, built into every bench image, that controls the supervisord-run processes: the web server, workers, scheduler, and socket server. Nothing below runs unless you are inside the container; every `fmx ...` on this page is the in-container one.

!!! note "Telling them apart"
    Typing on your own machine: host CLI. Inside a bench via `fmx shell`: in-container service manager. Source: the host CLI is `pyproject.toml`'s entry point; the in-container one lives at `Docker/frappe/fmx/` and shares nothing with it beyond the name.

```bash
fmx shell mybench -c "fmx status"   # from the host, one-shot
fmx shell mybench && fmx status     # or an interactive shell, then run it directly
```

## Services it controls

| Name | What it is |
|---|---|
| `frappe` | Gunicorn web server (serves HTTP requests) |
| `short-worker` | RQ worker for short background jobs |
| `long-worker` | RQ worker for long-running jobs |
| `schedule` | Frappe scheduler (triggers recurring tasks) |
| `socketio` | Socket.IO server (realtime / desk notifications) |

## Commands

| Command | Does |
|---|---|
| [`fmx status`](#fmx-status) | Supervisor state and live RQ worker status |
| [`fmx start [SERVICE...]`](#fmx-start) | Start everything, or named services/process instances |
| [`fmx stop [SERVICE...]`](#fmx-stop) | Stop everything, or named services/process instances |
| [`fmx restart [SERVICE...]`](#fmx-restart) | Stop then start, draining workers by default |
| [`fmx rq {suspend,resume,status}`](#fmx-rq) | Pause/resume RQ intake without restarting anything |

### `fmx status` {#fmx-status}

```bash
fmx status             # supervisor state + suspend flag + queue depths
fmx status --verbose    # + PID, uptime, current job per worker, queue assignments
```

---

### `fmx start` {#fmx-start}

```bash
fmx start                              # everything
fmx start schedule                     # one service
fmx start short-worker -p short-worker_1   # one process instance within a service
```

---

### `fmx stop` {#fmx-stop}

```bash
fmx stop                                        # everything; workers get a grace window (below)
fmx stop short-worker long-worker               # workers only, web stays up
fmx stop long-worker -p long-worker_1           # one process instance
fmx stop long-worker --worker-kill-timeout 30 --worker-kill-poll 2   # longer grace window
fmx stop --drain-workers                        # wait for in-flight jobs first (unbounded by default)
fmx stop --drain-workers --drain-workers-timeout 600   # bound the wait
fmx stop --drain-workers --drain-workers-poll 10       # poll less often
```

| Flag | Default | Effect |
|---|---|---|
| `--worker-kill-timeout` | 15s | Grace window after SIGUSR1 before a supervisor force-kill. A job outlasting it is interrupted. |
| `--worker-kill-poll` | 3s | Poll interval while waiting out the above. |
| `--drain-workers` | off | Suspend intake first and wait for in-flight jobs to finish before stopping. Unbounded unless `--drain-workers-timeout` is set; a worker idle past `--skip-stale-timeout` (15s) is skipped rather than block the wait. If the wait runs out, fmx resumes the workers and aborts instead of stopping mid-job. |
| `--drain-workers-timeout` | unbounded | Caps the `--drain-workers` wait. |
| `--drain-workers-poll` | 5s | Poll interval for `--drain-workers`. |

Non-worker services (`frappe`, `schedule`, `socketio`) stop immediately; the grace window above applies to workers only.

---

### `fmx restart` {#fmx-restart}

Draining is the default: workers stop accepting new jobs, fmx waits for in-flight jobs (bounded at 300s via `--drain-workers-timeout`, `0` for unbounded), then restarts. A wait that runs out resumes the workers and aborts the restart.

```bash
fmx restart                                            # safe (default): drains first
fmx restart --no-drain-workers                         # fast: SIGUSR1 then supervisor-stop, may interrupt a job
fmx restart short-worker long-worker                    # named services only
fmx restart --migrate                                   # drain, wait, bench migrate, restart
fmx restart --migrate --maintenance-mode drain --maintenance-mode migrate   # + Frappe's maintenance page for each phase
fmx restart --no-drain-workers --worker-kill-timeout 30 --worker-kill-poll 2   # tune the kill window (ignored under drain)
```

`--migrate-command` overrides the `bench migrate` call; a failure aborts the flow and restores whatever was stopped. For why the host-level `fmx restart` and this in-container one share the same 300s drain default without waiting twice, see [How a switch works](../../deploy/pipeline.md#the-maintenance-window).

---

### `fmx rq` {#fmx-rq}

```bash
fmx rq suspend          # stop picking up new jobs, without restarting anything
fmx rq status            # suspend state + queue depths
fmx rq status --verbose  # + active job per worker
fmx rq resume            # resume immediately
```

Use `fmx rq suspend` before a manual SQL migration or patching a custom app, so no background job touches the database while you work.

## Global options

| Flag | Description |
|---|---|
| `--verbose` / `-v` | More detail in status output |
| `--debug` | Show full stack traces on errors |
| `--version` | Print fmx version |

## Implementation notes

The in-container service manager ships inside `ghcr.io/rtcamp/frappe-manager-frappe`; nothing to install separately. It talks to each supervisor instance over a Unix socket at `/fm-sockets/{service}.sock`, shared across the bench's containers on the `fm-sockets` volume.

`fmx code mybench`'s generated `.vscode/tasks.json` runs `fmx stop frappe && sleep 2` (the host-level `fmx stop`) before the debugger attaches, so the debugger can bind port 80 itself.

**See also:** [`fmx restart`](../../commands/restart.md) (the host-level command), [How a switch works](../../deploy/pipeline.md) (why draining exists), [Background jobs](../../concepts/background-jobs.md)
