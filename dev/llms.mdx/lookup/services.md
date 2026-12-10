# Services (/lookup/services)

Shared containers are pinned by digest, not just a tag: the exact bytes a host runs are decided by the fmx release it installed, never by a floating tag on the day something pulls it. A `docker pull` is a no-op until an fmx upgrade re-renders the compose file onto a new pin; `fmx self update-images --check` reports a moved pin without pulling it.

## Shared services [#shared]

| Service | Image | Starts | Reachable on |
|---|---|---|---|
| `nginx-proxy` | `jwilder/nginx-proxy:1.11` | at install, stays up | 80, 443 (published) |
| `mariadb` | `mariadb:11.8` | only once some bench uses it; removed again if nothing does | 3306, backend network only, no host port |
| `postgres` | `postgres:18` | only once some bench uses it; removed again if nothing does | 5432, backend network only, no host port |

| Fact | Detail |
|---|---|
| `nginx-proxy` routing | watches the Docker socket, discovers each bench nginx by `VIRTUAL_HOST`, routes by `Host:` header |
| `nginx-proxy` HTTPS | enabled per domain as soon as `<domain>.crt`/`<domain>.key` appear in `services/nginx-proxy/certs/` |
| `mariadb` storage | bind mount `services/mariadb/data/` (Linux), named volume `fm-mariadb-data` (macOS) |
| `mariadb` tuning | `utf8mb4` defaults, `--skip-character-set-client-handshake`; `MARIADB_AUTO_UPGRADE` runs `mariadb-upgrade` on engine version change |
| `mariadb`/`postgres` schema | one schema (database) per site, dedicated user; naming under [`db_name`](/lookup/configuration/bench-basics#db-name); passwords generated at setup, mounted as Docker secrets |
| `mariadb` grants | each site's user is granted all privileges on its own schema and nothing else, with the host part `%`. Frappe creates it, not fmx, which is why `%` appears even though nothing outside the backend network can reach the server: `mariadb` publishes no host port, so 3306 is unreachable from the host |
| `postgres_root_password.txt` is URL-safe | generated with no punctuation, so it drops straight into a connection URL or `PGPASSWORD` with nothing to escape; the mariadb equivalents (`db_password.txt`, `db_root_password.txt`) keep punctuation and need escaping in a DSN |
| `postgres` storage | bind mount `services/postgres/data/` |
| `postgres` major upgrades | none: a datadir written by one major refuses to start under the next, so fmx refuses to start the container rather than crash-loop it; moving majors needs a dump and restore |
| `mariadb` parked mid-rollback | a datadir or volume an engine-upgrade rollback moved aside and never finished blocks `fmx services start mariadb`, `fmx services restart mariadb` (with or without `--recreate`) and `fmx services migrate`, scoped to the named engine only: a sibling service still starts normally. Message and recovery: [Migration refuses to run](/troubleshoot#migration-refuses-to-run) |

```bash
fmx services shell mariadb
fmx services shell postgres
fmx shell mybench -c "bench mariadb"      # a bench's own database
```

Pointing a bench at a server fmx doesn't own: [Attach an external database](/tasks/attach-an-external-database).

## Leftovers `fmx services info` reports [#leftovers]

| Fact | Detail |
|---|---|
| A shared network overlaps the host's own routes | `fm-frontend-network` or `fm-backend-network` picked a subnet that collides with one the host itself already routes. An existing network keeps whatever subnet it has, so fixing it means stopping everything, `docker network rm`-ing it, clearing its recorded subnet in `fm_config.toml`, then running any fmx command to let it pick a free range |
| The shared proxy can't read Docker | fmx reports: ``can't read Docker: built for docker group 111, this server's is 112. Sites may not load; run `fmx services restart nginx-proxy --recreate` `` -- the proxy image was built for one docker group id and the host's is now a different one (a restored backup, a moved disk, a renumbered group). fmx also re-derives the gid and corrects the compose file on its own on every shared-services start, so this self-heals the next time services start if nothing recreates the proxy sooner |

## Per-bench services [#per-bench]

Container names: `fm__<benchname>__<service>`, dots in the bench name replaced by underscores.

| Compose file | Services | Notes |
|---|---|---|
| `docker-compose.yml` (core) | `frappe`, `nginx`, `socketio`, `schedule`, `redis-cache`, `redis-queue` | frappe/nginx images are fmx's own; Redis is `redis:8-alpine`, pinned by digest |
| `docker-compose.workers.yml` | one container per RQ queue, generated from the bench's `config/` supervisor configs | `short-worker` consumes `short,default`; `long-worker` consumes `long,default,short`, so a `default` job goes to whichever is free. Extra queues come from `common_site_config.json`'s `workers` key, each getting its own container. Each container runs `background_workers` RQ processes (default 1); see [Background jobs and workers](/understand/background-jobs) |
| `docker-compose.admin-tools.yml` | `mailpit` (`/mailpit/`), `adminer` (`/adminer/`) | only when [`admin_tools`](/lookup/configuration/bench-basics#admin-tools) is true (off by default, every environment). Toggle: `fmx tools enable\|disable BENCH`. See [Reading a site's outgoing mail](/tasks/reading-a-sites-outgoing-mail), [Browsing a site's database](/tasks/browsing-a-sites-database) |

All of a bench's services start and stop together with `fmx start`/`fmx stop`. Auto-recovery after a daemon or host restart: [`restart_policy`](/lookup/configuration/bench-basics#restart-policy).

```bash
fmx compose mybench config    # effective stack, images and all
fmx compose mybench ps
```

**See also:** [Inside the bench container](/lookup/bench-container), [Processes inside the containers](/lookup/processes)