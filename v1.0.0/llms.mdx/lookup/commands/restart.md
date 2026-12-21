# fmx restart (/lookup/commands/restart)

## Usage [#usage]

```console
$ fmx restart BENCH [OPTIONS]
```

Restart bench services: web and workers by default, redis and nginx on request

Workers drain first: fmx waits up to \[workers].drain_timeout for in-flight jobs, and rather than kill a job that overruns it resumes the workers and aborts the restart before any service is touched. --no-drain skips the wait and interrupts running jobs, --force kills everything fast, and a run naming --service skips the drain as well.

Restart bounces what is already running, and a stopped bench is fmx start's job: unlike a restart, start also reconciles the bench nginx config and the global proxy entry.

## Examples [#examples]

### Restart web and workers [#restart-web-and-workers]

```bash
fmx restart mybench
```

### Restart workers only [#restart-workers-only]

```bash
fmx restart mybench --workers --no-web
```

### Restart without waiting for in-flight jobs [#restart-without-waiting-for-in-flight-jobs]

Interrupted; RQ marks the job failed (or retries it) within about 10 minutes.

```bash
fmx restart mybench --no-drain
```

### Restart one service [#restart-one-service]

Repeatable, and it skips the drain.

```bash
fmx restart mybench --service socketio
```

### Rolling web restart [#rolling-web-restart]

```bash
fmx restart mybench --rolling
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--web" default="true">
Restart the web tier (frappe and socketio).
</Option>

<Option flag="--workers" default="true">
Restart the worker tier (schedule and the RQ workers).
</Option>

<Option flag="--redis" default="false">
Restart redis too; this briefly disconnects every consumer.
</Option>

<Option flag="--nginx" default="false">
Restart the bench nginx service, e.g. after a proxy or TLS config change.
</Option>

<Option flag="--recreate" default="false">
Replace the containers (compose up --force-recreate) instead of restarting the supervisor processes inside them: the only way a new image pulled under the same tag, or a compose/env change, actually takes effect. Slower, and every consumer of the restarted service reconnects. The bench nginx is restarted with them, because it resolves its upstreams once and caches the addresses a recreate changes.
</Option>

<Option flag="--force" default="false">
Kill everything fast instead of restarting it gracefully. Implies --no-drain; conflicts with --drain and --rolling.
</Option>

<Option flag="--rolling" default="false">
Recreates the web tier on the current image tag with the old replica running until the new one is healthy, then drains it before removing it -- minimises the request-drop window rather than closing it (about one request per swap under continuous load). Image benches only, web-only, so it conflicts with --redis, --nginx and --no-web. For zero loss, use a maintenance window instead.
</Option>

<Option flag="--drain/--no-drain" default="true">
Wait for in-flight RQ jobs before restarting workers, and abort the restart if they outlast \[workers].drain_timeout.
</Option>

<Option flag="--service" placeholder="SERVICE">
Restart only the named service (repeatable); overrides the group flags and skips the drain.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## See also [#see-also]

- [Inside the bench container](/lookup/bench-container)