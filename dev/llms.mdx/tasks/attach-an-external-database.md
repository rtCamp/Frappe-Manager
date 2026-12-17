# Attaching an external database (/tasks/attach-an-external-database)

Point a new bench at a database you already run:

```bash
fmx create shop/erp.localhost \
  --db-host db.example.com \
  --db-name app_prod \
  --db-password - \
  --db-ca /etc/ssl/rds-bundle.pem
```

Check it:

```bash
fmx info shop
```

A site record with no `[database]` table means fmx's own container; one naming `db.example.com` confirms the site is on your server. Every site records its database per site, not per bench, as a [`[sites."<sitename>".database]`](/lookup/configuration/deploy#sites-database) table in `bench_config.toml`: `type` is the engine, `host` is whose server, and no `host` means fmx's own container for that engine.

## Before you start [#server-preconditions]

`fmx create` probes the server from inside the bench container and reports every check it ran, early enough that the bench directory is cleaned up if the probe refuses but before cloning apps or building assets. Passwords never appear in the output: they reach the client through `MYSQL_PWD`, not the command line.

The blocking checks:

- **MariaDB, any flavour, managed or self-hosted.** MySQL is not a supported Frappe `db_type`. Azure retired Database for MariaDB, so an Azure managed instance today is almost certainly MySQL.
- **Version 10.6 or newer.**
- **`innodb_read_only_compressed = 0`.** Core doctypes declare `ROW_FORMAT=Compressed`; with the variable ON a create fails outright and an attached site breaks on its first write. It defaulted to ON in MariaDB 10.6.1 through 10.6.5.
- **A real hostname reachable from the bench container.** `localhost`/`127.0.0.1` resolve through a local socket and silently override host and port. `--db-host mariadb` (or `postgres`) fails for a different reason: that name resolves only on fmx's own internal network. Omit `--db-host` entirely to use fmx's own database.
- **TLS, with a CA, whenever the server enforces it.** Managed providers usually do: `require_secure_transport` is ON by default on RDS for MariaDB 11.8+, and DigitalOcean accepts nothing else.

`character_set_server = utf8mb4` with `collation_server = utf8mb4_unicode_ci` is checked too, but only warns, since Frappe forces both per connection and per table.

One thing to know before auditing the result: Frappe, not fmx, creates each site's database user, and it grants that user all privileges on its own schema with the host part `%`. On fmx's bundled server that is contained, since nothing publishes port 3306. On a server you expose it means the grant accepts a connection from any address, so narrowing the host part afterwards is your call: neither Frappe nor fmx will do it for you.

## Two ways to create the site [#creating-a-bench-on-it]

fmx detects which one applies from the server rather than asking for a mode.

