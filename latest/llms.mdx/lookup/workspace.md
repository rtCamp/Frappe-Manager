# Workspace layout (/lookup/workspace)

Everything lives under one root, `~/frappe/` by default. Set `FMX_HOME` before any fmx command to move it; everything below moves with it, except `~/.cache/fm/recent_sites.json` (shell completion/prompt history, unaffected by the `benches/` rename below), which always stays under your real home directory.

```bash
export FMX_HOME=/srv/frappe
```

## The root [#the-root]

```
~/frappe/
├── fm_config.toml      global config: ngrok token, DNS credentials, log level, network addressing
├── logs/fm.log         what every fmx command did
├── backups/migrations/ one directory per migration session, named 12-Apr-26--14-30-45
├── archived/           benches set aside by fmx migrate --on-failure=archive
├── locks/              migration.lock and one bench-<name>.lock per bench
├── cache/bake/         where fmx bake stages its build context
├── services/           the shared mariadb, postgres and nginx-proxy stack
└── benches/            one directory per bench
```

| Path | See |
|---|---|
| `fm.log` rotation/level | [Logs](/lookup/logs) |
| `locks/` | [Process locks](/lookup/locks) |
| `cache/bake/` override | [`TMPDIR`](/lookup/configuration/environment#env-other) |

## Shared services [#shared-services]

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

Secrets are mounted into their containers as Docker secrets, never as environment variables. `certs/` symlinks point at **container** paths (the proxy mounts `ssl/` at `/usr/share/nginx/ssl`), resolving to the real files under `ssl/acmesh/`, `ssl/dev/` or `ssl/custom/`. `confd/fm_headers.conf` and `confd/fm-forwarded-trust.conf` are always present and fmx-regenerated, defining `$fm_client_scheme`/`$fm_https_suffix`; `fmx services trusted-proxies` (see [`fmx services`](/lookup/commands/services)) also writes here.

## One bench [#one-bench]

```
~/frappe/benches/mybench.localhost/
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

<Callout type="warn" title="Three files under custom/ are not yours">
`real-ip.conf` and the two basic-auth files (built from [`[auth]`](/lookup/configuration/security#auth)) are rewritten on every `fmx start`. The server block under `conf.d/` is regenerated too. Anything else in `custom/`, including `upload-limit.conf`, is left alone; see [Customize bench nginx](/tasks/customize-bench-nginx) for the drop-ins fmx does read.
</Callout>

## Inside the bench [#inside-the-bench]

```
~/frappe/benches/mybench.localhost/workspace/frappe-bench/
├── apps/                   frappe, erpnext and your own
├── sites/                  apps.txt, common_site_config.json, and one directory per site
├── logs/                   web, worker and scheduler output
├── config/                 the split *.fm.supervisor.conf files and the gunicorn wrapper
└── env/                    this bench's virtualenv
```

This is the standard Frappe bench directory: the one part of the tree that belongs to frappe and bench, not fmx. The `sites/` directory here is Frappe's own and keeps its name; fmx's own folder of benches is `~/frappe/benches`. Use `fmx shell` and `bench` commands rather than editing it by hand.

| Runtime | `apps/` | `sites/assets` |
|---|---|---|
| `mount` | live-mounted from the host | a real built directory |
| `image` | from the baked image | from the baked image |

See [Runtimes](/understand/runtimes) for the rest of the difference, [Docker networks, volumes and compose files](/lookup/docker#volumes) for exactly where the `image` runtime's assets symlink points.

Per-site database settings live in `sites/<site>/site_config.json`; Redis and anything a `--site`-less command needs lives in `sites/common_site_config.json`. [Configuration files](/lookup/configuration) covers which key belongs in which.

## What fmx owns, shares, and leaves as durable state [#ownership]

**Owns outright, regenerates without asking** (editing is pointless, nothing written here survives):

| Artifact | Written by | Derived from |
|---|---|---|
| `services/nginx-proxy/confd/fm_headers.conf` | every command | fmx's own template |
| `services/nginx-proxy/confd/fm-forwarded-trust.conf` | every command | the trusted-proxy set and `[proxy]` |
| `services/nginx-proxy/confd/fm-real-ip.conf` | `fmx services trusted-proxies` | that command's arguments |
| `benches/<bench>/configs/nginx/conf/custom/*.conf` | every `fmx start` | the live frontend subnet, bench config |
| `benches/<bench>/workspace/frappe-bench/config/*.fm.supervisor.conf` | `fmx update --reconfigure-supervisor`, `fmx restart` | bench config, host CPU and RAM |
| `benches/<bench>/workspace/frappe-bench/config/fm-web-server.sh` | the same commands | gunicorn sizing, trusted-proxy set |

`fmx code --debugger` is the one near-exception: it overwrites `.vscode/{tasks,launch,settings}.json` with fmx's debug template, or `.zed/debug.json` on an `--editor zed` run, backing up a differing existing file with a timestamp first. Every `fmx code` run also writes `.devcontainer/devcontainer.json`, which is how Zed finds the bench's own container. An image-runtime bench gets the debug files only inside the container, nothing on the host, and no devcontainer file at all.

**Shares with you** (owns only the marked block; content outside it is never touched):

| File | fmx's marker |
|---|---|
| `services/nginx-proxy/vhostd/<domain>` | `# fm:https-redirect`, `# fm:hsts`, `# fm:maintenance`, plus the upload-limit directive |
| bench nginx `custom/` | files fmx wrote, identified by marker; anything else is left alone |
| `config/newrelic.ini` | seeded once if missing, never rewritten |

<Callout type="warn" title="A deleted marker strands the block forever">
fmx can no longer find what it wrote, so it will neither update nor remove it.
</Callout>

**Durable state** (fmx writes these as the command's stated purpose or a migration; an unrelated write is a bug):

- `fm_config.toml`, including `[network]` subnets recorded on first choice and `[proxy]` written by `fmx services ports`
- `services/docker-compose.yml`, including published ports, proxy environment, which database services are switched off
- `benches/<bench>/bench_config.toml`
- each site's `site_config.json`, with one standing exception: `max_file_size` is fmx's, reasserted from `upload_limit` on every `fmx start` (see [`upload_limit`](/lookup/configuration/bench-basics#upload-limit))

**See also:** [Configuration files](/lookup/configuration), [What fmx writes](/lookup/state-changes), [Logs](/lookup/logs)