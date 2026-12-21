# fmx telemetry (/lookup/commands/telemetry)

Manage a bench's telemetry (APM) backends

## Usage [#usage]

```console
$ fmx telemetry COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx telemetry enable`](#fmx-telemetry-enable) | Turn on APM reporting for a bench |
| [`fmx telemetry disable`](#fmx-telemetry-disable) | Turn off APM reporting for a bench |
| [`fmx telemetry status`](#fmx-telemetry-status) | Report which APM providers are configured on a bench and whether they are reporting |

## `fmx telemetry enable` [#fmx-telemetry-enable]

### Usage [#usage_1]

```console
$ fmx telemetry enable BENCH PROVIDER [OPTIONS]
```

Turn on APM reporting for a bench

The license key is recorded in bench_config.toml and passed to the agent through the container environment, so a key rotation is just this command again with the new key.

The agent's own config file (config/newrelic.ini) is seeded once and then yours: fmx never rewrites it, so a disable/enable cycle keeps your tuning. Use --force-config to take fmx's generated version back.

### Examples [#examples]

#### Start reporting to NewRelic [#start-reporting-to-newrelic]

Recreates the frappe container so the web process starts under the agent.

```bash
fmx telemetry enable mybench newrelic --license-key YOUR_INGEST_KEY
```

#### Check whether it actually reports anything, as data [#check-whether-it-actually-reports-anything-as-data]

enabled, app_name (when fm can read newrelic.ini) and whether a license_key is recorded -- never its value.

```bash
fmx telemetry enable mybench newrelic --json
```

#### Re-enable after a disable, reusing the stored key [#re-enable-after-a-disable-reusing-the-stored-key]

Your edits to config/newrelic.ini are kept.

```bash
fmx telemetry enable mybench newrelic
```

#### Rotate the ingest key [#rotate-the-ingest-key]

```bash
fmx telemetry enable mybench newrelic --license-key NEW_KEY
```

#### Throw away local agent tuning and restore fmx's generated newrelic.ini [#throw-away-local-agent-tuning-and-restore-fmxs-generated-newrelicini]

```bash
fmx telemetry enable mybench newrelic --force-config
```

### Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>

<Arg name="PROVIDER">
APM backend to enable.
</Arg>
</ArgList>

### Options [#options]

<OptionList>
<Option flag="--license-key" placeholder="TEXT">
Ingest license key for the provider. Required the first time; reused from bench_config.toml afterwards.
</Option>

<Option flag="--force-config" default="false">
Overwrite the provider's on-disk agent config with fmx's generated one, discarding local edits.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## `fmx telemetry disable` [#fmx-telemetry-disable]

### Usage [#usage_2]

```console
$ fmx telemetry disable BENCH PROVIDER [OPTIONS]
```

Turn off APM reporting for a bench

The web process is recreated without the agent, and the provider's license key is removed from the compose file. Nothing on disk is deleted: the recorded key stays in bench_config.toml and the agent's config file keeps your tuning, so re-enabling needs no arguments. Sweep an orphaned agent config with fmx prune.

### Examples [#examples_1]

#### Stop reporting to NewRelic [#stop-reporting-to-newrelic]

The stored license key and your config/newrelic.ini are kept, so enabling again is one command.

```bash
fmx telemetry disable mybench newrelic
```

#### Check whether it actually stopped reporting, as data [#check-whether-it-actually-stopped-reporting-as-data]

enabled comes back false; the recorded license_key and app_name are untouched, so re-enabling needs no arguments.

```bash
fmx telemetry disable mybench newrelic --json
```

#### Does not touch any other bench [#does-not-touch-any-other-bench]

Disabling is per bench, not host-wide: a second bench with NewRelic enabled keeps reporting until you run this against it by name too.

```bash
fmx telemetry disable otherbench newrelic
```

### Arguments [#arguments_1]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>

<Arg name="PROVIDER">
APM backend to disable.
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

## `fmx telemetry status` [#fmx-telemetry-status]

### Usage [#usage_3]

```console
$ fmx telemetry status BENCH [OPTIONS]
```

Report which APM providers are configured on a bench and whether they are reporting

A provider needs both a stored license key and the enabled flag to report; either alone is shown as not reporting, because the web process falls back to plain Gunicorn.

### Examples [#examples_2]

#### Show APM state for a bench [#show-apm-state-for-a-bench]

Whether this bench reports to NewRelic, and whether a licence key is recorded -- never the key itself.

```bash
fmx telemetry status mybench
```

#### Check one bench, not the whole host [#check-one-bench-not-the-whole-host]

There is no host-wide APM switch: every bench records and reports its own newrelic state independently, so this only ever answers for otherbench -- a second bench reporting to NewRelic needs its own fmx telemetry status.

```bash
fmx telemetry status otherbench --json
```

### Arguments [#arguments_2]

<ArgList>
<Arg name="BENCH">
Bench to act on. Omit to pick from the benches you have.
</Arg>
</ArgList>

### Options [#options_2]

<OptionList>
<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>