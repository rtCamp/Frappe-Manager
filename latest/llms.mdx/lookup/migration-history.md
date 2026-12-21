# Migration history (/lookup/migration-history)

Read this when upgrading an install that sat out several releases, or hunting for when a file or key changed shape. How the migration *system* behaves: [Migrations reference](/lookup/migrations).

## The migrations, version by version [#inventory]

Three versions have shipped a migration so far; on an upgrade spanning more than one, they run in this order.

### v0.19.0 [#v0190]

| Scope | Change |
|---|---|
| Global services | `nginx-proxy` image bumped to `jwilder/nginx-proxy:1.11` |
| Per bench | `[ssl]` table → top-level `[[ssl_certificates]]` array; `preferred_challenge` → `challenge_type` |
| Per bench | nginx's `SITENAME` env var → `SITE_MAPPINGS` |
| Per bench | `alias_domains`, `upload_limit`, `restart_policy` keys added |
| Per bench | runtime: pyenv/nvm → uv/fnm; certbot → acme.sh |
| Per bench | supervisor config regenerated |

This is the slow step in any upgrade that crosses it: the per-bench half rebuilds the Python virtualenv with `uv`, reinstalls apps, rebuilds assets.

<Callout type="warn" title="v0.19.0 left TLS configuration where nothing reads it">
v0.19.0 writes `ssl_certificates` and `dns_providers` at the **top level** of `bench_config.toml`; no release has ever read them there (the loader only looks under `[ssl]`). A bench stopped at v0.19.0 loads with zero certificates, and the next save drops those orphaned keys outright, taking the TLS configuration with them. v1.0.0 relocates both into `[ssl].certificates` and `[ssl].dns_providers`. Migrate before hunting for a certificate `fmx ssl list` says is not there.
</Callout>

### v0.20.0 [#v0200]

No structural changes. Every bench's compose images are re-tagged to the v0.20.0 frappe image (carries Chromium's shared libraries, required for Frappe v16's PDF generator). A running bench is recreated on the new image immediately, not just re-tagged on disk.

### v1.0.0 [#v100]

**Global services & configuration**

| Change | Detail |
|---|---|
| MariaDB | `mariadb:10.6` → `mariadb:11.8`; `MARIADB_AUTO_UPGRADE` upgrades system tables itself |
| Cloudflare credential | global `[cloudflare]` table in `fm_config.toml` → labelled set `cloudflare` under `[ssl.dns_providers]` |
| Schema ledger | `[migration_state]` → `[schema]`, folding `migrated_to`/`system_migrated_to` into `version` |
| Service rename | compose `global-db` → `mariadb`, `global-nginx-proxy` → `nginx-proxy` (containers `fm_mariadb`, `fm_nginx-proxy`); shared networks → `fm-frontend-network`/`fm-backend-network`, subnets carried over; macOS data volume copied to `fm-mariadb-data` (old volume kept, reported for manual removal) |
| Bench folder | `~/frappe/sites/<bench>` → `~/frappe/benches/<bench>`; no symlink from the old path |
| Postgres | `postgres` service added to the services compose file, switched off until a bench asks for `--db-type postgres` |

**Per bench**

| Area | Change |
|---|---|
| Admin tools | Adminer 4 → 5, with the fmx login plugin; `admin_tools_username`/`admin_tools_password` → `[auth]` |
| Bench nginx | gains the real-IP overlay; re-renders `default.conf`, starts logging JSON |
| SSL | v0.19.0's top-level `ssl_certificates`/`dns_providers` → under `[ssl]`; `dns_challenge_providers` → `dns_providers`; a credential left on a certificate moves into the `cloudflare` set; dead certificate keys deleted (`email`, `status`, `cert_path`, `key_path`, `issued_date`, `last_renewal_attempt`, `toml_exclude`) |
| Sites and deploys | every bench gains `[sites."<site>"]`; `[database."<site>"]` and top-level `alias_domains` move under it; each deploy's `backup` path → `backups` map keyed by site; `[switch].migrate = "auto"` → `true`; `default_site` recorded in `common_site_config.json` if absent |
| Schema ledger | `[migration_state]` → `[schema]`, `migrated_to` → `version` |
| Telemetry | NewRelic settings → `[telemetry.newrelic]`, from either the unreleased `[monitoring]` shape or v0.19.0's flat keys; neither old shape was ever read, so a bench on v0.19.0 silently stopped reporting until this step runs; old keys deleted, never left beside the new table |
| Global proxy | access-log format brought up to the version this fmx ships (a container reads its env once, at creation, so a template change alone would only reach newly created hosts) |

**Service rename, applied to every bench:** before any bench comes down, fmx checks the frappe/nginx images this version retags benches onto can actually be pulled (honouring `FMX_DOCKER_IMAGE_TAG`). That preflight is a pure refusal, nothing touched and every bench still running:

