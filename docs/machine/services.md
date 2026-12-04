# Services

The containers fmx runs: shared once per machine, and one stack per bench.


Shared by every bench on the host. `nginx-proxy` starts once, at install, and stays up. `mariadb` and `postgres` only start once some bench on the host actually uses that engine, and fmx removes the container again if nothing does, so a host with no Postgres site never runs one.

`mariadb`, `postgres` and `nginx-proxy` are all pinned by digest, not just a tag: the exact bytes a host runs are decided by the fmx release it installed, not by whatever a floating tag happens to resolve to on the day something pulls it.

A `docker pull` here is a no-op until an fmx upgrade re-renders the compose file onto a new pin; `fmx self update-images --check` reports when a pin has moved in the registry, without pulling it.

### `mariadb` {#mariadb}

`mariadb:11.8`, reachable on 3306 over the backend network only: it publishes no host port.

Each site gets its own schema in this one server, with a dedicated user scoped to it; the naming is under [`db_name`](../reference/configuration/bench-basics.md#db-name). Passwords are generated on setup and mounted as Docker secrets from `services/secrets/`.

Storage is a bind mount at `services/mariadb/data/` on Linux and the named volume `fm-mariadb-data` on macOS. The server runs with `utf8mb4` defaults and `--skip-character-set-client-handshake`, and `MARIADB_AUTO_UPGRADE` runs `mariadb-upgrade` when the engine version changes.

```bash
# Shell into the database server
fmx services shell mariadb

# Open a bench's own database
fmx shell mybench -c "bench mariadb"
```

A bench can be pointed at an external server instead; see the [external database guide](../server/external-database.md).

### `postgres` {#postgres}

`postgres:18`, reachable on 5432 over the backend network only: it publishes no host port.

Each bench on Postgres gets its own database and role in this one server. Storage is a bind mount at `services/postgres/data/`. Unlike MariaDB, Postgres has no automatic major-version upgrade: a datadir written by one major refuses to start under the next, so fmx refuses to start the container rather than let it crash-loop, and moving majors needs a dump and restore.

```bash
# Shell into the database server
fmx services shell postgres
```

A bench can be pointed at an external server instead; see the [external database guide](../server/external-database.md).

### `nginx-proxy` {#nginx-proxy}

`jwilder/nginx-proxy:1.11`, publishing 80 and 443. It watches the Docker socket, discovers each bench nginx by its `VIRTUAL_HOST` environment variable and routes by `Host:` header. It enables HTTPS for a domain as soon as `<domain>.crt` and `<domain>.key` appear in `services/nginx-proxy/certs/`.

Access logs use the same JSON format as bench nginx, so both hops feed one ingestion pipeline.

**See also:** [HTTPS certificates](../server/https/ssl.md), [Domains guide](../server/domains.md), [`fmx ssl`](../commands/ssl.md).

---

## Per-bench services

Container names are prefixed `fm__<benchname>__`, with dots in the bench name replaced by underscores.

**Core stack** (`docker-compose.yml`): `frappe`, `nginx`, `socketio`, `schedule`, `redis-cache`, `redis-queue`. The frappe and nginx images are fmx's own; Redis is `redis:8-alpine`, pinned by digest the same way as the global services above.

**Workers** (`docker-compose.workers.yml`): one container per RQ queue, generated from the supervisor configs in the bench's `config/` directory rather than hard-coded. `short-worker` consumes `short,default` and `long-worker` consumes `long,default,short`, so a `default` job is picked up by whichever is free.

Extra queues come from the `workers` key of `common_site_config.json`, each getting its own container. Each container runs `background_workers` RQ processes (default 1, also from `common_site_config.json`); see [Background jobs and workers](../concepts/background-jobs.md).

**Admin tools** (`docker-compose.admin-tools.yml`, only when [`admin_tools`](../reference/configuration/bench-basics.md#admin-tools) is true, off by default on every environment): mailpit at `/mailpit/` catching all outgoing mail, adminer at `/adminer/` for the database. Toggle with `fmx tools enable|disable <bench>`; see the [Admin Tools guide](../develop/admin-tools.md).

All of a bench's services start and stop together with `fmx start` and `fmx stop`. Auto-recovery after a daemon or host restart is governed by [`restart_policy`](../reference/configuration/bench-basics.md#restart-policy).

Inspect the effective stack, images and all, with:

```bash
fmx compose mybench config
fmx compose mybench ps
```

---

**See also:** [Inside the bench container](../reference/bench-container.md), [Processes inside the containers](processes.md)
