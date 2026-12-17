# Backing up and restoring site data (/tasks/back-up-and-restore-site-data)

Dump the database, and optionally the uploaded files:

```bash
# database only: faster and much smaller
fmx shell mybench -c "bench --site mybench.localhost backup"

# database plus every uploaded file
fmx shell mybench -c "bench --site mybench.localhost backup --with-files"
```

Check it landed:

```bash
fmx shell mybench -c "ls sites/mybench.localhost/private/backups/"
```

Frappe writes the dump to the site's own private directory. `fmx shell` runs the command in the bench's `frappe` container with the working directory already at `/workspace/frappe-bench`; `--with-files` is a `bench` flag, not an `fmx` flag.

## Before you start [#before-you-start]

`--site` is optional (fmx runs `bench use <benchname>` at create time, so the bench name is the default site), but naming it is what keeps the command correct on a bench that grows a second site.

## Where backups land [#where-backups-land]

`/workspace` is a bind mount of the bench's `workspace` directory, so the container path and the host path are the same files:

```
container: /workspace/frappe-bench/sites/mybench.localhost/private/backups/
host:      ~/frappe/benches/mybench/workspace/frappe-bench/sites/mybench.localhost/private/backups/
```

Copying a file into that host directory makes it appear inside the container at the same path, which is how you bring a dump in from somewhere else.

Frappe names each artefact `<YYYYMMDD_HHMMSS>-<site slug>-<kind>`, where the slug is the site name with dots replaced by underscores:

| File | Contents |
|---|---|
| `20260824_143000-mybench_localhost-database.sql.gz` | gzipped SQL dump of the whole schema |
| `20260824_143000-mybench_localhost-files.tar` | public file attachments (`--with-files` only) |
| `20260824_143000-mybench_localhost-private-files.tar` | private file attachments (`--with-files` only) |
| `20260824_143000-mybench_localhost-site_config_backup.json` | copy of `site_config.json`, written every time |

<Callout type="warn" title="Every bench backup deletes the older ones">
Frappe clears that directory before it writes: anything older than `keep_backups_for_hours` (23 hours when the key is absent from the site config) is removed. The backups directory is a staging area, not an archive. Copy the files off the host, or set `keep_backups_for_hours` higher, if you want history.
</Callout>

Automating this on a schedule is Frappe's job, not fmx's: a recurring backup comes from one of Frappe's off-site integrations (S3, Dropbox, Google Drive backup settings), which is also the only sane target, since the staging directory above is inside the bench you are backing up.

## Restoring a dump [#site-data-bench-restore]

**Database only, no files:** `fmx update` does the whole thing, on a HOST path (no `fmx shell` needed), and runs `bench migrate` for you afterwards:

```bash
fmx update mybench/mybench.localhost \
  --db-file ~/frappe/benches/mybench/workspace/frappe-bench/sites/mybench.localhost/private/backups/20260824_143000-mybench_localhost-database.sql.gz \
  --encryption-key -
```

This is also the retry command a failed `fmx create --db-file` prints: a failed restore leaves the bench in place with its empty site, so you fix whatever went wrong and run this same command again. It drops and recreates the site's schema, same as `bench restore`, and only rewrites `host_name` and the site config, never a blanket text replace, so encrypted `__Auth` values and serialized JSON in the dump survive untouched.

`fmx update` warns rather than refuses on: a dump taken on a newer Frappe than this bench's image, no `--encryption-key` given, or the dump's site having apps this bench does not (naming the `fmx apps add BENCH <app>` to fix it).

**Database plus uploaded files:** `--db-file` has no files counterpart, so bringing files back is still `bench restore` by hand. Open an interactive shell, because the MariaDB root prompt needs a terminal that `fmx shell -c` does not give it:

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

At the `MySQL root password:` prompt, the user is `root` and the password is in `~/frappe/services/secrets/db_root_password.txt` on the host. A Postgres site asks for its own root login instead: user `postgres`, password in `~/frappe/services/secrets/postgres_root_password.txt`. For a scripted restore, pass `--db-root-username` and `--db-root-password` on the command line instead of waiting for the prompt.

<Callout type="warn" title="Bring the encryption key with a dump from elsewhere">
A fresh site mints its own `encryption_key`. Restoring a dump from somewhere else without carrying that key over makes every secret Frappe encrypted under the old key (API keys, OAuth tokens) permanently unreadable. `fmx update --db-file` takes it as `--encryption-key` directly; restoring with `bench restore` by hand instead, copy the value out of the dump's own `site_config_backup.json` into the new site's `site_config.json` before anything reads an encrypted field.
</Callout>

<Callout type="error" title="An external database has no root credential to hand it">
On a bench with a `[database]` entry the schema lives on a server fmx does not own. Neither `--db-file` nor `bench restore` by hand can drop and recreate a schema there, because fmx holds no administrative credential for that server: restoring there is between you and your database provider. See [Attaching an external database](/tasks/attach-an-external-database).
</Callout>

## Destroying data on purpose [#destroying-data-on-purpose]

```bash
fmx reset mybench    # drop the site database and reinstall every app
```

`fmx reset` runs `bench reinstall`, so all site data is gone and only the app code survives. It works only for a site on one of fmx's own database servers: a bench with a `[database]` entry naming an external host is refused, because that schema is not fmx's to drop. `fmx delete` draws the same line, and never drops an external schema whatever `--delete-fm-managed-db` says.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| Backups directory only has today's files | `bench backup` cleared anything older than `keep_backups_for_hours` before writing | Copy files off the host right after each backup, or raise `keep_backups_for_hours` |
| Restored site's encrypted secrets are unreadable | No `--encryption-key` given to `fmx update`, or (hand restore) `encryption_key` was never copied into the new site | Pass `--encryption-key` next time, or pull `encryption_key` from `site_config_backup.json` in the dump and set it before restoring |
| `bench restore` hangs or refuses at the password prompt | Ran through `fmx shell -c` instead of an interactive shell | Use `fmx shell mybench` with no `-c`, or pass `--db-root-username`/`--db-root-password` |
| `bench restore` cannot drop the schema | The site is on an external database | fmx holds no admin credential for it; restore through your provider instead |

fmx's own safety nets (the configuration and database snapshots it takes before a migration, a services migration, or a deploy/switch that can change the schema) are a separate system: neither contains your uploaded files, so neither replaces a `bench backup`. See [fmx's own backups](/lookup/backups) for where they land and restoring one by hand.

## Three tools, three surfaces [#three-tools-three-surfaces]

fmx has no site-data backup command and does not wrap `bench backup`: taking a dump is entirely Frappe's job, reached through `fmx shell`. Restoring the database half is the one place fmx does wrap `bench restore`: `fmx create --db-file`/`fmx update --db-file`. Which tool owns what:

| Tool | Owns | Commands |
|---|---|---|
| `bench` (inside the container) | taking a dump; restoring files | `bench backup`, `bench restore` |
| `fmx` (on the host) | restoring a database dump; insurance around fmx's own destructive operations | `fmx create --db-file`, `fmx update --db-file`, `fmx migrate`, `fmx services migrate`, `fmx switch --restore-db` |
| the host filesystem | getting either of the above off the machine | `cp`, `rsync`, your backup agent |

See also [Moving a bench to another host](/tasks/move-a-bench-to-another-host) for a full-bench move, and [Attaching an external database](/tasks/attach-an-external-database) for a database fmx does not own.