```
⛔ The fmx 1.0.0 images are not available (ghcr.io/rtcamp/frappe-manager-frappe:v1.0.0:
   manifest unknown). Nothing was changed; every bench is still running
   Try again once they are published, or check your network/registry access
```

(`migration_manager/migrations/migrate_1_0_0.py:4981-4992`.) Past that check, every bench is taken down for the network swap, and a failure stops being a pure refusal: some benches may already be down, and the rollback ladder owns getting them back.

```
Could not take bench mybench.localhost down for the rename: <docker error>
```

(`migrate_1_0_0.py:5066-5068`.) Compose files are then rewritten to the renamed external networks, `db_host: global-db` → `mariadb` in every site config (external database endpoints untouched); benches that were running are started again.

## Version-specific backup artifacts [#version-backups]

Beyond the standard set every migration takes ([fmx's own backups](/lookup/backups#before-a-migration)):

| Artifact | Version | Why |
|---|---|---|
| `supervisor.conf`, `*.fm.supervisor.conf` | v0.19.0 | it regenerates them |
| nginx `default.conf` | v0.19.0, v1.0.0 | both regenerate it |
| `docker-compose.admin-tools.yml` | v1.0.0 | it rewrites it (Adminer 5) |
| all three bench compose files | v1.0.0 | the network rename rewrites them |
| a datadir copy, or compressed archive when free space is tight | v1.0.0 | the datadir upgrade is one-way; whichever tier free space allows is the rollback's restore point |
| `pre-upgrade-db-state-<timestamp>.json` | v1.0.0 | database/table/row-count snapshot taken before the upgrade, for the rollback's own verification; JSON, not covered by `RESTORE.txt` |
| `global-db-all-databases-<timestamp>.sql.gz` | v1.0.0 | whole-server dump taken while the old engine still runs (datadir upgrade is one-way); carries the old `global-db` name since the dump precedes this same migration's service rename |
| `fm_config.toml` | v1.0.0 | its DNS-credential relocation backs the file up before rewriting; other versions rewind only the version field in place, no copy |

### How a datadir rollback uses them [#how-a-datadir-rollback-uses-them]

The engine upgrade is the one genuinely one-way step in either tier: the datadir is upgraded in place before anything is copied, so the old volume fmx keeps afterwards is a convenience, not a way back. The artifacts above are. A rollback tries them in order, and only stops when all three have failed:

1. Move the upgraded directory aside, put the pre-upgrade copy or archive back, start the old engine, and check it against the row-count snapshot.
2. If that engine will not start, or does not match the snapshot, move the restored directory aside too and load the whole-server dump into a fresh one.
3. If that also fails, stop, exit 1, and name every path still worth recovering by hand.

Which first rung a host gets depends on its free disk when the backup was taken, so "the backup" is not one thing: a host with room keeps a full copy, a tighter one keeps a compressed archive, and a host with room for neither is refused up front rather than migrated without a way back. The archive tier is also where the dump rung matters most, because the host that took it is the one with least room to recover by hand. On that tier the directory step 1 moves aside is compressed where it lies rather than kept whole, since keeping an uncompressed copy would spend exactly the space step 2 needs.

### The plan's disk row [#restore-headroom]

Before any of this runs, `fmx services migrate`'s plan card carries one `disk` fact for the datadir backup above. It states free space and the disk it was read from, what taking the backup costs now, and what a rollback would still need later. That last figure answers a different question than the disk-tier refusal in the paragraph above: the refusal is checked when the backup is actually TAKEN, and stops the run outright if the backup itself would not fit. The rollback figure is checked ahead of time, on the plan alone, and only ever warns whether a rollback that later needs to RESTORE that backup would run out of disk with the database already down.

Naming the disk matters on macOS, where a copy into a docker volume lands inside the Docker VM: its free space is not the number `df` reports in your own terminal.

It never blocks a run by itself, measured or not. When it cannot read what it needs (the current engine's own redo log size, which needs global-db running to ask), the row says why instead of a figure:

```
disk   20.9 GB free on /home/frappe/frappe/backups's disk -- 512.0 MB to take the backup now; what a rollback would need could not be measured: global-db is not running right now, so the redo log size a restart would need cannot be read
```

A row like this means only that the figure could not be computed, not that anything is blocked, the same as a measured row showing a shortfall: that one still only warns, and it is the one case that prints the full breakdown (safety floor, redo log, restart writes, and the engine image if this host has yet to pull it) along with how much to free. The hard refusal lives on the disk-tier check instead, with its own message:

```
Not enough disk space to safely take the stopped-engine pre-upgrade copy: the datadir is
<size>, an archive would be about <size>, and only <size> is free at <path>. Free up space,
or accept an upgrade with no way back by re-running with --skip-db-backup.
```

(`migrate_1_0_0.py:2998-3004`.)

**See also:** [Migrations reference](/lookup/migrations), [Configuration reference](/lookup/configuration)