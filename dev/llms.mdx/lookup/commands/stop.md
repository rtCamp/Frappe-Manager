# fmx stop (/lookup/commands/stop)

## Usage [#usage]

```console
$ fmx stop BENCH [OPTIONS]
```

Stop a bench's containers, admin tools and workers.

In-flight background jobs are waited for first: a container stop gives a running job ten seconds and then kills it, which leaves the job recorded as still running with nothing to finish it until the bench starts again — RQ's own cleanup only runs from a live worker, and none exists while every container is down. If they outlast \[workers].drain_timeout the bench is left running and nothing is stopped, so the stop can be retried; --no-drain stops immediately and interrupts them.

Nothing is deleted; fmx start brings the bench back.

## Examples [#examples]

### Stop a bench [#stop-a-bench]

Waits for in-flight RQ jobs first.

```bash
fmx stop mybench
```

### Stop now, interrupting running jobs [#stop-now-interrupting-running-jobs]

```bash
fmx stop mybench --no-drain
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--drain/--no-drain" default="true">
Wait for in-flight RQ jobs before stopping the workers, and abort the stop if they outlast \[workers].drain_timeout; --no-drain interrupts them instead.
</Option>
</OptionList>