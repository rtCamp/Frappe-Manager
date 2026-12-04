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
4. Point DNS at the new host and issue fresh certificates with `fmx ssl add`: a certificate's private key never leaves the host it was issued on, so none carries over. See [Domains](domains.md) and [HTTPS certificates](https/ssl.md).

Moving only the database server, with the bench staying where it is, is the narrower job in [Moving an existing bench](external-database.md#moving-an-existing-bench).

## fmx's own backups

These exist so fmx can undo fmx: the configuration and database snapshots fmx takes before a migration, a services migration, or a deploy/switch that can change the schema. Neither contains your uploaded files, so neither replaces a `bench backup`. See [fmx's own backups](../reference/backups.md) for where they land, restoring one by hand, and what each `--on-failure`/`--skip-backup` flag changes.

## Destroying data on purpose

```bash
fmx reset mybench    # drop the site database and reinstall every app
```

`fmx reset` runs `bench reinstall`, so all site data is gone and only the app code survives. It works only for a site on one of fmx's own database servers: a bench with a `[database]` entry naming an external host is refused, because that schema is not fmx's to drop. `fmx delete` draws the same line, and never drops an external schema whatever `--delete-fm-managed-db` says.

---

!!! info "See also"
    - [fmx's own backups](../reference/backups.md): the migration and deploy snapshots behind `fmx migrate`, `fmx services migrate` and `fmx switch`
    - [Releases, history and pruning](../deploy/releases.md): release history, the per-release dump, and what `fmx prune` keeps
    - [Migrations reference](../reference/migrations.md): how fmx migrations work and how rollbacks are triggered
    - [fmx migrate command](../commands/migrate.md): all bench-tier migration flags
    - [fmx services migrate command](../commands/services.md#fmx-services-migrate): the host-services tier's own flags and `--on-failure` choices
