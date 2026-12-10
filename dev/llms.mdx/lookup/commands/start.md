# fmx start (/lookup/commands/start)

## Usage [#usage]

```console
$ fmx start BENCH
```

Start what is stopped, from the files as they are, and nothing else.

Every start refreshes the bench's own nginx config and its entry in the global proxy, so a bench that predates a change fmx makes there heals by being started. It does NOT rewrite the supervisord config, common_site_config.json or the workers compose file, and it never recreates a container whose compose file has drifted -- not even a stopped one, and not on an already-running bench: a mismatch is reported, naming the command that applies it. Those are 'fmx update' (config rewrites) and 'fmx restart --recreate' (replacing containers), both of which plan, confirm and drain.

## Examples [#examples]

### Start a bench [#start-a-bench]

```bash
fmx start mybench
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>