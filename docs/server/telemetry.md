# Monitoring with New Relic

Only the `prod` web process can report to New Relic APM: the agent is wired into the Gunicorn wrapper, and a `dev` bench's `bench serve` never sees it. Works on both runtimes.

## Turn it on

```bash
fmx telemetry enable mybench newrelic --license-key YOUR_INGEST_KEY
```

A license key is required the first time. Enabling wraps the web process with the New Relic agent and recreates the `frappe` container to apply it, since a container keeps the environment it was created with. The bench is briefly unavailable during the recreate, the same as switching environments.

## Check what is actually reporting

```bash
fmx telemetry status mybench
```

`reporting` is only true when the bench has both the enabled flag and a stored key; either one alone sends nothing.

## Rotate the ingest key

```bash
fmx telemetry enable mybench newrelic --license-key NEW_KEY
```

Passing `--license-key` again overwrites the stored one. The key reaches the agent through the container environment rather than being written into `newrelic.ini`, so rotating it is one command and needs no file edits.

Once a key is stored, `fmx telemetry enable mybench newrelic` on its own reuses it, so re-enabling after a disable asks for nothing.

## Turn it off

```bash
fmx telemetry disable mybench newrelic
```

This stops the wrapping and drops the key from the compose file, but nothing on disk is deleted: the recorded key stays in `bench_config.toml`, and `config/newrelic.ini` keeps any tuning you added, so re-enabling later needs no arguments.

## Tuning the agent's own config

`config/newrelic.ini` is seeded once, on the first enable, and is yours after that: fmx never rewrites it unless you ask. Edit it directly for app naming, distributed tracing or any other New Relic setting.

To discard your edits and go back to fmx's generated file:

```bash
fmx telemetry enable mybench newrelic --force-config
```

## Monitoring a bench from the moment it is created

There are no monitoring flags on `fmx create` itself; APM is a subsystem with its own lifecycle on `fmx telemetry`. A bench can still start out monitored by passing the table through create-time config:

```bash
fmx create mybench --config 'telemetry.newrelic={enabled=true,license_key="KEY"}'
```

## See also

- [`fmx telemetry` reference](../commands/telemetry.md): full flag list for enable, disable and status
- [`[telemetry.newrelic]` reference](../reference/configuration/state.md#telemetry-newrelic): the stored config keys
- [Environments](../concepts/environments.md): where the Gunicorn wrapper this agent attaches to comes from
