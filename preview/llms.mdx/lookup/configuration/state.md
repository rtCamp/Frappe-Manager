# Deploy history and other bench settings (/lookup/configuration/state)

Continuing `~/frappe/benches/<benchname>/bench_config.toml`: the deploy-history ledger fmx writes itself, per-bench pruning, the schema version, and NewRelic telemetry.

### `[deployments]` [#deployments]

<PropertyMeta fileKey="`[deployments]`, `[deployments.current]`, `[deployments.previous]`, `[deployments.in_progress]` + `[[deployments.history]]`" />

Image deploy state, managed by `fmx switch`; do not edit.

`[deployments]` holds `last_at` (the timestamp of the last successful deploy) plus one `Deployment` record shape reused three times: `current`, `previous` and every `history` row carry the same fields, so a bench that deployed one image twice is not ambiguous the way matching by image string used to be.

`deployed_at` is the record's identity; there is no separate id field. A fourth, different record, `[deployments.in_progress]`, appears only while a switch is parked: see [below](#deployments-in-progress).

| Key | Default | Meaning |
|---|---|---|
| `app_image` | required | App image deployed (full reference, e.g. `repo:tag`) |
| `app_digest` | optional | Registry digest fm read from the daemon right after this deploy (full reference, e.g. `repo@sha256:...`). Absent on records from before fm recorded this, or on an image that was never pushed; `fmx switch --previous` prefers it over `app_image` when the daemon can still resolve it, since a moving tag can point at different bytes by the time a rollback runs |
| `nginx_image` | optional | Its nginx companion image (full reference). Stamped by `fmx bake` as an `fm.nginx.image` label on the app image it builds; `fmx migrate` backfills it on records from before this field existed |
| `deployed_at` | required | ISO timestamp of the deploy; also this record's identity |
| `migrate_status` | required | `migrated`, `skipped`, `failed`, or `rollback` |
| `backups` | optional | pre-migrate DB dumps taken during this deploy, keyed by site |
| `hook_failed` | optional | switch hook phase name(s) that failed on this committed deploy (e.g. `after_restart`); the deploy still commits and stays live, and `fmx info`'s deploys rows show it |

```toml
[deployments]
last_at = "2026-07-28T10:31:02"

[deployments.current]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
deployed_at = "2026-07-28T10:31:02"
migrate_status = "migrated"

[deployments.previous]
app_image = "local/mybench:20260721091500-def456"
nginx_image = "local/mybench-nginx:20260721091500-def456"
deployed_at = "2026-07-21T09:15:00"
migrate_status = "migrated"

[[deployments.history]]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
deployed_at = "2026-07-28T10:31:02"
migrate_status = "migrated"      # migrated | skipped | failed | rollback
backups = { "mybench.localhost" = "/home/user/frappe/benches/mybench/..." }  # pre-migrate DB dump, used by `fmx switch --previous --restore-db`
```

`fmx prune` trims old history rows and their dumps/images, keeping the newest `keep_releases` (current + previous are always safe).

#### A parked switch: `[deployments.in_progress]` [#deployments-in-progress]

Once any site's migration has started, a switch that then fails or is interrupted parks the bench instead of unwinding, holding the maintenance page and the job suspension until you resolve it. See [What "parked" means](/understand/rollback-and-parking) for what parking means and the three ways out, and [Roll back a release](/tasks/roll-back-a-release#recovering-a-parked-switch) for recovering one.

The fields fmx records while parked:

