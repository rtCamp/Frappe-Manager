# fmx jobs (/lookup/commands/jobs)

Pause and resume a bench's background job processing (RQ workers)

## Usage [#usage]

```console
$ fmx jobs COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx jobs pause`](#fmx-jobs-pause) | Suspend a bench's background job processing until 'fmx jobs resume' runs |
| [`fmx jobs resume`](#fmx-jobs-resume) | Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again |

## `fmx jobs pause` [#fmx-jobs-pause]

### Usage [#usage_1]

```console
$ fmx jobs pause BENCH [OPTIONS]
```

Suspend a bench's background job processing until 'fmx jobs resume' runs

Nothing already running is interrupted -- suspending only blocks new jobs from starting. Frappe's scheduler, emails and backups all go through this same queue, so all of them stop too. The pause is recorded on the bench and survives 'fmx stop'/'fmx start'; 'fmx info' shows it until 'fmx jobs resume' lifts it.

### Examples [#examples]

#### Pause background jobs [#pause-background-jobs]

Waits for in-flight RQ jobs first; nothing new starts until 'fmx jobs resume'.

```bash
fmx jobs pause mybench
```

#### Check whether the pause actually waited for in-flight jobs, as data [#check-whether-the-pause-actually-waited-for-in-flight-jobs-as-data]

drained comes back false and in_flight is left out entirely -- --no-drain never confirms the queue is idle, so the next command cannot assume zero.

```bash
fmx jobs pause mybench --no-drain --json
```

#### Pause without waiting for in-flight jobs [#pause-without-waiting-for-in-flight-jobs]

Already-running job(s) keep going on their own; only new ones are blocked.

```bash
fmx jobs pause mybench --no-drain
```

### Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

### Options [#options]

<OptionList>
<Option flag="--drain/--no-drain" default="true">
Wait for in-flight RQ jobs to finish before returning; --no-drain pauses immediately and leaves them to finish on their own.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## `fmx jobs resume` [#fmx-jobs-resume]

### Usage [#usage_2]

```console
$ fmx jobs resume BENCH [OPTIONS]
```

Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again

### Examples [#examples_1]

#### Resume background jobs [#resume-background-jobs]

```bash
fmx jobs resume mybench
```

#### Check whether the resume lifted a recorded pause or a leftover suspend, as data [#check-whether-the-resume-lifted-a-recorded-pause-or-a-leftover-suspend-as-data]

was_paused_by is leftover when nothing recorded the suspend -- a killed 'fmx jobs pause' or a parked switch that already let go of it.

```bash
fmx jobs resume mybench --json
```

### Arguments [#arguments_1]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

### Options [#options_1]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>