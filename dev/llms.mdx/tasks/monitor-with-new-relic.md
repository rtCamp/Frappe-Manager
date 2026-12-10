# Monitoring with New Relic (/tasks/monitor-with-new-relic)

Wrap the production web process with the New Relic agent:

```bash
fmx telemetry enable mybench newrelic --license-key YOUR_INGEST_KEY
```

Check it is actually reporting:

```bash
fmx telemetry status mybench
```

`reporting` is only true when the bench has both the enabled flag and a stored key; either one alone sends nothing.

## Before you start [#before-you-start]

Only the `prod` web process can report to New Relic APM: the agent is wired into the Gunicorn wrapper, and a `dev` bench's `bench serve` never sees it. Works on both runtimes. Enabling recreates the `frappe` container to apply the wrapper, since a container keeps the environment it was created with, so the bench is briefly unavailable during the recreate, the same as switching environments.

## Rotating the ingest key [#rotate-the-ingest-key]

```bash
fmx telemetry enable mybench newrelic --license-key NEW_KEY
```

Passing `--license-key` again overwrites the stored one. The key reaches the agent through the container environment rather than being written into `newrelic.ini`, so rotating it is one command and needs no file edits. Once a key is stored, `fmx telemetry enable mybench newrelic` on its own reuses it, so re-enabling after a disable asks for nothing.

## Turning it off [#turn-it-off]

```bash
fmx telemetry disable mybench newrelic
```

This stops the wrapping and drops the key from the compose file, but nothing on disk is deleted: the recorded key stays in `bench_config.toml`, and `config/newrelic.ini` keeps any tuning you added, so re-enabling later needs no arguments.

## Tuning the agent's own config [#tuning-the-agents-own-config]

`config/newrelic.ini` is seeded once, on the first enable, and is yours after that: fmx never rewrites it unless you ask. Edit it directly for app naming, distributed tracing or any other New Relic setting.

To discard your edits and go back to fmx's generated file:

```bash
fmx telemetry enable mybench newrelic --force-config
```

## Monitoring from the moment a bench is created [#monitoring-a-bench-from-the-moment-it-is-created]

There are no monitoring flags on `fmx create` itself; APM is a subsystem with its own lifecycle on `fmx telemetry`. A bench can still start out monitored by passing the table through create-time config:

```bash
fmx create shop/erp.localhost --config 'telemetry.newrelic={enabled=true,license_key="KEY"}'
```

## If it does not work [#if-it-does-not-work]

| Symptom | Cause | Fix |
|---|---|---|
| `fmx telemetry enable` refuses with a parameter error | No `--license-key` passed, and none already stored | Pass `--license-key` the first time |
| `fmx create --config 'telemetry.newrelic=...'` is refused | `enabled = true` with no `license_key` in the same table | Add `license_key` to the config, or enable it afterwards with `fmx telemetry enable` |
| `fmx telemetry status` reports not reporting right after you ran enable | Only one of the enabled flag or the stored key is set; fmx writes both only when both are given together | Re-run `fmx telemetry enable mybench newrelic --license-key KEY` with the key included |
| The web process refuses to start | `newrelic.ini` is missing while the container still has the New Relic env vars set | `fmx telemetry enable mybench newrelic --force-config` to re-seed it |

See [`fmx telemetry`](/lookup/commands/telemetry) for the full flag list, and [Environments](/understand/environments) for where the Gunicorn wrapper this agent attaches to comes from.