<Tabs items={["The schema already exists","fmx provisions it"]} groupId="server-external-database-tabs" persist>
<Tab value="The schema already exists">
You (or your provider's console) created the schema, the login and the grant. fmx only needs the site login, and opens no administrative connection at all:

```bash
fmx create shop/erp.localhost \
  --db-host db.example.com \
  --db-name app_prod \
  --db-password - \
  --db-ca /etc/ssl/rds-bundle.pem
```

The schema must exist and hold no tables; one with tables is refused unless you are [attaching](#attaching-to-a-site-that-already-exists), and so is an absent schema, because on this path fmx has no credential to create one with.
</Tab>

<Tab value="fmx provisions it">
Give fmx an administrative login and Frappe creates the schema, the site user and the grant in one shot:

```bash
fmx create shop/erp.localhost \
  --db-host db.example.com \
  --db-name app_prod \
  --db-admin-user admin \
  --db-admin-password - \
  --db-ca /etc/ssl/rds-bundle.pem
```

That login needs `CREATE`, `CREATE USER`, `RELOAD` and `GRANT OPTION` at global scope (`RELOAD` because Frappe's setup ends in an unconditional `FLUSH PRIVILEGES`). It is used once, at create time, and never written to disk. Add `--db-password` to choose the new user's password instead of letting fmx generate one.

The schema must not exist yet. If it does, fmx refuses the admin credentials rather than `ALTER USER` its login into something it knows; use the other tab with `--db-password` instead.
</Tab>
</Tabs>

If this create then fails after the schema and login are written, `--drop-provisioned-db` or `--keep-provisioned-db` decides what happens to them; left unset, fmx asks interactively and refuses non-interactively rather than guessing. `--remove-on-failure` is a different decision: it cleans up the bench directory and containers fmx created, and says nothing about a schema on your server.

`-` on any of `--db-password`, `--db-admin-password` and `--encryption-key` reads that secret from stdin, keeping it out of shell history. Passwords are never config, so a `--config` overlay cannot carry them even though it can carry the `[database]` endpoint.

Some rules the CLI enforces before it connects to anything: `--db-host` requires `--db-name`; every other endpoint flag (`--db-port`, `--db-name`, `--db-user`, `--db-ca`, `--db-no-verify-hostname`) requires `--db-host`; `--db-admin-user`/`--db-admin-password` go together and neither combines with `--attach-existing-site`; `--db-user` defaults to the schema name, and on a **v15** bench it must equal the schema name (v15 has no `db_user` config key; use v16 for a different login).

## Postgres [#postgres]

A site can run on PostgreSQL instead of MariaDB, on fmx's own server or on yours:

```bash
# fmx's own postgres container
fmx create shop/erp.localhost --db-type postgres

# a server you run
fmx create shop/erp.localhost \
  --db-type postgres \
  --db-host pg.example.com \
  --db-name shop_app \
  --db-admin-user postgres --db-admin-password -
```

`--db-port` defaults to the engine's own (5432 here, 3306 for MariaDB); everything else on this page applies unchanged.

Four differences worth knowing:

- **Attaching to an existing role changes its password.** Frappe's Postgres setup runs `ALTER USER ... WITH PASSWORD` when the role already exists, where the MariaDB path leaves an existing login alone. Point fmx at a role something else uses and that something else stops being able to log in.
- **The login needs `CREATEDB` and `CREATEROLE`,** or superuser.
- **App support is newer than fmx's confidence in it.** ERPNext's Postgres support was hardened recently; verify your own apps rather than assuming parity with MariaDB.
- **fmx's own Postgres is pinned to a major version, and now by digest too.** Postgres has no equivalent of MariaDB's automatic datadir upgrade, so fmx will never move you across a major by changing an image tag; moving majors is a dump and a restore.

## TLS [#tls]

`--db-ca` takes a host path to the CA bundle that signed the server certificate. fmx copies it into the bench, points Frappe's Python driver at it, and writes a client option file so the `mariadb` CLI (which Frappe shells out to for dumps, restores and `bench mariadb`) uses it too. Hostname verification is on unless you pass `--db-no-verify-hostname`, which requires `--db-ca`.

<Callout type="info" title="The Adminer one-click login card does not apply this CA">
Adminer runs in its own container, mounted only with the sites directory, with no way to reach the CA. A site with a CA pinned still gets a card, subtitled `· TLS not applied by Adminer`, and clicking it connects without the CA: unencrypted and unverified where TLS is optional, refused outright where the server enforces it.
</Callout>

Providers rotate CAs on a schedule. Refresh a rotated one with:

```bash
fmx update shop --db-ca /etc/ssl/rds-bundle-2027.pem
```

Do not hand-edit the copied PEM. `fmx update` refreshes the per-site certificate, the bench-wide bundle that dump processes read, and the recorded path together; editing one of the three leaves the site working while backups stay broken.

## Attaching to a site that already exists [#attaching-to-a-site-that-already-exists]

If the schema already holds a Frappe site, `--attach-existing-site` builds the bench around it and writes nothing at all to the database:

```bash
fmx create shop/erp.localhost \
  --db-host db.example.com \
  --db-name app_prod \
  --db-password - \
  --db-ca /etc/ssl/rds-bundle.pem \
  --attach-existing-site \
  --encryption-key -
```

`new-site` is never called, and neither is `bench migrate` or `install-app`: the only statements fmx sends are its read-only probe queries. fmx verifies the schema really is a Frappe schema first, because attaching to someone else's data and reporting success is the failure mode that matters here. This is a different job from `fmx create --db-file`: that one restores a SQL dump over a FRESH, empty schema and runs `bench migrate` afterwards; `--attach-existing-site` builds around a schema that already holds a live site and moves no data at all.

Pass the original site's `encryption_key` with `--encryption-key`; see [Restoring a dump](/tasks/back-up-and-restore-site-data#site-data-bench-restore) for why. Two `-` flags mean two secrets: on a terminal fmx prompts for each in turn, and from a pipe it reads one line per flag, in the order the flags are listed above.

## External redis [#external-redis]

The same flag family covers redis, per bench rather than per site:

```bash
fmx create shop/erp.localhost --redis-cache redis://r.example:6379/0 \
  --redis-queue redis://r.example:6379/1
```

The two sides are independent: naming only `--redis-queue` moves the queue out and leaves the cache on fmx's own container, or the other way round. Only when both sides are external must they avoid the same logical index: a restore mass-deletes the cache index and would take the queue with it. The keys land in [`[redis]`](/lookup/configuration/deploy#redis).

```bash
# move a side out after create
fmx update shop --redis-cache URL
# bring it back to fmx's own container
fmx update shop --no-redis-cache
# print the plan, including current queue depth
fmx update shop --dry-run
```

Moving the queue drains it first, pausing producers and letting in-flight jobs finish, rather than copying its backlog; `--abandon-queued` skips the drain and leaves those jobs behind, unrun. `fmx switch` re-checks the same-index rule live on every run, not just at config load, and refuses before touching anything if cache and queue resolve to the same server.

On a host where no site uses it, fmx stops running the shared `mariadb` container; it comes back by itself the moment a bench that needs it is created. `fmx services info` shows the decision:

```
fmx services info
  services
    global    ● nginx-proxy
    off       mariadb
              no site on this host uses it; starts when one does
```

`fmx services start mariadb` on a switched-off host starts it anyway, since it was asked for by name rather than by a bench that needs it; the next create or delete that still finds no site using it switches it back off.

The decision is made from what is **recorded**, not from what is running, so a stopped bench still owns its schema and keeps the server on. The data directory is untouched either way.

## Repointing a site at a different database server [#repointing-a-site-at-a-different-database-server]

There is no fmx command that repoints a bench's site at a different server: `[database]` is written at create time and only its `ca` is editable afterwards. Hand-editing `site_config.json` is not a substitute; fmx writes that file's database keys from `bench_config.toml` at create time and never reads them back, so an edited endpoint leaves fmx and the site disagreeing.

Back up the site, create a new bench on the target server with the flags above plus `--db-file` pointed at the dump, and let the create restore it: `--db-file` needs a login that can drop and recreate the schema on the target server, which fmx does not hold for you. See [Restoring a dump](/tasks/back-up-and-restore-site-data#site-data-bench-restore).

<Callout type="warn">
Rehearse on a throwaway schema first. A restore drops every table it is about to write.
</Callout>

## Snapshots around a deploy [#snapshots-around-a-deploy]

fmx's own deploy safety net (`[switch] backup_db`/`rollback_db`) is a **logical dump**: `mariadb-dump` over the wire, imported back by `fmx switch --previous --restore-db`. Against a managed server you may prefer the provider's native snapshot (RDS `create-db-snapshot`, Aurora cluster snapshots) instead, which is faster and out of fmx's hands; fmx cannot take or restore a provider snapshot for you, but [switch hooks](/tasks/run-scripts-around-a-deploy) give you the two exact moments to do it yourself:

```toml
[switch]
backup_db = false          # skip fmx's logical dump; the provider snapshot is the backup
rollback_db = false        # the only valid value when backup_db = false

[switch.hooks.host]
before_migrate = """
aws rds create-db-snapshot --db-instance-identifier my-rds \
  --db-snapshot-identifier pre-switch-$(date +%Y%m%d%H%M%S)
aws rds wait db-snapshot-completed --db-instance-identifier my-rds
"""
after_switch = """
case "$DEPLOY_OUTCOME" in
  rolled_back) [ "$ROLLBACK_REASON" = health_check_failed ] && restore-rds-and-repoint.sh "$SITE_NAME" ;;
  halted) echo "$SITE_NAME parked mid-switch: restore the RDS snapshot by hand once you've decided how to resolve the park." >&2 ;;
esac
exit 0
"""
```

`before_migrate` runs after workers have drained and, when a maintenance page is up, after requests are already 503'd, so the database is quiesced; it is a gate, a non-zero exit aborts the deploy before `bench migrate`. `after_switch` fires with `DEPLOY_OUTCOME=rolled_back` only once the schema is already back in step with the old code, and with `DEPLOY_OUTCOME=halted` when a migrate or health-gate failure parks the bench instead (a migrating failure once any site has moved, with `rollback_db = false`, always parks; fmx never restores the schema for you there). Host hooks run on the machine that owns the bench, so the provider CLI and its credentials must be reachable there, and repointing to a new endpoint afterwards is your script's job, since `[database]` stays create-time only.

---

## If it does not work the first time [#what-fmx-refuses-to-do-on-a-server-it-does-not-own]

fmx holds the site's own database password, and the grant Frappe asks for includes `DROP` at schema scope, so fmx is perfectly capable of destroying your schema and chooses not to:

| Operation | On your server |
|---|---|
| `fmx reset <bench>` | **refused**: `bench reinstall` would drop a schema that is not fmx's |
| `fmx delete <bench>/<site> --delete-fm-managed-db` | schema and user are **left in place**, flag or no flag |
| `fmx switch <bench> --restore-db` | typed confirmation naming the host, the schema and its current table count; **refused** in non-interactive mode |
| `fmx create` into a schema that already has tables | **refused**, unless you pass `--attach-existing-site` |
| `fmx create` with a login that already exists and a password fmx minted | **refused**: Frappe's `CREATE USER IF NOT EXISTS` would keep the old password and the site would be unconnectable |

The last two are worth spelling out: fmx will not `ALTER USER` on a database it does not own, so it cannot repair a login for you. If the schema already exists, pass `--db-password` with the existing login's password and drop the admin credentials. And fmx never sends the `mariadb` root credential anywhere near your server.

| Symptom | Cause | Fix |
|---|---|---|
| Create fails on `innodb_read_only_compressed` | Variable is ON (MariaDB 10.6.1-10.6.5 default) | Turn it off in the provider's parameter group, `my.cnf`, or a command flag |
| Create fails with a connection error using `--db-host mariadb` | That name only resolves on fmx's internal network | Use the server's real address, or omit `--db-host` for fmx's own database |
| Create refuses TLS | The server enforces `require_secure_transport` or equivalent, no `--db-ca` given | Pass `--db-ca` with the provider's bundle |
| Restore fails to drop the schema | The database is external, fmx has no admin credential for it | Use your provider's own restore path |

See [`fmx create`](/lookup/commands/create) for every external database and redis flag.