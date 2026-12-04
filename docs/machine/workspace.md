# Workspace layout

Every file fmx owns on disk, which of them are yours to edit, and which it rewrites under you.

Everything lives under one root, `~/frappe/` by default. Set `FRAPPE_MANAGER_HOME` before any fmx command to put it somewhere else, and everything below moves with it:

```bash
export FRAPPE_MANAGER_HOME=/srv/frappe
```

One file ignores that variable: `~/.cache/fm/recent_sites.json`, which tracks recently used benches for shell completion and prompts, and is always under your real home directory.

## The root

```
~/frappe/
├── fm_config.toml      global config: ngrok token, DNS credentials, log level, network addressing
├── logs/fm.log         what every fmx command did
├── backups/migrations/ one directory per migration session, named 12-Apr-26--14-30-45
├── archived/           benches set aside by fmx migrate --on-failure=archive
├── locks/              migration.lock and one bench-<name>.lock per bench
├── cache/bake/         where fmx bake stages its build context
├── services/           the shared mariadb, postgres and nginx-proxy stack
└── sites/              one directory per bench
```

`fm.log`'s rotation and level are in [Logs and debugging](../reference/logs.md#fm-log-rotation), the lock files behind [Process locks](../reference/locks.md). `cache/bake/` holds a multi-gigabyte provisioned tree during a bake, which is why it sits here rather than in `/tmp`: that is often a small RAM-backed tmpfs. [`TMPDIR`](../reference/configuration/environment.md#env-other) overrides it.

## Shared services

```
~/frappe/services/
├── docker-compose.yml
├── secrets/                     db_password.txt, db_root_password.txt, postgres_root_password.txt
├── mariadb/{conf,data}/         data/ is Linux only; macOS uses the fm-mariadb-data volume
├── postgres/data/               bind-mounted on every platform
└── nginx-proxy/
    ├── ssl/acmesh/              acme.sh itself, and one directory per issued domain
    ├── ssl/custom/              certificates imported with fmx ssl add --custom
    ├── certs/                   symlinks: what nginx-proxy actually reads
    ├── vhostd/<domain>          the HTTP-to-HTTPS redirect fmx ssl add writes
    └── confd/                   fmx's own snippets, plus server blocks for non-fmx projects
```

The secrets are mounted into their containers as Docker secrets rather than passed as environment variables. The `certs/` symlinks point at **container** paths, because the proxy mounts `ssl/` at `/usr/share/nginx/ssl`; they resolve to the real files under `ssl/acmesh/`, `ssl/dev/` or `ssl/custom/`. In `confd/`, `fm_headers.conf` and `fm-forwarded-trust.conf` are always present and define `$fm_client_scheme` and `$fm_https_suffix`; fmx regenerates both, along with whatever [`fmx services trusted-proxies`](../server/domains.md) writes.

## One bench

```
~/frappe/sites/mybench.localhost/
├── bench_config.toml                   environment, runtime, SSL, upload limit, restart policy, auth
├── docker-compose.yml                  core stack, layered with the two below
├── docker-compose.workers.yml
├── docker-compose.admin-tools.yml
├── backups/migrations/                 bench_config.toml, compose files and a gzipped dump per session
├── configs/adminer/
├── configs/nginx/conf/conf.d/          the bench's server block, rendered from the site map
├── configs/nginx/conf/custom/          drop-ins: yours, except the files named below
├── configs/nginx/conf/http_auth/       the htpasswd file behind fmx auth
├── configs/nginx/logs/                 the JSON access log and the error log
└── workspace/frappe-bench/             the bench itself
```

**fmx owns three files under `custom/` and rewrites them on every `fmx start`**: `real-ip.conf`, derived from the frontend network's subnet, and the two basic-auth files it builds from [`[auth]`](../reference/configuration/security.md#auth). Editing those is pointless. Anything else you put in `custom/` is left alone, including `upload-limit.conf`, which is why an `upload_limit` change goes through `fmx update` rather than the file. [Customizing the bench's nginx](../server/nginx-customization.md) covers the drop-ins.

The server block under `conf.d/` is generated too; hand edits there are lost on the next start.

## Inside the bench

```
~/frappe/sites/mybench.localhost/workspace/frappe-bench/
├── apps/                   frappe, erpnext and your own
├── sites/                  apps.txt, common_site_config.json, and one directory per site
├── logs/                   web, worker and scheduler output
├── config/                 the split *.fm.supervisor.conf files and the gunicorn wrapper
└── env/                    this bench's virtualenv
```

This is the standard Frappe bench directory, and it is the one part of the tree that belongs to frappe and bench rather than to fmx. Use `fmx shell` and `bench` commands rather than editing it by hand.

Two things here depend on the runtime. In `mount`, `apps/` is live-mounted from this directory and `sites/assets` is a real built directory; in `image`, the apps are baked into the image and `assets` is a symlink to the image's own copy. [Runtimes](../concepts/runtimes.md) has the rest of the difference.

Per-site database settings live in `sites/<site>/site_config.json`, Redis and anything a `--site`-less command needs in `sites/common_site_config.json`. [Configuration files](../reference/configuration/index.md) covers which key belongs in which.

---

**See also:** [Configuration files](../reference/configuration/index.md), [When fmx writes to your files](../reference/state-changes.md), [Logs and debugging](../reference/logs.md)
