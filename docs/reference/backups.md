# fmx's own backups

Before `fmx migrate`, `fmx services migrate`, or a deploy/switch that can change the schema, fmx takes its own backup of the bench's configuration and database, so a failed run has something to undo back onto. These exist so fmx can undo fmx: neither backup contains your uploaded files, so neither replaces a `bench backup`. See [Backup and restore](../guides/backup-restore.md) for your own site data.

## Before a migration

`fmx migrate` copies each bench's configuration and dumps its database before touching anything:

```
~/frappe/sites/<benchname>/backups/migrations/<DD-Mon-YY--HH-MM-SS>/<fmx version>/
```

with `bench_config.toml`, `docker-compose.yml`, `common_site_config.json`, `site_config.json` and a gzipped `db-<benchname>-<date>.sql.gz`.

The global services' `docker-compose.yml` is copied to `~/frappe/backups/migrations/<timestamp>/<fmx version>/`.

Individual migration versions back up extra files they rewrite; those are listed in the [Migration history](migration-history.md#version-backups).

Timestamps within one run that would collide get microseconds appended.

When a bench fails to migrate, fmx restores **the copied configuration files only**.

The SQL dump is never imported automatically; it is there for you to restore by hand with `bench restore` if a migration damaged data.

`--on-failure` picks what happens to a bench that fails: `prompt` (default) asks, `archive` sets it aside and keeps migrating the rest, `rollback` reverts every bench; a single-bench run always rolls back. See [fmx migrate](../commands/migrate.md) for the full policy.

`fmx services migrate` has its own `--on-failure`, defaulting to `rollback` with `halt` in place of `archive`: see [fmx services migrate](../commands/services.md#fmx-services-migrate).

**Retention is yours to trigger.** fmx never deletes a backup as a side effect of anything: after a *successful* migration it prints how many old sessions the touched locations carry beyond the configured keep (`[prune].keep_backup_sessions`, 3 by default) and stops there.

Trimming is a command: [`fmx prune BENCH`](configuration/state.md#bench-prune) for a bench's sessions, `fmx services prune` for the host tier, both plan-first: the full plan prints, then one confirmation covers it (default: no, `--yes` skips it), and `--dry-run` stops after the plan without ever prompting.

Both report exactly what left the disk. Failed or rolled-back migration runs never even hint, because those backups are the rollback.

Skipping the backup is possible and rarely wise:

```bash
fmx migrate all --skip-db-backup                 # keep the cheap config backups, skip the dumps
fmx migrate all --skip-backup                    # skip both kinds
```

!!! danger
    With no backup there is nothing to restore from, so use these only when the backup itself is what fails.

### Restoring a migration backup by hand

Backups are grouped by the migration version that took them, so the version subdirectory is part of the path.

```bash
BENCH=mybench.localhost
BACKUP=~/frappe/sites/$BENCH/backups/migrations/12-Apr-26--14-30-45/1.0.0

fmx stop $BENCH

# config files
cp "$BACKUP/bench_config.toml" ~/frappe/sites/$BENCH/

# database: the dump has to be inside the workspace, because that is the only
# part of the bench directory mounted into the containers
cp "$BACKUP"/db-*.sql.gz ~/frappe/sites/$BENCH/workspace/frappe-bench/sites/

fmx start $BENCH
fmx shell $BENCH -c "bench --site $BENCH restore sites/db-*.sql.gz"
```

The Frappe site name is the bench name, which is why the same variable serves both.

### When migration backups misbehave

**Backup creation fails.** Usually disk space:

```bash
df -h ~/frappe
rm -rf ~/frappe/sites/mybench.localhost/backups/migrations/<old-timestamp>/
```

If space is genuinely unavailable and you have backups elsewhere, `--skip-backup` (or `--skip-db-backup`, keeping the near-free config backups) gets the migration through.

**A bench is stuck half-migrated.** The rollback was skipped, or the process was killed mid-run. List the backup timestamps and restore the right one by hand (see above); the format sorts by day-of-month, not chronologically, so read the dates rather than piping through `sort`:

```bash
ls ~/frappe/sites/mybench.localhost/backups/migrations/
```

**"Already up to date" but the config looks wrong.** Use `fmx migrate mybench.localhost --rerun` rather than editing `[schema]` by hand: it re-applies the current release's steps against the bench as it is now.

## Before a deploy or switch

An image bench dumps its database before every deploy that can change the schema, controlled by [`[switch] backup_db`](configuration/deploy.md#deploy-tables) (`true` by default, or `"auto"` to dump only when the deploy will run `bench migrate`). One directory per release, holding an uncompressed `db-<schema>.sql` plus copies of `site_config.json` and `common_site_config.json`:

```
~/frappe/sites/<benchname>/backups/deploy-<YYYYMMDDHHMMSS>/
```

A web container that is down no longer skips the dump: fmx runs it in a throwaway container instead, so a non-migrating switch on a stopped bench still takes one.

A switch that migrates refuses on a stopped bench before anything else happens, naming `fmx start`, because the migration needs the bench's own redis, which a stopped bench does not run.

The dump is still skipped, with a warning rather than a failure, when the schema name cannot be resolved, or the export itself fails (bad credentials, an unreachable server).

When this switch will run `bench migrate` and any site ends up without a dump, the switch refuses before `bench migrate` ever runs: the maintenance it raised drops, the jobs it suspended resume, nothing is migrated or swapped, and the old image keeps serving.

That refusal applies whenever a dump was requested (`backup_db` not `false`), whether or not `rollback_db` is set; `[switch] backup_db = false` is the only way to migrate without one.

That dump is what `fmx switch <benchname> --previous --restore-db` imports to undo a migration, either from the deploy record you are reverting past, or, if the switch is still parked (see [Deployment](../deploy/index.md)), from that parked switch's own backup directory.

Setting `[switch] rollback_db = true` makes fmx restore every touched site's dump the moment a migrate or a post-swap health check fails; the image only rolls back once every touched site is back on its old dump.

If even one restore is declined or fails, the bench parks instead, maintenance stays up and job processing stays suspended, rather than being left half rolled back.

It is off by default, because `bench migrate` is resumable and an import is not. `fmx prune` deletes the dumps of releases it retires.

!!! warning "An import over an external schema asks first"
    `--restore-db` imports **over** the live schema, and a Frappe dump starts by dropping every table it is about to write. When the schema is on a server fmx does not own, fmx demands a typed confirmation naming the host, the schema and its current table count, and refuses outright in non-interactive mode.

---

!!! info "See also"
    - [Backup and restore](../guides/backup-restore.md): your own site data with `bench backup`/`bench restore`
    - [Releases, history and pruning](../deploy/releases.md): release history, the per-release dump, and what `fmx prune` keeps
    - [Migrations reference](migrations.md): how fmx migrations work and how rollbacks are triggered
    - [fmx migrate command](../commands/migrate.md): all bench-tier migration flags
    - [fmx services migrate command](../commands/services.md#fmx-services-migrate): the host-services tier's own flags and `--on-failure` choices
