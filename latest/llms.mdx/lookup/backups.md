# fmx's own backups (/lookup/backups)

Before `fmx migrate`, `fmx services migrate`, or a deploy/switch that can change the schema, fmx backs up what it is about to touch, so a failed run has something to undo back onto. These exist so fmx can undo fmx: neither contains your uploaded files, so neither replaces a `bench backup`; see [Back up and restore site data](/tasks/back-up-and-restore-site-data).

Every artifact any of this writes, bench-level or global, gets a plain-text `RESTORE.txt` beside it naming what it is and the exact commands to put it back: meant to be read by hand, with no fmx command running to parse it.

## Before a migration [#before-a-migration]

| Fact | Detail |
|---|---|
| Per bench, copied | `bench_config.toml`, `docker-compose.yml`, `common_site_config.json`, `site_config.json` |
| Per bench, dumped | gzipped `db-<benchname>-<date>.sql.gz` |
| Location | `~/frappe/benches/<benchname>/backups/migrations/<DD-Mon-YY--HH-MM-SS>/<fmx version>/` |
| Global services | `docker-compose.yml` copied to `~/frappe/backups/migrations/<timestamp>/<fmx version>/` |
| Extra per-version artifacts | [Migration history](/lookup/migration-history#version-backups) |
| Timestamp collisions | microseconds appended, within one run |
| On failure | fmx restores **the copied config files only**: the SQL dump is never auto-imported; restore it by hand with `bench restore` |
| Retention | never automatic. A successful run prints a hint when old sessions exceed `[prune].keep_backup_sessions` (3 default); trim with `fmx prune BENCH` / `fmx services prune`, both plan-first. A failed/rolled-back run never hints: those backups ARE the rollback |

```bash
# keep the cheap config backups, skip the slow dumps
fmx migrate all --skip-db-backup
# the reverse
fmx migrate all --skip-config-backup
# skip both kinds
fmx migrate all --skip-backup
```

`fmx services migrate` takes the same three flags; its `--on-failure` defaults to `rollback` with `halt` in place of `archive`; see [`fmx services migrate`](/lookup/commands/services#fmx-services-migrate). `--on-failure` itself (what happens to a bench that fails): [Migrations](/lookup/migrations#on-failure).

<Callout type="error" title="No backup means no rollback">
Use `--skip-backup`/`--skip-db-backup` only when taking the backup is what fails.
</Callout>

### Restoring a migration backup by hand [#restoring-a-migration-backup-by-hand]

Backups are grouped by the migration version that took them, so the version subdirectory is part of the path.

```bash
BENCH=mybench.localhost
BACKUP=~/frappe/benches/$BENCH/backups/migrations/12-Apr-26--14-30-45/1.0.0

fmx stop $BENCH

# config files
cp "$BACKUP/bench_config.toml" ~/frappe/benches/$BENCH/

fmx start $BENCH
fmx update $BENCH/$BENCH --db-file "$BACKUP"/db-*.sql.gz
```

`--db-file` takes a HOST path, so there is no copying the dump into the workspace first; it also runs `bench migrate` for you. See [Restoring a dump](/tasks/back-up-and-restore-site-data#site-data-bench-restore) for `--encryption-key` and what the warnings mean.

The Frappe site name is the bench name, which is why one variable serves both.

### When migration backups misbehave [#when-migration-backups-misbehave]

| Symptom | Cause | Fix |
|---|---|---|
| Backup creation fails | usually disk space | `df -h ~/frappe`; `rm -rf ~/frappe/benches/mybench.localhost/backups/migrations/<old-timestamp>/`; if space is genuinely unavailable and you have backups elsewhere, `--skip-backup` or `--skip-db-backup` gets the migration through |
| A bench is stuck half-migrated | rollback was skipped, or the process was killed mid-run | list timestamps with `ls ~/frappe/benches/mybench.localhost/backups/migrations/` (sorts by day-of-month, not chronologically: read the dates, don't pipe through `sort`), then restore the right one by hand above |
| "Already up to date" but the config looks wrong | n/a | `fmx migrate mybench.localhost --rerun`, not a hand edit of `[schema]`: it re-applies the current release's steps against the bench as it is now |

## Before a deploy or switch [#before-a-deploy-or-switch]

| Fact | Detail |
|---|---|
| Controlled by | [`[switch] backup_db`](/lookup/configuration/deploy#deploy-tables): `true` by default, or `"auto"` to dump only when the deploy will run `bench migrate` |
| Contents | one directory per release: uncompressed `db-<schema>.sql` plus copies of `site_config.json` and `common_site_config.json` |
| Location | `~/frappe/benches/<benchname>/backups/deploy-<YYYYMMDDHHMMSS>/` |
| Stopped web container | still dumps: fmx runs the dump in a throwaway container instead |
| Stopped bench + migrating switch | refused before anything else happens, naming `fmx start`: the migration needs the bench's own redis |
| Schema name unresolvable, or export fails | dump is skipped with a warning, not a failure |
| Restoring on failure | governed by `backup_db` and `rollback_db`, both in [`[switch]` config](/lookup/configuration/deploy#deploy-tables) |
| Undoing a migration | `fmx switch <benchname> --previous --restore-db` imports this dump; see [Roll back a release](/tasks/roll-back-a-release#what-the-flags-do) for where it finds the dump on a parked switch |

<Callout type="warn" title="An import over an external schema asks first">
`--restore-db` imports **over** the live schema, and a Frappe dump starts by dropping every table it is about to write. On a server fmx does not own, fmx demands a typed confirmation naming the host, the schema and its current table count, and refuses outright in non-interactive mode.
</Callout>

**See also:** [Back up and restore site data](/tasks/back-up-and-restore-site-data), [Prune old releases](/tasks/prune-old-releases), [Migrations](/lookup/migrations), [`fmx migrate`](/lookup/commands/migrate), [`fmx services migrate`](/lookup/commands/services#fmx-services-migrate)