| Key | Default | Meaning |
|---|---|---|
| `app_image` | required | Target of the unfinished switch |
| `nginx_image` | optional | Its nginx companion, if resolved before the switch stopped |
| `from_image` | optional | What the bench ran when the switch began; the rollback target for `fmx switch BENCH --previous` |
| `started_at` | required | ISO 8601 UTC timestamp the switch entered its unwind window |
| `phase` | required | where the switch stopped: `prepare`, `migrate`, `swap`, `health`, or `finalize` |
| `sites` | optional | per-site migrate progress, keyed by site name; a site absent here was never started |
| `all_sites` | `false` | a custom `[switch].migrate_command` ran once for every site, so one sentinel entry stands in for all of them |
| `backup_dir` | optional | pre-migrate DB dump directory for this switch, once dumps exist |
| `restore_db_dir` | optional | directory holding the dump(s) requested via `--restore-db` for this switch, recorded the moment that restore is attempted. Separate from `backup_dir`, fmx's own insurance backup of the CURRENT database taken fresh on park/resume: this is the older dump the operator actually asked to restore. Unset either because no restore was ever requested for this park (see `restore_db_requested` below, which then falls back to `backup_dir`) or because the record predates both fields and can't tell, in which case a resume's `--restore-db` refuses rather than guess |
| `restore_db_requested` | optional | whether `--restore-db` was EVER attempted across this park's life. Unset means neither this run nor any earlier one recorded an answer, the shape of a park from before this field existed; `false` proves none ever was, so a `--restore-db` resume now falls back to `backup_dir`, its own pre-migrate snapshot; `true` is set together with `restore_db_dir` the moment a restore is attempted, and a later resume that doesn't ask for one again never resets it back |
| `backup_quiesced` | `true` | whether the dumps in `backup_dir` were taken with writes actually fenced off: `true` when the maintenance page went up (or Frappe was not running), `false` under `[switch].maintenance = never`, where the site kept serving writes while they were captured. Recorded once, at dump time, so a later resume of a parked switch, possibly with a different `--maintenance` override, still reports the original dump's guarantee rather than this run's |
| `worker_image` | optional | what the workers compose is pinned to right now, once the workers diverge from `app_image`: a rollback or abort pins them back while the record still names the target |
| `worker_nginx_image` | optional | its nginx companion, paired with `worker_image` |
| `worker_pin_set` | `false` | whether the two above were ever recorded; false means "not yet diverged", so both fall back to `app_image`/`nginx_image` rather than reading an unset `worker_image` as "no image" |
| `maintenance_recorded` | `false` | whether the switch has already recorded what it found before turning maintenance on; a retry reuses that record instead of reading fmx's own earlier writes as yours |
| `maintenance_mode_already_on` | `false` | Frappe's `maintenance_mode` was on before the switch; clearing leaves it on |
| `pause_scheduler_already_on` | `false` | `pause_scheduler` was on before the switch; clearing leaves it on |
| `allow_reads_prior_present` | `false` | the site config had `allow_reads_during_maintenance` before the switch set it to 0; when false, clearing removes the key |
| `allow_reads_prior` | optional | that earlier value, put back when maintenance is cleared |

Each entry under `sites`, `[deployments.in_progress.sites."<site>"]`, is:

| Key | Default | Meaning |
|---|---|---|
| `status` | required | `started` before this site's migrate runs, `done` once it finishes |
| `image` | required | the image whose code migrated (or is migrating) this site |

```toml
[deployments.in_progress]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
from_image = "local/mybench:20260721091500-def456"
started_at = "2026-07-28T10:31:05Z"
phase = "migrate"
all_sites = false
backup_dir = "/home/user/frappe/benches/mybench/backups/deploy-20260728103100"

[deployments.in_progress.sites."mybench.localhost"]
status = "started"
image = "local/mybench:20260728103100-abc123"
```

---

#### An unfinished site create: `[site_creation]` [#site-creation]

<PropertyMeta defaultValue="(absent)" fileKey="`[site_creation]`" />

