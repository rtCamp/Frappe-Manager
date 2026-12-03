# Backup and restore

Three tools, three surfaces. Knowing which one you are talking to is most of this page.

| Tool | Owns | Commands |
|---|---|---|
| `bench` (inside the container) | site data: the database and the uploaded files | `bench backup`, `bench restore` |
| `fmx` (on the host) | insurance around fmx's own destructive operations | `fmx migrate` backups, `fmx services migrate` backups, `[switch] backup_db`, `fmx switch --restore-db`, `fmx prune` |
| the host filesystem | getting either of the above off the machine | `cp`, `rsync`, your backup agent |

fmx has no site-data backup command and does not wrap `bench backup`. Everything in the first row is Frappe's, reached through `fmx shell`.

## Site data: `bench backup`

`fmx shell` runs the command in the bench's `frappe` container with the working directory already at `/workspace/frappe-bench`:

```bash
# database only: faster and much smaller
fmx shell mybench -c "bench --site mybench.localhost backup"

# database plus every uploaded file
fmx shell mybench -c "bench --site mybench.localhost backup --with-files"
```

`--with-files` is a `bench` flag, not an `fmx` flag. `--site` is optional (fmx runs `bench use <benchname>` at create time, so the bench name is the default site), but naming it is what keeps the command correct on a bench that grows a second site.

### Where backups land

Frappe writes them to the site's own private directory, `sites/<sitename>/private/backups/`. In the container that is an absolute path under `/workspace`, and `/workspace` is a bind mount of the bench's `workspace` directory, so the same files are on the host:

```
container: /workspace/frappe-bench/sites/mybench.localhost/private/backups/
host:      ~/frappe/sites/mybench/workspace/frappe-bench/sites/mybench.localhost/private/backups/
```

Copying a file into that host directory makes it appear inside the container at the same path, which is how you bring a dump in from somewhere else.

Restoring a dump from elsewhere has one extra step: the site's `encryption_key` has to come with it, or every secret Frappe encrypted under the old key (API keys, OAuth tokens) becomes unreadable under the new one. A fresh site mints its own key, so copy the value out of the dump's own `site_config_backup.json` into the new site's `site_config.json` before anything reads an encrypted field.

Frappe names each artefact `<YYYYMMDD_HHMMSS>-<site slug>-<kind>`, where the slug is the site name with dots replaced by underscores:

| File | Contents |
|---|---|
| `20260824_143000-mybench_localhost-database.sql.gz` | gzipped SQL dump of the whole schema |
| `20260824_143000-mybench_localhost-files.tar` | public file attachments (`--with-files` only) |
| `20260824_143000-mybench_localhost-private-files.tar` | private file attachments (`--with-files` only) |
| `20260824_143000-mybench_localhost-site_config_backup.json` | copy of `site_config.json`, written every time |

!!! warning "Every `bench backup` deletes the older ones"
    Frappe clears that directory before it writes: anything older than `keep_backups_for_hours` (23 hours when the key is absent from the site config) is removed. The backups directory is a staging area, not an archive. Copy the files off the host, or set `keep_backups_for_hours` higher, if you want history.

Automating this is Frappe's job, not fmx's. Frappe schedules nothing locally on its own; a recurring backup comes from one of its off-site integrations (S3, Dropbox, Google Drive backup settings), which is also the only sane target, since the staging directory above is inside the bench you are backing up.

## Site data: `bench restore`

`bench restore` is not a merge and not reversible: it drops the site's database **and its database user**, recreates both, then imports the dump. That needs a database login that can drop and create schemas and users, so `bench` asks for the MariaDB root credentials.

Open an interactive shell, because the prompt needs a terminal that `fmx shell -c` does not give it:

```bash
fmx shell mybench
```

Then, from `/workspace/frappe-bench` where the shell starts:

```bash
bench --site mybench.localhost restore \
  sites/mybench.localhost/private/backups/20260824_143000-mybench_localhost-database.sql.gz \
  --with-public-files  sites/mybench.localhost/private/backups/20260824_143000-mybench_localhost-files.tar \
  --with-private-files sites/mybench.localhost/private/backups/20260824_143000-mybench_localhost-private-files.tar
```

`--with-public-files` and `--with-private-files` are `bench restore` flags, and both take the path to a tar file.

At the `MySQL root password:` prompt, the user is `root` and the password is in `~/frappe/services/secrets/db_root_password.txt` on the host, which is where fmx keeps the `mariadb` root credential.

For a scripted restore, pass `--db-root-username` and `--db-root-password` on the command line instead of waiting for the prompt.

A Postgres site asks for its own root login instead: the user is `postgres`, and the password is in `~/frappe/services/secrets/postgres_root_password.txt`, where fmx keeps its Postgres root credential.

