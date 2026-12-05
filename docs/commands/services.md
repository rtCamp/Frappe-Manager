# `fmx services`

Manage the shared database servers and nginx proxy every bench uses.

**Usage**:

```console
$ fmx services COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx services info`](#fmx-services-info) | Show this host: fmx's version and paths, the services every bench shares, and how many benches sit on them. |
| [`fmx services migrate`](#fmx-services-migrate) | Bring fmx's global services & configuration up to the current version. |
| [`fmx services start`](#fmx-services-start) | Start the global services shared by every bench. |
| [`fmx services stop`](#fmx-services-stop) | Stop the global services shared by every bench. |
| [`fmx services restart`](#fmx-services-restart) | Restart the global services shared by every bench. |
| [`fmx services shell`](#fmx-services-shell) | Open a bash shell in one of the global service containers. |
| [`fmx services ports`](#fmx-services-ports) | Publish the global proxy on different host ports, so fmx can share a machine with another web server. |
| [`fmx services prune`](#fmx-services-prune) | Reclaim the host tier's disk: fmx's own backup sessions, engine-upgrade rollback volumes, the shared services' logs, and leaked run containers. |
| [`fmx services trusted-proxies`](#fmx-services-trusted-proxies) | Which proxies in front of fmx may speak for the client. |

## `fmx services info`

Show this host: fmx's version and paths, the services every bench shares, and how many benches sit on them.

The card shows live container state, the root database credentials, the ports the proxy publishes on, and which proxies in front of it are trusted. The root database password is printed in cleartext. It belongs to the mariadb container every bench shares, which is why it is on this card and not on any bench's fmx info.

**Usage**:

```console
$ fmx services info [OPTIONS]
```

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Show this host's shared services

The proxy and database every bench shares, fmx's own version, where its home and log live, and how many benches exist and are running.

```bash
fmx services info
```

#### Pull just the bench count, not the database password

Every other form of this card, plain or --json, prints the root database password in cleartext; naming only the fields you need is the one way to leave it off the screen or out of a log.

```bash
fmx services info --json --fields benches
```

## `fmx services migrate`

Bring fmx's global services & configuration up to the current version.

This is the host-wide half of a migration: the shared services every bench depends on (mariadb, nginx-proxy) and fmx's own configuration. Benches are never migrated here; fmx migrate refuses to run while this half is behind, so after a CLI update this command comes first.

A migration here can briefly take every bench on the host down, because the shared services are every bench's database and only route in.

Every running bench on the host is drained first (in-flight RQ jobs waited for, same as fmx restart) and gets fmx's own maintenance page while the run is in progress; the page comes down once the bench answers again, or stays up with a notice if the run stops with the bench down. --no-drain and --no-maintenance opt out of each.

**Usage**:

```console
$ fmx services migrate [OPTIONS]
```

**Options**:

* `-y, --yes`: Migrate without asking for confirmation.  [default: false]
* `--dry-run`: Print the migration plan and exit without migrating; never prompts.  [default: false]
* `--skip-backup`: Skip every pre-migration backup, both kinds (DANGEROUS; prefer --skip-db-backup, which keeps the near-free config backups the rollback restores).  [default: false]
* `--skip-config-backup`: Skip the config-file backups (the services compose, fmx's own config).  [default: false]
* `--skip-db-backup`: Skip the pre-upgrade datadir copy/archive and the whole-engine dump (DANGEROUS; one or the other is the only route back from a one-way engine upgrade, so use this only when taking either is impossible).  [default: false]
* `--on-failure [prompt|rollback|halt]`: What to do when the migration fails: rollback (revert, the default), halt (leave everything as it stopped and report), prompt (ask).
* `--rerun`: Re-run the migration steps even when already up to date.  [default: false]
* `--drain/--no-drain`: Suspend RQ workers and wait for in-flight jobs on every running bench before migrating, and abort if they outlast \[workers].drain_timeout; --no-drain interrupts them instead.  [default: true]
* `--maintenance/--no-maintenance`: Raise fmx's own maintenance page for every running bench before migrating, and drop it once the bench answers again; --no-maintenance leaves visitors seeing whatever the bench serves mid-migration.  [default: true]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Migrate after a CLI update

Updates the shared services (mariadb, nginx-proxy) and fmx's own config. No bench version is touched; run fmx migrate BENCH or fmx migrate all afterwards.

```bash
fmx services migrate
```

#### Migrate unattended

```bash
fmx services migrate --yes
```

#### See the plan without migrating

```bash
fmx services migrate --dry-run
```

#### Halt on failure for inspection

A failed cutover is left exactly as it stopped, with the backup location printed, instead of being rolled back underneath you.

```bash
fmx services migrate --on-failure halt
```

## `fmx services start`

Start the global services shared by every bench.

**Usage**:

```console
$ fmx services start SERVICE_NAME
```

**Arguments**:

* `SERVICE_NAME`  [required]

### Examples

#### Bring the global stack up

Services already running are left alone, so this is safe to re-run.

```bash
fmx services start all
```

#### Start the database only

```bash
fmx services start mariadb
```

## `fmx services stop`

Stop the global services shared by every bench.

Every bench is reached through nginx-proxy and keeps its data in mariadb, so stopping these leaves the bench containers running but unreachable and without a database.

**Usage**:

```console
$ fmx services stop SERVICE_NAME
```

**Arguments**:

* `SERVICE_NAME`  [required]

### Examples

#### Stop one shared service

Bench containers that depend on it stay up, but unreachable and without a database, until it is running again.

```bash
fmx services stop mariadb
```

#### Take the global stack down

Stops nginx-proxy and mariadb together, so every bench on this host loses its route in and its database at once; there is no per-bench version of this command. Services already stopped are left alone.

```bash
fmx services stop all
```

## `fmx services restart`

Restart the global services shared by every bench.

Every bench is reached through nginx-proxy and keeps its data in mariadb, so restarting these is a brief outage for every bench on this host. In place by default: the container is restarted, never recreated, so a newly pulled image or an edited compose file is not picked up -- pass --recreate for that.

**Usage**:

```console
$ fmx services restart SERVICE_NAME [OPTIONS]
```

**Arguments**:

* `SERVICE_NAME`  [required]

**Options**:

* `--recreate`: Replace the container (compose up --force-recreate) instead of restarting the process inside it: the one way a change already written to disk -- a port moved by 'fmx services ports', a pulled image, an edited compose file -- actually takes effect.  [default: false]

### Examples

#### Apply a change to the proxy

A restart is what puts a new proxy config into effect, for instance after fmx services trusted-proxies set.

```bash
fmx services restart nginx-proxy
```

#### Restart the whole global stack

Benches are unreachable until the proxy is back up.

```bash
fmx services restart all
```

#### Apply a port moved by fmx services ports

A plain restart bounces the process inside the same container, which keeps the OLD published port; recreating is what picks up a port, image or compose-file change already saved to disk.

```bash
fmx services restart nginx-proxy --recreate
```

## `fmx services shell`

Open a bash shell in one of the global service containers.

**Usage**:

```console
$ fmx services shell SERVICE_NAME [OPTIONS]
```

**Arguments**:

* `SERVICE_NAME`: One service; all is not accepted here.  [required]

**Options**:

* `--user TEXT`: Run the shell as this user instead of the container's default.

### Examples

#### Open a shell in the global database

Drops you into fmx's own shared mariadb container, not a bench's database -- for that use 'fmx shell BENCH -c "bench mariadb"'. /var/lib/mysql, /etc/mysql and the logs are bind-mounted from the host, so edits there and the data itself survive a plain 'fmx services restart mariadb' (same container, restarted in place). Anything else you change in here -- a package installed for debugging, a file outside those paths -- lives only in the container's own layer and is gone the next time this container is recreated rather than restarted (e.g. by 'fmx services ports' or a trusted-proxies change), since a recreate rebuilds it from the compose file and image.

```bash
fmx services shell mariadb
```

#### Open a shell in the proxy

This is the one shared proxy fronting every bench on the host, not a per-bench nginx. certs, dhparam and conf.d are bind-mounted and survive both a restart and a recreate; anything else typed here (an installed tool, a hand-edited file elsewhere in the container) is lost the next time nginx-proxy is recreated -- which 'fmx services ports' and a trusted-proxies change both do -- since only a restart keeps the same container.

```bash
fmx services shell nginx-proxy
```

## `fmx services ports`

Publish the global proxy on different host ports, so fmx can share a machine with another web server.

Only the HOST side moves: the proxy keeps listening on 80 and 443 inside its container, because every bench resolves its own domains to that address and a site's server-side calls to itself would otherwise stop working. Redirects fmx writes pick the new port up from one generated file.

On a host with no services yet this writes the setting and exits, creating nothing -- that is what makes it usable on a machine whose first install cannot get past a busy port. Where the stack already exists the ports are applied and the proxy is recreated, which is a brief outage for every bench on the host.

Let's Encrypt HTTP-01 needs port 80 reachable at the public name, so moving off 80 means using --challenge dns01, --dev or --custom for certificates fmx issues.

**Usage**:

```console
$ fmx services ports [OPTIONS]
```

**Options**:

* `--http INTEGER`: Host port published to the proxy's :80.
* `--https INTEGER`: Host port published to the proxy's :443.
* `--bind TEXT`: Host address to publish on, e.g. 127.0.0.1 to accept only a local front. Absent publishes on every interface.
* `-y, --yes`: Apply to a running stack without asking; the proxy is recreated.  [default: false]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### Move fmx off a port something else already owns

Run this before the first install on a host whose 80/443 are taken: it writes the setting without creating or starting anything.

```bash
fmx services ports --http 8080 --https 8443
```

#### Keep the origin private behind a local front

Only the front can then reach fmx, so a forged X-Forwarded-Proto cannot arrive from anywhere else.

```bash
fmx services ports --http 8080 --https 8443 --bind 127.0.0.1
```

#### Go back to the standard ports

```bash
fmx services ports --http 80 --https 443
```

## `fmx services prune`

Reclaim the host tier's disk: fmx's own backup sessions, engine-upgrade rollback volumes, the shared services' logs, and leaked run containers.

Plan-first: the full plan (every path that would be touched) is printed, then one confirmation covers it; a bare Enter aborts, --yes skips the question, --dry-run stops after the plan. Covers ~/frappe/backups (migration sessions and services_<date> wholesale backups), engine-upgrade rollback-ladder volumes, the shared services' log files, and `docker compose run` containers a killed CLI left running under the services directory. Retention comes from the \[prune] table in fm_config.toml; flags override for one run. fm.log is not touched: it rotates itself. A live engine-upgrade rollback marker protects its own session and volumes from this sweep. The bench tier has its own command, fmx prune BENCH.

**Usage**:

```console
$ fmx services prune [OPTIONS]
```

**Options**:

* `--only TEXT`: Run only this category: backups, logs, or containers. Default: all three.
* `--keep-backups INTEGER`: Backup sessions to keep per location instead of \[prune].keep_backup_sessions.
* `--keep-logs INTEGER`: Rotated archives to keep per log file instead of \[prune].keep_log_archives.
* `--rotate-over TEXT`: Rotate log files larger than this (e.g. '500K', '10M') instead of \[prune].rotate_logs_over.
* `-y, --yes`: Prune without asking for confirmation.  [default: false]
* `--dry-run`: Print the plan and exit without deleting anything; never prompts.  [default: false]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

### Examples

#### See what a prune would remove, without removing it

```bash
fmx services prune --dry-run
```

#### Reclaim host-tier disk: old backup sessions, oversized service logs

Shows the full plan (every path) first, then asks. A bare Enter aborts; type y to proceed, or pass --yes.

```bash
fmx services prune
```

#### Only sweep leaked run containers

```bash
fmx services prune --only containers
```

## `fmx services trusted-proxies`

Which proxies in front of fmx may speak for the client.

**Usage**:

```console
$ fmx services trusted-proxies COMMAND [ARGS]...
```

| Command | Description |
|---|---|
| [`fmx services trusted-proxies status`](#fmx-services-trusted-proxies-status) | Show which proxies this host trusts and what is read from them. |
| [`fmx services trusted-proxies set`](#fmx-services-trusted-proxies-set) | Trust the proxies in front of fmx, so the visitor's address and scheme survive the hop. |
| [`fmx services trusted-proxies clear`](#fmx-services-trusted-proxies-clear) | Trust nothing in front of fmx. |

### `fmx services trusted-proxies status`

Show which proxies this host trusts and what is read from them.

**Usage**:

```console
$ fmx services trusted-proxies status [OPTIONS]
```

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

#### Examples

##### See the directives actually in force

Prints the rendered configuration, not the setting that produced it, which is what a trust problem needs.

```bash
fmx services trusted-proxies status
```

##### Check this before blaming the redirect or the cookie

This is not a logging setting: whether a range is trusted here decides whether gunicorn believes the X-Forwarded-Proto header at all, which is what the post-login redirect, the session cookie's Secure flag and OAuth's advertised endpoints read to pick http or https.

```bash
fmx services trusted-proxies status --json
```

### `fmx services trusted-proxies set`

Trust the proxies in front of fmx, so the visitor's address and scheme survive the hop.

Trust only the ranges you actually sit behind: whatever you trust fully controls the client IP and the scheme that fmx, your logs and frappe go on to see. Anything arriving from any other address is judged on the connection itself, so a forged header changes nothing.

Each run replaces the whole set.

**Usage**:

```console
$ fmx services trusted-proxies set [OPTIONS]
```

**Options**:

* `--cdn TEXT`: Trust a CDN's published ranges. Supported: cloudflare.
* `--trust TEXT`: CIDR range or single IP of a proxy in front of fmx (repeatable).
* `--local`: Trust a reverse proxy running on this machine.  [default: false]
* `--client-ip-header TEXT`: Header the client IP is read from. Defaults to CF-Connecting-IP for --cdn cloudflare and X-Forwarded-For otherwise; anything that is not a valid header name is refused.
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

#### Examples

##### Trust Cloudflare

Proxy logs, fmx maintenance --allow-ip and frappe's rate limiting then see the visitor instead of Cloudflare's edge.

```bash
fmx services trusted-proxies set --cdn cloudflare
```

##### Trust your own load balancer

Each run replaces the whole set, so pass every range you sit behind in one call.

```bash
fmx services trusted-proxies set --trust 203.0.113.0/24
```

##### Trust a front running on the same machine

Resolves the address a same-machine connection actually reaches fmx from; it is never 127.0.0.1, because fmx's proxy is a container and docker rewrites the source.

```bash
fmx services trusted-proxies set --local
```

##### Check the CIDR fmx actually resolved and wrote, as data

Prose only logs a range count; `--local` resolves a gateway address that differs on every host, and `trusted_ranges` is the only place that CIDR comes back.

```bash
fmx services trusted-proxies set --local --json
```

### `fmx services trusted-proxies clear`

Trust nothing in front of fmx.

Use this whenever a front is removed: leaving its range trusted lets anyone reaching fmx directly claim to be any client, over any scheme.

**Usage**:

```console
$ fmx services trusted-proxies clear [OPTIONS]
```

**Options**:

* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

#### Examples

##### Stop trusting anything in front

Run it the moment a CDN or load balancer is retired: its range stays trusted until this does, and until then anyone reaching fmx directly can forge the client IP and scheme that range was allowed to set, for every bench on the host. After it, every request is judged on the connection fmx itself received.

```bash
fmx services trusted-proxies clear
```