`fmx create BENCH/SITE` (and a bench's first site) records `[site_creation]` before `new-site` runs, once the database preflight passes, and clears it as soon as the site exists, before apps install. A marker that survives means the create was killed or failed around `new-site` itself, so the site may be half made.

| Key | Default | Meaning |
|---|---|---|
| `site` | required | the site this create is adding, or the bench's first site |
| `started_at` | required | ISO 8601 UTC timestamp this create began recording |

```toml
[site_creation]
site = "b.example.com"
started_at = "2026-07-28T10:31:05Z"
```

`fmx info` and `fmx list` both show an `unfinished` row naming the half-made site. While it stands, every `fmx create` on that bench is refused, not only a rerun for the same site, and so is `fmx switch`.

**The way out:** `fmx delete BENCH/SITE` removes the site (its schema and its directory) and clears the marker; the create can then be rerun.

---

### `[prune]` (bench) [#bench-prune]

<PropertyMeta defaultValue="(absent; every key falls through to the global `[prune]` table)" fileKey="`[prune]`" />

Per-bench overrides for [`fmx prune`](/lookup/commands/prune), same keys as the [global table](/lookup/configuration/global#fm-prune): `keep_backup_sessions`, `keep_log_archives`, `rotate_logs_over`. Set only what should differ, e.g. a production bench keeping more backup history:

```toml
[prune]
keep_backup_sessions = 5
```

Release retention is not here: it predates this table as [`[switch].keep_releases`](/lookup/configuration/deploy#deploy-tables) and stays there.

---

### `[schema]` [#schema]

<PropertyMeta fileKey="`[schema]`" />

fmx version this bench was last migrated to. Managed by `fmx migrate`; do not edit.

```toml
[schema]
version = "1.0.0"
last_migration_date = "2026-04-12T14:30:45"
```

---

### `[telemetry.newrelic]` [#telemetry-newrelic]

<PropertyMeta defaultValue="(absent, NewRelic off)" fileKey="`[telemetry.newrelic]`" />

NewRelic APM for the web process. The agent is wired into the generated Gunicorn wrapper, `config/fm-web-server.sh`, so it is the `prod` web process that reports; a `dev` bench serves through `bench serve` and never loads it.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | run the web process under the NewRelic agent |
| `license_key` | (none) | NewRelic ingest license key; required whenever `enabled` is `true` |

```toml
[telemetry.newrelic]
enabled = true
license_key = "eu01xx..."
```

`[telemetry]` declares `newrelic` and is the umbrella for future backends, so an unrecognised sub-table under it is accepted, retained and reported as an unknown key, not rejected.

The table was named `[monitoring]` in the unreleased 0.20/0.21 development line and, before that, two flat top-level keys (`newrelic_enabled`, `newrelic_license_key`); the 1.0.0 migration moves either shape into `[telemetry.newrelic]` and deletes the old keys.

With both keys set, fmx seeds `workspace/frappe-bench/config/newrelic.ini` (app name `Frappe - <bench>`, SQL recorded obfuscated, `Authorization` and `Cookie` request headers excluded) and adds `NEWRELIC_ENABLED` and `NEWRELIC_LICENSE_KEY` to the `frappe` service's compose environment.

The wrapper installs the `newrelic` package into the bench venv on first start when it is missing, exports the key as the agent's own `NEW_RELIC_LICENSE_KEY`, then execs Gunicorn under `newrelic-admin`.

If the env vars are set but `newrelic.ini` is gone, the web process refuses to start; re-seed it with `fmx telemetry enable BENCH newrelic --force-config`.

The ini deliberately carries no `license_key`: the credential lives only in the container environment, so rotating it is one command and no stale copy on disk can outrank the new value. The file is seeded once and then belongs to you, which is why a disable/enable cycle preserves local tuning and only `--force-config` restores the generated version.

When `enabled` is `false`, `NEWRELIC_ENABLED` is written as an explicit `false` and the license key is removed from the compose file. The explicit value matters: compose environments are merged on every regeneration, so an omitted key would be a retained key, and the disable would not survive the container recreate.

<Callout type="warn" title="Enabling without a license key is refused">
`fmx telemetry enable` fails with a parameter error when no key is passed and none is already stored, and `fmx create` refuses a `--config` whose `[telemetry.newrelic]` enables monitoring without a `license_key`.

There is no half-enabled state: the compose env vars and `newrelic.ini` are written only when `enabled` and `license_key` are both set, and the wrapper falls back to plain Gunicorn otherwise. `fmx telemetry status` reports such a bench as not reporting.
</Callout>

**Set via:** `fmx telemetry enable BENCH newrelic --license-key KEY` / `fmx telemetry disable BENCH newrelic`, which recreate the frappe container to apply the change. At create time the table can be supplied through `fmx create --config`; there are no monitoring flags on `fmx create`.

**See also:** [Monitor with New Relic](/tasks/monitor-with-new-relic)