!!! danger "An external database has no root credential to hand it"
    On a bench with a `[database]` entry the schema lives on a server fmx does not own.

    `bench restore` will still try to drop the schema and the login and recreate them, and fmx holds no administrative credential for that server: `--db-admin-user` is create-time only and is never written to disk.

    Restoring there is between you and your database provider. See [External database](external-database.md).

## Moving a bench to another host

No single command does this: it is a backup, a copy, and a restore, same as moving any Frappe site.

1. On the old host, take a full dump: `bench backup --with-files` (see above), then copy the backup directory to the new host with `scp`, `rsync` or your backup agent.
2. On the new host, create a bench with the same name and apps: `fmx list` or `fmx info` on the old host names them. Match the environment too (`-e prod` for a production bench).
3. Copy the dump's `site_config_backup.json` encryption_key into the new site's `site_config.json` (see above), then `bench restore` the dump (see above).
4. Point DNS at the new host and issue fresh certificates with `fmx ssl add`: a certificate's private key never leaves the host it was issued on, so none carries over. See [Domains](domains.md) and [HTTPS certificates](ssl.md).

Moving only the database server, with the bench staying where it is, is the narrower job in [Moving an existing bench](external-database.md#moving-an-existing-bench).

## fmx's own backups

These exist so fmx can undo fmx. Neither of them contains your uploaded files, so neither replaces a `bench backup`.

### Before a migration

`fmx migrate` copies each bench's configuration and dumps its database before touching anything:

```
~/frappe/sites/<benchname>/backups/migrations/<DD-Mon-YY--HH-MM-SS>/<fmx version>/
```

with `bench_config.toml`, `docker-compose.yml`, `common_site_config.json`, `site_config.json` and a gzipped `db-<benchname>-<date>.sql.gz`.

The global services' `docker-compose.yml` is copied to `~/frappe/backups/migrations/<timestamp>/<fmx version>/`.

Individual migration versions back up extra files they rewrite; those are listed in the [Migration history](../reference/migration-history.md#version-backups).

Timestamps within one run that would collide get microseconds appended.

When a bench fails to migrate, fmx restores **the copied configuration files only**.

The SQL dump is never imported automatically; it is there for you to restore by hand with `bench restore` if a migration damaged data.

`--on-failure` picks what happens to a bench that fails: `prompt` (default) asks, `archive` sets it aside and keeps migrating the rest, `rollback` reverts every bench; a single-bench run always rolls back. See [fmx migrate](../commands/migrate.md) for the full policy.

`fmx services migrate` has its own `--on-failure`, defaulting to `rollback` with `halt` in place of `archive`: see [fmx services migrate](../commands/services.md#fmx-services-migrate).

**Retention is yours to trigger.** fmx never deletes a backup as a side effect of anything: after a *successful* migration it prints how many old sessions the touched locations carry beyond the configured keep (`[prune].keep_backup_sessions`, 3 by default) and stops there.

Trimming is a command: [`fmx prune BENCH`](../reference/configuration.md#bench-prune) for a bench's sessions, `fmx services prune` for the host tier, both plan-first: the full plan prints, then one confirmation covers it (default: no, `--yes` skips it), and `--dry-run` stops after the plan without ever prompting.

Both report exactly what left the disk. Failed or rolled-back migration runs never even hint, because those backups are the rollback.

Skipping the backup is possible and rarely wise:

```bash
fmx migrate all --skip-db-backup                 # keep the cheap config backups, skip the dumps
fmx migrate all --skip-backup                    # skip both kinds
```

!!! danger
    With no backup there is nothing to restore from, so use these only when the backup itself is what fails.

#### Restoring a migration backup by hand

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

#### When migration backups misbehave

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

### Before a deploy or switch

An image bench dumps its database before every deploy that can change the schema, controlled by [`[switch] backup_db`](../reference/configuration.md#deploy-tables) (`true` by default, or `"auto"` to dump only when the deploy will run `bench migrate`). One directory per release, holding an uncompressed `db-<schema>.sql` plus copies of `site_config.json` and `common_site_config.json`:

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

## Destroying data on purpose

```bash
fmx reset mybench    # drop the site database and reinstall every app
```

`fmx reset` runs `bench reinstall`, so all site data is gone and only the app code survives. It works only for a site on one of fmx's own database servers: a bench with a `[database]` entry naming an external host is refused, because that schema is not fmx's to drop. `fmx delete` draws the same line, and never drops an external schema whatever `--delete-fm-managed-db` says.

---

!!! info "See also"
    - [Releases, history and pruning](../deploy/releases.md): release history, the per-release dump, and what `fmx prune` keeps
    - [Migrations reference](../reference/migrations.md): how fmx migrations work and how rollbacks are triggered
    - [fmx migrate command](../commands/migrate.md): all bench-tier migration flags
    - [fmx services migrate command](../commands/services.md#fmx-services-migrate): the host-services tier's own flags and `--on-failure` choices
