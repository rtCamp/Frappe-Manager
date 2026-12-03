# `fmx jobs`

Pause and resume a bench's background job processing (RQ workers).

**Usage**:

```console
$ fmx jobs COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx jobs pause`](#fmx-jobs-pause) | Suspend a bench's background job processing until 'fmx jobs resume' runs. |
| [`fmx jobs resume`](#fmx-jobs-resume) | Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again. |

## `fmx jobs pause`

Suspend a bench's background job processing until 'fmx jobs resume' runs.

Nothing already running is interrupted -- suspending only blocks new jobs from starting. Frappe's scheduler, emails and backups all go through this same queue, so all of them stop too. The pause is recorded on the bench and survives 'fmx stop'/'fmx start'; every other bench-mutating command reports it as a leftover until 'fmx jobs resume' lifts it.

**Usage**:

```console
$ fmx jobs pause BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on. Omit to pick from the benches you have.

**Options**:

* `--drain/--no-drain`: Wait for in-flight RQ jobs to finish before returning; --no-drain pauses immediately and leaves them to finish on their own.  [default: true]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Pause background jobs

Waits for in-flight RQ jobs first; nothing new starts until 'fmx jobs resume'.

```bash
fmx jobs pause mybench
```

#### Check whether the pause actually waited for in-flight jobs, as data

drained comes back false and in_flight is left out entirely -- --no-drain never confirms the queue is idle, so the next command cannot assume zero.

```bash
fmx jobs pause mybench --no-drain --json
```

#### Pause without waiting for in-flight jobs

Already-running job(s) keep going on their own; only new ones are blocked.

```bash
fmx jobs pause mybench --no-drain
```

## `fmx jobs resume`

Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again.

**Usage**:

```console
$ fmx jobs resume BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on. Omit to pick from the benches you have.

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Resume background jobs

```bash
fmx jobs resume mybench
```

#### Check whether the resume lifted a recorded pause or a leftover suspend, as data

was_paused_by is leftover when nothing recorded the suspend -- a killed 'fmx jobs pause' or a parked switch that already let go of it.

```bash
fmx jobs resume mybench --json
```
