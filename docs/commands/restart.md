# `fmx restart`

Restart bench services: web and workers by default, redis and nginx on request.

Workers drain first: fmx waits up to \[workers].drain_timeout for in-flight jobs, and rather than kill a job that overruns it resumes the workers and aborts the restart before any service is touched. --no-drain skips the wait and interrupts running jobs, --force kills everything fast, and a run naming --service skips the drain as well.

Restart bounces what is already running, and a stopped bench is fmx start's job: unlike a restart, start also reconciles the bench nginx config and the global proxy entry.

**Usage**:

```console
$ fmx restart BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on. Omit to pick from the benches you have.

**Options**:

* `--web`: Restart the web tier (frappe and socketio).  [default: true]
* `--workers`: Restart the worker tier (schedule and the RQ workers).  [default: true]
* `--redis`: Restart redis too; this briefly disconnects every consumer.  [default: false]
* `--nginx`: Restart the bench nginx service, e.g. after a proxy or TLS config change.  [default: false]
* `--recreate`: Replace the containers (compose up --force-recreate) instead of restarting the supervisor processes inside them: the only way a new image pulled under the same tag, or a compose/env change, actually takes effect. Slower, and every consumer of the restarted service reconnects. The bench nginx is restarted with them, because it resolves its upstreams once and caches the addresses a recreate changes.  [default: false]
* `--force`: Kill everything fast instead of restarting it gracefully. Implies --no-drain; conflicts with --drain and --rolling.  [default: false]
* `--rolling`: Recreates the web tier on the current image tag with the old replica running until the new one is healthy, then drains it before removing it -- minimises the request-drop window rather than closing it (about one request per swap under continuous load). Image benches only, web-only, so it conflicts with --redis, --nginx and --no-web. For zero loss, use a maintenance window instead.  [default: false]
* `--drain/--no-drain`: Wait for in-flight RQ jobs before restarting workers, and abort the restart if they outlast \[workers].drain_timeout.  [default: true]
* `--service TEXT`: Restart only the named service (repeatable); overrides the group flags and skips the drain.
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

## Examples

### Restart web and workers

```bash
fmx restart mybench
```

### Restart workers only

```bash
fmx restart mybench --workers --no-web
```

### Restart without waiting for in-flight jobs

Interrupted; RQ marks the job failed (or retries it) within about 10 minutes.

```bash
fmx restart mybench --no-drain
```

### Restart one service

Repeatable, and it skips the drain.

```bash
fmx restart mybench --service socketio
```

### Rolling web restart

```bash
fmx restart mybench --rolling
```

## See also

- [fmx: in-container services](../guides/fmx.md)
