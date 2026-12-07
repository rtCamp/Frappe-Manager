# Configuration files

Frappe Manager stores settings in TOML configuration files at two scopes:

- **Global**: `~/frappe/fm_config.toml`, machine-wide settings (ngrok tokens, DNS credentials, logging)
- **Per-bench**: `~/frappe/sites/<benchname>/bench_config.toml`, bench-specific settings (environment, SSL, upload limits)

Changes take effect on next `fmx start` or service restart.

!!! warning "Use `fmx update` commands for safe editing"
    These files are managed by fmx. Manual edits may be overwritten or cause validation errors. Use `fmx update` commands whenever possible.

!!! tip "Annotated examples, generated from the schema"
    Every key with its description and default, in one file per scope: [`bench_config.example.toml`](bench_config.example.toml) and [`fm_config.example.toml`](fm_config.example.toml). Both are generated from the models by `just config-example` and a test fails if they fall behind, so they cannot describe a key fmx no longer reads. Every line is commented out: they are references, not starting files, since fmx writes both files itself.

    Comments you add to a real config file are preserved when fmx saves it, so notes about why a value was chosen survive `fmx update` and `fmx migrate`.

---

## Quick reference

### Global config (`fm_config.toml`) {#global-config-example}

The settings an operator actually touches, in one file:

```toml
ngrok_auth_token = "2abc..."

[validation]
enforce_domain_uniqueness = true

[logs]
file_level = "DEBUG"

[output]
theme = "default"   # default | mono | high-contrast
style = "rail"      # rail | box | flat | ascii

[ssl.dns_providers.cloudflare]
api_token = "abc123..."

[ssl.dns_providers.client-zones]
api_token = "def456..."
```

### Bench config (`bench_config.toml`) {#bench-config-example}

The settings an operator actually touches, in one file:

```toml
name = "mybench.localhost"
developer_mode = false
admin_tools = false
environment = "prod"
runtime = "mount"
upload_limit = "50M"
restart_policy = "unless-stopped"
db_name = "fm_mybench_localhost_9f4c1a77d0e35b62"

python_version = "3.13"
node_version = "20"

[sites."mybench.localhost"]
alias_domains = ["www.mybench.com"]

[auth]
user = "admin"
password = "secret123"
web = true
tools = true

[ssl.dns_providers.cloudflare]
api_token = "bench-override-token"

[[ssl.certificates]]
domain = "mybench.com"
ssl_type = "letsencrypt"
challenge_type = "http01"
acme_client = "acme.sh"

[schema]
version = "1.0.0"
```

---

## Global configuration

Settings in `~/frappe/fm_config.toml` apply to all benches and fmx operations.

### `version` (retired) {#version}

Older releases kept a top-level `version` key recording the fmx version that last wrote the file. It carried no meaning of its own and is retired: fmx removes it on the next write, and the migration state below is the only version key. A leftover `version` line in an old file is harmless.

---

### `ngrok_auth_token` {#ngrok-auth-token}

**Default:** `null`  
**Type:** `string | null`  
**File key:** `ngrok_auth_token`

Saved ngrok authentication token for persistent tunneling. Written by `fmx ngrok --save-token`.

```toml
ngrok_auth_token = "2abc..."
```

**See also:** [fmx ngrok command](../commands/ngrok.md)

---

### `validation.enforce_domain_uniqueness` {#validation-enforce-domain-uniqueness}

**Default:** `true`  
**Type:** `boolean`  
**File key:** `[validation]` → `enforce_domain_uniqueness`

When `true`, fmx prevents creating multiple benches with the same domain. When `false`, allows domain conflicts (use with caution: causes nginx proxy conflicts).

```toml
[validation]
enforce_domain_uniqueness = true
```

!!! warning "Nginx conflicts with duplicate domains"
    Setting this to `false` allows creating benches with duplicate domains, but nginx-proxy can only route to one of them. Use unique domains or `alias_domains` instead.

---

### `logs.file_level` {#logs-file-level}

**Default:** `"DEBUG"`  
**Type:** `string`  
**File key:** `[logs]` → `file_level`

Log verbosity written to `~/frappe/logs/fm.log`. Does not affect console output verbosity (use `--verbose` flag for that).

```toml
[logs]
file_level = "DEBUG"
```

**Valid values:** `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`

**See also:** [Logs reference](logs.md)

---

### `logs.container_max_size`, `logs.container_max_files` {#logs-container-caps}

**Defaults:** `container_max_size = "10m"`, `container_max_files = 3`  
**Type:** `string`, `integer`  
**File key:** `[logs]` → `container_max_size` / `container_max_files`

Caps container log files on disk, applied to every service fmx writes into a compose file: `frappe`, workers, mariadb, redis, the proxy, all of it. Docker's default `json-file` driver never rotates on its own, so without a cap a long-running container's output grows on disk for the life of the container. `container_max_size` is docker's own size syntax (`10m`, `512k`, `1g`) for one log file before docker rotates it; `container_max_files` is how many rotated files docker keeps per container. Worst case on disk for one service is `container_max_size` x `container_max_files`; a bench runs about ten services.

```toml
[logs]
container_max_size  = "10m"
container_max_files = 3
```

A compose file fmx already wrote is read as-is and never re-rendered, so a logging block edited by hand survives untouched; a new value here only reaches a compose file that gets written fresh, by `fmx create`, a migration, or anything else that regenerates it.

**See also:** [per-service override](#logs-containers), [Logs reference](logs.md)

---

### `logs.containers` {#logs-containers}

**Default:** (none)  
**Type:** `table of tables`  
**File key:** `[logs.containers.<service>]`

Overrides `container_max_size` and/or `container_max_files` for one compose service, keyed by its service name, for example `[logs.containers.frappe]` or `[logs.containers."long-worker"]`. Each of `max_size` and `max_files` inherits independently from the `[logs]` defaults above: set only `max_size` to raise a chatty service's file size while leaving its file count at the global default, or only `max_files` the other way round.

```toml
[logs.containers.frappe]
max_size = "100m"

[logs.containers.redis]
max_files = 1
```

A worker service only resolves its own entry once fmx has renamed it from the template placeholder, so an override meant for one worker has to name that worker's final name, not the template's.

**See also:** [`container_max_size` / `container_max_files`](#logs-container-caps)

---

### `ssl.dns_providers` {#global-dns-providers}

**Default:** (none)  
**Type:** `table of tables`  
**File key:** `[ssl.dns_providers.<label>]`

DNS-01 credential sets available to every bench on this machine, each stored under a label you choose. The key is a label rather than a provider name, so two Cloudflare accounts sit side by side in one file. A bench's `bench_config.toml` accepts the identical key, and a certificate picks a set by naming its label in `dns_provider`.

```toml
[ssl.dns_providers.cloudflare]
api_token = "token-for-the-main-account"

[ssl.dns_providers.client-zones]
api_token = "token-for-the-client-account"
```

`cloudflare` is not a special table, only the label a certificate that names none falls back to. Store the account you issue most certificates against under it and everything issued without `--dns-provider` picks it up.

**Fields, and the resolution order across both scopes:** [DNS providers](#dns-providers), which documents the identical bench-scoped table.

**Set via:** `fmx ssl dns-config cloudflare --api-token TOKEN` writes the `cloudflare` label; `fmx ssl dns-config cloudflare --name client-zones --api-token TOKEN` writes any other.

**See also:** [DNS providers](#dns-providers), [SSL guide: DNS-01 setup](../guides/ssl.md#dns-01-cloudflare-api-token), [fmx ssl dns-config cloudflare](../commands/ssl.md#fmx-ssl-dns-config-cloudflare)

---

### `output.theme`, `output.style`, `output.colors` {#output}

**Defaults:** `theme = "default"`, `style = "rail"`, `colors = {}`  
**File key:** `[output]` → `theme` / `style` / `colors`

Terminal output appearance for the `fmx` CLI.

```toml
[output]
theme = "default"          # default | mono (color-blind safe) | high-contrast
style = "rail"             # rail | box | flat | ascii

[output.colors]
"fm.env.prod" = "bold magenta"   # per-token style overrides
```

**Env overrides:** `FM_THEME` and `FM_STYLE` win over the config file. `NO_COLOR` is honored automatically.

---

### `network.subnet_cidr`, `network.proxy_ip`, `network.backend_subnet_cidr` {#network}

**Default:** `null` (auto-managed)  
**File key:** `[network]` → `subnet_cidr` / `proxy_ip` / `backend_subnet_cidr`

Static addressing for fmx's two shared Docker networks, picked once on the first `fmx services` setup and reused on every run after that:

- `subnet_cidr`: CIDR of the frontend network, `fm-frontend-network` (e.g. `10.1.0.0/16`), the one every bench's nginx and the global proxy share
- `proxy_ip`: fixed IP of `nginx-proxy` on that network
- `backend_subnet_cidr`: CIDR of the backend network, `fm-backend-network` (e.g. `10.2.0.0/16`), which carries bench-to-database traffic

Both subnets are chosen the same way: fmx checks what Docker already has in use on the host and picks a free `/16` out of `10.0.0.0/8`, preferring `10.1.0.0/16` for the frontend. Once a value is recorded here it is never reassigned, because the networks already exist at those addresses and every container is attached to them. Set one by hand only if fmx's chosen subnet collides with something on your LAN.

---

### `[proxy]` {#proxy}

**Defaults:** `http_port = 80`, `https_port = 443`, `bind` unset (every interface)  
**File key:** `[proxy]`

Where the global proxy publishes, on the HOST side only. These are PUBLISH mappings (`<port>:80`, `<port>:443`), never the ports nginx listens on inside the container: the container always listens on 80/443, because every bench resolves its own domains to the proxy's container address, and moving the internal listener would break every site's server-side call to itself.

- `http_port`: host port published to the proxy's container `:80`
- `https_port`: host port published to the proxy's container `:443`
- `bind`: host address the proxy publishes on. Absent means every interface

```toml
[proxy]
http_port  = 8080
https_port = 8443
bind       = "127.0.0.1"
```

**Written by:** `fmx services ports --http <port> --https <port> [--bind <addr>] [--yes]`. On a host with no services stack yet it only writes the setting and creates nothing; on a live host it patches the running compose file's publish mapping and recreates the proxy container instead, a brief outage for every bench on the host, so it asks before doing so (`--yes` skips the prompt). Not meant to be hand-edited on a live host: changing a published port here has no effect until the proxy container is recreated, which only `fmx services ports` does.

**See also:** [fmx services command reference](../commands/services.md)

---

### `[prune]` (global) {#fm-prune}

**Defaults:** `keep_backup_sessions = 3`, `keep_log_archives = 3`, `rotate_logs_over = "10M"`
**File key:** `[prune]`

Retention for the disk-hygiene commands, [`fmx prune`](../commands/prune.md) and [`fmx services prune`](../commands/services.md#fmx-services-prune). Nothing in fmx cleans up on its own: these values only take effect when one of those commands runs. A bench's own `[prune]` table (below) overrides per key; command flags override both for one run.

```toml
[prune]
keep_backup_sessions = 3      # backup sessions kept per backups/migrations and backups/workers dir
keep_log_archives    = 3      # rotated .gz files kept per log file
rotate_logs_over     = "10M"  # only log files larger than this get rotated
```

---

### `schema` {#fm-schema}

**File key:** `[schema]` → `version`

fmx version the global services & configuration were last migrated to, stamped by `fmx services migrate` (the same key name the per-bench ledger uses in `bench_config.toml`). Do not edit. fmx reads `[schema].version`; it still accepts the older `[migration_state]` table and the `migrated_to` / `system_migrated_to` key spellings on read, rewriting them to the new names on the next migration.

```toml
[schema]
version = "1.0.0"
```

---

## Bench configuration

Settings in `~/frappe/sites/<benchname>/bench_config.toml` apply to a single bench.

### `name` {#name}

**Default:** (set on creation)  
**Type:** `string`  
**File key:** `name`

Bench hostname and primary domain. Must be unique if `validation.enforce_domain_uniqueness = true`.

```toml
name = "mybench.localhost"
```

!!! info "Immutable after creation"
    Cannot be changed after creation (requires bench recreation). This value determines:
    
    - Bench directory name: `~/frappe/sites/mybench.localhost/`
    - Container prefix: `fm__mybench_localhost__*`
    - Default URL: `http://mybench.localhost`

---

### `developer_mode` {#developer-mode}

**Default:** `true` (dev environment), `false` (prod environment); always `false` on image runtime  
**Type:** `boolean`  
**File key:** `developer_mode`

Frappe Developer Mode toggle. When `true`, enables debug toolbar, disables caching, shows detailed error pages.

```toml
developer_mode = true
```

!!! warning "Refused on image runtime"
    `developer_mode = true` cannot be combined with `runtime = "image"`. DocType authoring writes app *source* files, and standard doctypes only sync files into the database, never back, so those writes would land in the container's ephemeral layer and be lost on the next deploy. `fmx create` rejects both the flag and a config overlay that sets it. Runtime is fixed at create time, so an image bench cannot gain developer mode: create a mount bench instead, seeding it from the same release with `fmx create NAME --apps-from REPO:TAG` if you want the same code.

**Change via:** `fmx update BENCH --developer-mode enable|disable` (needs an editable workspace: mount runtime)

**See also:** [Environments guide](../concepts/environments.md), [fmx update command](../commands/update.md)

---

### `admin_tools` {#admin-tools}

**Default:** `false` (every environment, at create time)  
**Type:** `boolean`  
**File key:** `admin_tools`

Enable Mailpit (email testing) and Adminer (database UI) containers. Off by default: Adminer is a full database console routed on the bench's own hostname, and a dev bench is not always a laptop, so `fmx create` never turns it on for you, even with `--environment dev`. Routing only: enabling this does not protect the tools, `fmx auth enable BENCH --tools` does, as a separate step.

```toml
admin_tools = true
```

**Access URLs (when enabled):**

- Mailpit: `http://<benchname>/mailpit/`
- Adminer: `http://<benchname>/adminer/`

**Change via:** `fmx tools enable|disable BENCH`

**See also:** [`[auth]`](#auth), which puts a password prompt in front of these tools

---

### `environment` {#environment-type}

**Default:** `"dev"`  
**Type:** `"dev" | "prod"`  
**File key:** `environment` (legacy key `environment_type` is still read)

Environment profile determining web server, restart policy, and the default setting for `developer_mode`.

```toml
environment = "prod"
```

| Aspect | `dev` | `prod` |
|---|---|---|
| Web server | Frappe dev server (Werkzeug, hot reload) | Gunicorn (`gthread`, workers = min(CPU cores, RAM/256MB)) |
| Restart policy | `no` (manual start) | `unless-stopped` (auto-recovery) |
| Developer mode | ON by default | OFF by default |
| Logs | `web.dev.log` (single file) | `web.log` + `web.error.log` (split) |

!!! warning "Switching recreates only the frappe container"
    `fmx update -e` recreates the frappe web container alone: workers, nginx, Redis and MariaDB keep running. `developer_mode` is left exactly as it is, so the default in the table above applies at create time only; change it afterwards with `--developer-mode`. `admin_tools` is unrelated to environment entirely now; see [`admin_tools`](#admin-tools) and `fmx tools enable|disable`.

**Change via:** `fmx update BENCH --environment dev|prod`

**See also:** [Environments guide](../concepts/environments.md)

---

### `upload_limit` {#upload-limit}

**Default:** `"50M"`  
**Type:** `string`  
**File key:** `upload_limit`

Maximum file upload size, bench-wide. A single site can set its own [`upload_limit`](#site-upload-limit) instead; this is the value every site without one falls back to. The bench has to be running: `fmx update` refuses a stopped one, because it writes and reloads every layer that enforces the limit.

| Layer | What is written |
|---|---|
| `bench_config.toml` | `upload_limit`, normalised to uppercase |
| `workspace/frappe-bench/sites/<site>/site_config.json` | Frappe's `max_file_size`, in bytes, for **every** site the bench serves |
| `configs/nginx/conf/custom/upload-limit.conf` | `client_max_body_size` for the bench's own nginx |
| `services/nginx-proxy/vhostd/<domain>` | `client_max_body_size` on the global proxy, for each of the bench's domains |

Both nginx layers are reloaded in place, so nothing restarts and no container is recreated.

```toml
upload_limit = "500M"
```

!!! warning "`max_file_size` is fmx's, inside a file that is otherwise yours"
    `site_config.json` is Frappe's file and holds keys fmx never touches, but `max_file_size` is not one of them: every `fmx start` puts it back to match `upload_limit`, so an edit made there is reverted the next time the bench starts. fmx says so when it happens. Change the limit with `fmx update BENCH --upload-limit`, which writes all four layers at once.

    It is written for every site, not only the one named after the bench. Writing just that one left sites added later on Frappe's own default while both nginx layers advertised the bench's limit, so an upload under the bench limit but over Frappe's was accepted by nginx and then refused by the app.

**Valid formats:** digits followed by `M` or `G`, case-insensitive (`50M`, `500M`, `1G`), stored uppercased. The units are binary, so `100M` becomes `104857600` bytes. Bare byte counts and a `K` suffix are rejected even though nginx itself accepts them.

**Change via:** `fmx update BENCH --upload-limit 500M`

!!! info "There is no compose variable for this"
    The bench's nginx service used to also carry a `CLIENT_MAX_BODY_SIZE` environment variable, described as the value the proxy reads. It was read by nothing: the pinned `jwilder/nginx-proxy` template contains no `client_max_body_size`, and neither does any fmx template. Because `fmx update --upload-limit` does not re-render compose, that copy also went stale the moment the limit changed. It is no longer written, and it is removed from a bench's compose file the next time anything regenerates it.

!!! tip
    Avoid editing proxy or nginx files by hand; `fmx update` writes every layer consistently and reloads nginx for you. Frappe's own **System Settings, Max Attachment Size** can still impose a lower limit from inside the application.

---

### `restart_policy` {#restart-policy}

**Default:** `"no"` (dev), `"unless-stopped"` (prod)  
**Type:** `"no" | "always" | "on-failure" | "unless-stopped"`  
**File key:** `restart_policy`

Docker Compose restart policy for all bench services (frappe, workers, nginx, Redis).

```toml
restart_policy = "unless-stopped"
```

| Policy | Behavior |
|---|---|
| `no` | Never restart (manual start only) |
| `always` | Always restart (even after manual stop) |
| `on-failure` | Restart only on crash (exit code ≠ 0) |
| `unless-stopped` | Restart unless manually stopped (**recommended for prod**) |

**Change via:** `fmx update BENCH --restart-policy unless-stopped`

---

### `[sites."<site>"]` {#sites}

**Default:** one entry, the site created with the bench  
**Type:** `table per site name`  
**File key:** `[sites."<site>"]`

The sites this bench serves. One table per site, keyed by the site's own name, which is not
necessarily the bench's: `fmx create shop` makes a bench called `shop` serving a site called
`shop.localhost`.

This table is the record of which sites exist. fmx acts on what is written here and never on what
it merely finds on disk, which is why a site created by hand with `bench new-site` is reported
rather than adopted.

```toml
[sites."mybench.localhost"]
alias_domains = ["www.mybench.com", "alt.mybench.com"]

[sites."shop.example.com"]
```

An entry with no keys is a complete record: it says the bench serves that site on the fmx-managed
`mariadb` container with no aliases.

**Change via:** `fmx create BENCH/SITE` to add one, `fmx delete BENCH/SITE` to remove one.

---

### `[sites."<site>"].alias_domains` {#alias-domains}

**Default:** `[]`  
**Type:** `array of strings`  
**File key:** `alias_domains`, inside that site's table

Additional hostnames this SITE answers on. Each alias can have its own SSL certificate.

```toml
[sites."mybench.localhost"]
alias_domains = ["www.mybench.com", "alt.mybench.com"]
```

!!! warning "Per site, not per bench"
    This key belongs to a site's table. A bench serving several sites has to say which one an
    alias reaches, because a hostname routes to exactly one schema. Written at the TOP LEVEL of
    `bench_config.toml` it does nothing: the alias simply does not exist, though fmx now warns
    about the unrecognised key rather than loading it in silence. `fmx migrate` moves a top-level
    list from an older bench under its primary site.

**Change via:** `fmx domain add BENCH www.example.com,alt.example.com` / `fmx domain remove BENCH/www.example.com`

**See also:** [fmx ssl add command](../commands/ssl.md)

---

### `[sites."<site>"].upload_limit` {#site-upload-limit}

**Default:** (absent, falls back to the bench's [`upload_limit`](#upload-limit))  
**Type:** `string | null`  
**File key:** `upload_limit`, inside that site's table

Maximum upload size for just THIS site's hostnames, overriding the bench default. Same format as the bench-level key: digits followed by `M` or `G`.

```toml
[sites."shop.example.com"]
upload_limit = "200M"
```

Written to the same three places as the bench-level key, scoped to the one site: that site's `max_file_size` in `site_config.json`, the proxy's per-domain `vhost.d/<domain>` fragment for each of its domains (including its [`alias_domains`](#alias-domains)), and the bench's own nginx conf. A bench-level `fmx update BENCH --upload-limit` leaves a site that set its own alone; `fmx info BENCH` marks which sites carry an override of their own versus inheriting the bench default.

**Change via:** `fmx update BENCH/SITE --upload-limit 200M`

---

### Which site a bench-scoped command means {#primary-site}

`fmx shell BENCH`, `fmx switch BENCH`, `fmx ssl add BENCH/DOMAIN` and every other command that names
a bench without naming a site has to pick one. That site is called the bench's PRIMARY, and it is
not stored in `bench_config.toml`: it is resolved, in this order.

1. **`default_site` from `common_site_config.json`**, when it names a site the bench records.
   This is Frappe's own answer to the same question, the one `bench use <site>` writes and the one
   a bare `bench` command inside the container obeys. fmx writes it when it creates a bench's first
   site, and `fmx migrate` fills it in for a bench that predates that.
2. **The site named after the bench**, in either spelling: `shop` for a bench called `shop`, or
   `shop.localhost` for one whose name is not already a hostname. This is the relationship
   `fmx create shop` establishes.
3. **The only site there is**, when the bench serves exactly one.
4. Otherwise **no primary**, and a bench-scoped command refuses rather than guess. Address the
   site explicitly: `fmx shell BENCH/SITE`.

A site whose `sites/<site>/site_config.json` is missing is skipped by every rule above, including
the first. Frappe cannot open such a site, so choosing it would give fmx a primary that no command
could act on. `fmx info` lists those entries under `missing`.

!!! info "`bench use` moves it"
    Because rule 1 reads Frappe's file, running `bench use other.localhost` inside `fmx shell`
    changes which site fmx's bench-scoped commands mean, too. That is deliberate: one question, one
    answer, one place to write it. Run `fmx info BENCH` to see which site fmx currently resolves
    to, marked `● primary`.

**See also:** [`[sites."<site>"]`](#sites)

---

### `db_name` {#db-name}

**Default:** (auto-generated)  
**Type:** `string`  
**File key:** `db_name`

Schema this bench's site uses on the fmx-managed `mariadb` container. Generated at creation as `fm_<name>_<16 hex chars>`, where `<name>` is the bench name with every `.` and `-` replaced by `_`.

```toml
db_name = "fm_mybench_localhost_9f4c1a77d0e35b62"
```

!!! danger "Do not modify manually"
    Changing this value points the bench at a schema that does not exist. fmx expects the database name to match this field exactly.

!!! info "Unused on an external database"
    A site with a [`[sites."<site>".database]`](#sites-database) entry lives on that server, under `[database]` `name`. `db_name` is still generated and stored, but nothing reads it for that site.

---

### `github_token` {#github-token}

**Type:** `string | null`, create-time input only, never written to `bench_config.toml`

GitHub Personal Access Token for cloning a private app repository. This is a command-line input, not a config key: fmx reads it for the `fmx create` run that needs it and never persists it, the same way it refuses to persist `db_admin_password` and `db_password`. A token copied into the file would outlive the command that needed it and sit readable by anything that can read the bench's config, with no way for fmx to notice it had been revoked.

Supply it per run, or export it so every run in the shell picks it up without retyping it:

```bash
export GITHUB_TOKEN=ghp_...
fmx create BENCH --apps myorg/private-app
```

**Required permissions:** `repo` (full control of private repositories)

**Set via:** `fmx create BENCH --github-token ghp_...` or the `GITHUB_TOKEN` environment variable

**See also:** [fmx create command](../commands/create.md)

---

### `python_version` {#python-version}

**Default:** (auto-detected from frappe app)  
**Type:** `string | null`  
**File key:** `python_version`

Python version override. Auto-detected on creation from the frappe app's `pyproject.toml` (`[project]` `requires-python`, or Poetry's `tool.poetry.dependencies.python`).

```toml
python_version = "3.13"
```

**Set via:** `fmx create BENCH --python 3.13` or `fmx update BENCH --python 3.13`

---

### `node_version` {#node-version}

**Default:** (auto-detected from frappe app)  
**Type:** `string | null`  
**File key:** `node_version`

Node.js version override. Auto-detected on creation from the frappe app's `package.json` (`engines.node`).

```toml
node_version = "20"
```

**Set via:** `fmx create BENCH --node 20` or `fmx update BENCH --node 20`

---

### `[auth]` {#auth}

**Default:** both surfaces open, admin tools included  
**File key:** `[auth]`

HTTP basic auth for the bench's two nginx surfaces: `web` (frappe and socketio, every path bar the admin tools) and `tools` (`/adminer/` and `/mailpit/`). The two surfaces have separate credentials: `tools_user`/`tools_password` guard the admin tools, falling back to `user`/`password` when unset, which is what every bench does until you set tools credentials explicitly. The bench nginx enforces both surfaces.

This table is what every site of the bench follows. A single site can override the web half with a `[sites."<name>".auth]` table of its own, described below.

| Key | Default | Meaning |
|---|---|---|
| `user` | `admin` | basic auth username for the web surface, and the tools surface's fallback |
| `password` | generated | basic auth password for the web surface, and the tools surface's fallback; minted on first enable |
| `web` | `false` | prompt on the frappe and socketio surface |
| `tools` | `false` | prompt on the admin tools paths |
| `tools_user` | falls back to `user` | basic auth username for the admin tools only |
| `tools_password` | falls back to `password` | basic auth password for the admin tools only |
| `allow_ips` | `[]` | addresses or CIDRs that skip the prompt |
| `allow_paths` | `[]` | path prefixes served without a prompt, web surface only |

#### Separate credentials for the admin tools {#auth-tools-credentials}

`tools_user` and `tools_password` exist so the admin tools can carry their own login, distinct from the one that guards frappe and socketio. Neither is required: leave them unset and the tools surface uses `user`/`password`, which is what every bench did before these two fields existed. Set only `tools_password` to keep the same username on both surfaces with a different password, or set both for a fully separate tools login.

!!! info "Why `tools` no longer defaults true"
    Protection is something `fmx auth` records, never something a model default claimed for you. The old `true` meant every bench's config stated its admin tools were guarded whether or not anyone had asked, which then needed something to mint a password later just to keep that claim true. Nothing mints one while rendering nginx config any more: `fmx auth enable BENCH --tools` is the only thing that creates a tools password now, in its own run, and `fmx tools enable` warns when it has routed a surface that call has not protected.

```toml
[auth]
user = "admin"
password = "secret123"
web = true
tools = true
allow_ips = ["203.0.113.0/24"]
allow_paths = ["/api/method/payment_webhook"]

# optional: a separate login for the admin tools, instead of reusing user/password above
tools_user = "ops"
tools_password = "tools-secret"
```

**Change via:** `fmx auth enable BENCH --web --tools` turns both surfaces on with one shared credential. Name a surface to give it its own: `fmx auth enable BENCH --tools --user ops --password -` sets `tools_user`/`tools_password` without touching the web surface's `user`/`password`. `fmx auth status BENCH` reports the current state.

#### Per-site auth {#site-auth}

`[sites."<name>".auth]` gives one site its own prompt and its own credentials, and leaves the bench's other sites serving exactly as before. It carries the same keys as `[auth]` except `tools`, `tools_user` and `tools_password`, which are bench-wide: there is one Adminer and one Mailpit per bench and both answer on every hostname it serves, so protecting them for one site would leave the same tools reachable unprotected on its neighbours. A site with no `auth` table of its own follows the bench's.

```toml
[auth]
web = true
password = "bench-secret"

[sites."b.example.com".auth]
web = true
user = "customer"
password = "site-secret"
```

**Change via:** `fmx auth enable BENCH/SITE --web`; `fmx auth status BENCH/SITE` reports whether that site has its own auth or inherits the bench's.

On disk each site's directives land in `configs/nginx/conf/custom/<site>/auth.conf`, which the bench nginx includes from that site's server block only. Basic auth is a server-context directive, so this is what makes a per-site prompt possible at all.

A bench whose nginx conf predates per-site server blocks cannot serve this: the conf is rendered once at the nginx container's first boot, so it reflects whatever image created the bench. `fmx auth enable BENCH/SITE` is refused there rather than recording an override nginx would never read, and a `[sites."<name>".auth]` table already on disk is reported as not enforced while the whole bench follows `[auth]`. Update the bench's nginx image, then `fmx restart BENCH --nginx --recreate`.

#### Per-site admin tools {#site-admin-tools}

`[sites."<name>".serve_admin_tools]` decides whether `/adminer/` and `/mailpit/` are routed from that site's hostnames. Absent means the site follows the bench's top-level `admin_tools`.

This is routing only. There is one Adminer and one Mailpit container per bench and the bench-level `admin_tools` is what starts and stops them, so it acts as a floor: nothing is routed while the containers are off.

```toml
admin_tools = true

[sites."b.example.com"]
serve_admin_tools = false
```

**Change via:** `fmx tools disable BENCH/SITE`. The same command without a site part addresses the bench and starts or stops the containers instead.

A site with no route carries no `location ^~ /adminer/` in its server block at all, so the request falls through to Frappe. That is a reduction rather than a second lock: every hostname reaches the same container pair, so a per-site password would be a bypass, which is why `fmx auth` refuses a site part for `--tools`.

!!! warning "Stored in plaintext"
    The password is stored unencrypted in the TOML file, and basic auth sends it base64-encoded on every request. Restrict file permissions and only enable a surface on a bench with TLS:

    ```bash
    chmod 600 ~/frappe/sites/<benchname>/bench_config.toml
    ```

---

### SSL certificates {#ssl-certificates}

**Default:** (none)  
**Type:** `array of tables`  
**File key:** `[[ssl.certificates]]`

List of SSL certificates for the primary domain and aliases. Each domain gets an individual certificate entry under the `[ssl]` table.

```toml
[[ssl.certificates]]
domain = "mybench.com"
ssl_type = "letsencrypt"
challenge_type = "http01"
acme_client = "acme.sh"

[[ssl.certificates]]
domain = "www.mybench.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"
acme_client = "acme.sh"

[[ssl.certificates]]
domain = "internal.mybench.com"
ssl_type = "custom"
```

**Certificate fields:**

- `domain`: hostname this certificate covers
- `ssl_type`: `"letsencrypt"`, `"dev"` for a certificate from fmx's local CA (`fmx ssl add --dev`), or `"custom"` for an operator-supplied certificate imported by `fmx ssl add --custom`. `"disable"` is accepted on read and means no certificate; fmx never writes such an entry, it drops the domain from the array instead
- `challenge_type`: `"http01"` or `"dns01"`, Let's Encrypt only. Absent, it defaults to `"http01"`
- `acme_client`: always `"acme.sh"`, Let's Encrypt entries only
- `dns_provider`: label of the [`[ssl.dns_providers]`](#dns-providers) entry that authenticates this domain's DNS-01 challenge, written by `fmx ssl add --dns-provider`. Absent means the label `cloudflare`. A label that exists at neither scope is an error, not a fallback
- `delegation_cname`: delegated zone for `_acme-challenge`, written by `fmx ssl add --cname`
- `hsts`: the `Strict-Transport-Security` header value the global proxy sends for every domain the bench serves, or `"off"` (the default), which sends no such header at all. Any other value is sent verbatim on every HTTPS response for the domain, error responses included. fmx applies it where TLS actually terminates: a marked `# fm:hsts` block in the proxy's `vhost.d/<domain>` file, which also strips the header the bench's own nginx image hardcodes, so `"off"` genuinely means absent. The block is written on `fmx start`, at bench creation and on site add, so an existing bench picks up a change on its next start, with no image rebuild. There is no flag for it; set it here. Only the primary domain's certificate is consulted
- `enabled`: `true` by default. `false` leaves the entry in the file but makes issuance and renewal a no-op for that domain. No flag writes it

!!! note "Browsers may still hold a pin from before `hsts` worked"
    Until v1.0.0 every bench sent `Strict-Transport-Security: max-age=63072000; includeSubDomains; preload` on HTTPS responses regardless of this setting, because the bench nginx image hardcoded it and nothing stripped it at the proxy. A browser that visited an fmx-served site over HTTPS in that era cached a two-year HTTPS-only pin for the domain and its subdomains. The fix stops new pins; it cannot retract one already issued: those visitors keep being forced to HTTPS until the pin expires or is cleared per browser (`chrome://net-internals/#hsts` in Chrome and Edge, "Forget About This Site" in Firefox).

A `custom` entry records only the domain, the type and the shared flags above: the imported bytes live under `~/frappe/services/nginx-proxy/ssl/custom/<domain>/`, and fmx keeps no record of the original `--cert`/`--key`/`--ca` paths. `fmx ssl renew` never renews one, because fmx does not rotate a certificate it did not issue; re-run `fmx ssl add BENCH/DOMAIN --custom` with the replacement files instead. The [HTTPS certificates](../guides/ssl.md#custom-certificates) covers the import and its validation.

That is the whole entry, and an unrecognised key in one is an error. A certificate never holds a credential: DNS-01 credentials are resolved from [`[ssl.dns_providers]`](#dns-providers) at issuance and again at every renewal. Earlier releases copied the global token onto every certificate, which put a secret in this world readable file and kept it working after `fmx ssl dns-config cloudflare --remove` had reported success; the 1.0.0 migration moves any such copy into `[ssl.dns_providers]` and deletes it from the certificate.

**Managed by:** `fmx ssl add`, `fmx ssl remove`, `fmx ssl renew`, `fmx ssl list`

**See also:** [HTTPS certificates](../guides/ssl.md), [fmx ssl commands](../commands/ssl.md)

---

### DNS providers {#dns-providers}

**Default:** (none)  
**Type:** `table of tables`  
**File key:** `[ssl.dns_providers.<label>]`

Named DNS-01 credential sets. The table key is a **label** you choose, not a provider name, so one bench can hold certificates authenticated against different Cloudflare accounts, or against different least-privilege tokens for the same account. The global `~/frappe/fm_config.toml` accepts the same key, so a labelled set can be shared by every bench or confined to one.

Each entry accepts:

- `provider`: which DNS API drives the challenge. `"cloudflare"` is the default and, today, the only accepted value. The field exists because the table key is a label rather than a provider name
- `api_token`: scoped Cloudflare API token, the recommended credential
- `api_key`: legacy Cloudflare Global API Key. It grants full account access and cannot be scoped or revoked in isolation, so prefer `api_token`. Requires `email`
- `email`: Cloudflare account email. Required with `api_key`, unused with `api_token`

!!! tip "Required scoped permissions"
    An API token needs:

    - **Zone → DNS → Edit** for the target zones
    - **Zone → Zone → Read** for all zones

    Create at: [Cloudflare Dashboard → My Profile → API Tokens](https://dash.cloudflare.com/profile/api-tokens)

Two accounts on one bench:

```toml
[ssl.dns_providers.cloudflare]
api_token = "token-for-the-main-account"

[ssl.dns_providers.client-zones]
api_token = "token-for-the-client-account"

[[ssl.certificates]]
domain = "mybench.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"

[[ssl.certificates]]
domain = "client.example.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"
dns_provider = "client-zones"
```

`mybench.com` names no label, so it authenticates with the entry labelled `cloudflare`. `client.example.com` names `client-zones` and authenticates against that account instead.

**How a certificate's credentials are resolved:**

| Certificate | Lookup order | Nothing matched |
|---|---|---|
| `dns_provider = "<label>"` | that label in the bench table, then that label in the global table | error naming the missing label and listing the labels that do exist |
| no `dns_provider` | the label `cloudflare` in the bench table, then in the global table | error: no DNS-01 credentials configured |

There is no third tier. A machine set up before 1.0.0 kept its default Cloudflare credential in a table of its own in `~/frappe/fm_config.toml`, consulted after the labels; the 1.0.0 migration moves that credential to the `cloudflare` label here, after which it is an ordinary labelled set a certificate can also name explicitly. See the [migration history](migration-history.md#inventory).

A named label is never quietly substituted. If a certificate sets `dns_provider = "client-zones"` and no `client-zones` entry exists at either scope, issuance and renewal fail. Falling back would authenticate against whichever account happened to be configured and report success, which is the one outcome worth failing over.

**Set via:** `fmx ssl dns-config cloudflare BENCH --name client-zones --api-token TOKEN`, or the same command without `BENCH` to store the label globally. Drop `--name` to write the `cloudflare` label instead. The [command reference](../commands/ssl.md#fmx-ssl-dns-config-cloudflare) has the full scope matrix.

**See also:** [`ssl.dns_providers` in the global file](#global-dns-providers), [HTTPS certificates](../guides/ssl.md)

---

### An unfinished SSL add/remove: `[ssl.pending]` {#ssl-pending}

`fmx ssl add` and `fmx ssl remove` record a `[ssl.pending."<domain>"]` marker to disk before doing anything irreversible, before acme.sh issues a certificate or an existing one's symlinks are unlinked, and clear it in the same save that records the operation's own outcome. A marker that survives means a kill or crash left that domain mid-operation: an unfinished `add` may already have a certificate live (symlinked, serving) with no `[[ssl.certificates]]` entry, so `fmx ssl renew` does not know it exists and it silently expires unrenewed; an unfinished `remove` may already have deleted the files without telling the proxy, so its next reload can fail. `fmx info` and `fmx ssl list` both show an `unfinished` row naming the domain and the action, plus the command that finishes or undoes it, and `fmx ssl renew` names the stuck domain and reports the bench as failed (exit 1) instead of silently skipping it, while the bench's other, recorded certificates still renew.

The way out: `fmx ssl add BENCH/DOMAIN` finishes an unfinished add, and `fmx ssl remove BENCH/DOMAIN` either finishes an unfinished remove or undoes an unfinished add, using the recorded `ssl_type` to find the right certificate files when no `[[ssl.certificates]]` entry exists yet to read it from.

| Key | Default | Meaning |
|---|---|---|
| `domain` | required | the domain this add/remove is acting on |
| `action` | required | `"add"` or `"remove"` |
| `ssl_type` | `""` | the certificate type being added or removed; empty for a `remove` record whose certificate is still in `[[ssl.certificates]]`, carried over when a `remove` instead undoes an abandoned `add` |
| `started_at` | required | ISO 8601 UTC timestamp this operation began recording |

```toml
[ssl.pending."shop.example.com"]
domain = "shop.example.com"
action = "add"
ssl_type = "letsencrypt"
started_at = "2026-07-28T10:31:05Z"
```

---

### `runtime` {#runtime}

**Default:** `"mount"`  
**Type:** `"mount" | "image"`  
**File key:** `runtime`

Bench runtime model:

| Runtime | Behavior |
|---|---|
| `mount` | App code lives in `workspace/frappe-bench/` on the host and is live-mounted into the containers. Editable; the default for development. |
| `image` | App code is baked into an immutable image (built by `fmx bake`); the workspace holds only sites/config. Deploys happen by switching image tags. |

**Change via:** `fmx create --runtime`, at create time only. `fmx update` does not accept `--runtime`, and there is no command that changes a bench's runtime afterwards; see [Runtimes](../concepts/runtimes.md) for what to do instead.

**See also:** [Deployment](../deploy/index.md)

---

### `image`, `base_image`, `apps_from` {#images}

**Default:** `null`  
**Type:** `string | null`

| Key | Applies to | Meaning |
|---|---|---|
| `image` | image runtime | App image repository, the pre-built app image the bench runs. Set by `fmx create --runtime image --app-image <repo:tag>`, which persists the repo half here, and by `fmx bake --app-image`, which bakes into it. fmx manages the `:tag` separately through [`[deployments].current.app_image`](#deployments), rewritten by `fmx switch` on every deploy, so this key is the repo and never the running image |
| `base_image` | mount runtime | The base frappe image (`repo:tag`) the frappe/socketio/schedule/workers containers **run from**, under your editable workspace. Set by `fmx create --app-image`, and static once set: nothing rewrites it. Not the same key as [`[build].base_image`](#deploy-tables), which is what a bake builds from |
| `apps_from` | mount runtime | Provenance record: the baked image the workspace was seeded from at create (`fmx create --apps-from`). Read once at create and never again, unlike `base_image`, which the containers run from at every start |

---

### `[switch]`, `[build]` {#deploy-tables}

Every key that drives the bake/switch pipeline (`fmx bake`, `fmx switch`, `fmx prune`). For what the pipeline does with them, see the [Deployment overview](../deploy/index.md).

**`[build]`** (read by `fmx bake`):

| Key | Default | Meaning |
|---|---|---|
| `source` | `"provision"` | `provision` = clone + install fresh (reproducible); `workspace` = snapshot the bench's on-disk workspace, which needs a real bench (a standalone `fmx bake` rejects it) |
| `base_image` | fmx's published base (`ghcr.io/rtcamp/frappe-manager-frappe:v<fmx version>`) | the image the runtime Dockerfile **builds from** during a bake, and the image the provisioning containers run. Set by `fmx bake --base-image`. Not the same key as the top-level [`base_image`](#images), which is what a mount bench's containers run from |
| `python_version` | the bench's create-time / auto-detected version | Python toolchain (uv) baked into the image |
| `node_version` | the bench's create-time / auto-detected version | Node toolchain (fnm) baked into the image |
| `platform` | native / auto-detected | target architecture (see [Platforms](../deploy/transports.md#platforms-cpu-architectures)) |
| `include` | `[]` | extra host paths baked in (`src` or `src:dest`) |
| `push` | `false` | push the built image pair to the registry after building. `fmx bake --push` / `--no-push` overrides it either way. A bake that does not push still loads the image into the local daemon, so a same-host `fmx switch` needs no registry |

**`[switch]`** (read by `fmx switch`):

| Key | Default | Meaning |
|---|---|---|
| `migrate` | `true` | `true` / `false`: run `bench migrate` during the deploy, once per site the bench serves (there is no detect-it-for-me mode; see the note below). A stopped bench refuses a migrating switch outright, naming `fmx start` as the fix, since a schema step needs the bench it's changing to be up |
| `migrate_timeout` | `300` | seconds the one-shot migrate may run before it is killed, applied per site (`0` disables the budget) |
| `migrate_command` | (none) | custom migrate command override; run once exactly as written, since it replaces the site selector too |
| `startup_timeout` | `300` | seconds a newly started frappe container may take to answer before the deploy's health gate calls it failed; a boot budget, not a per-request timeout |
| `maintenance` | `"drain"` | `"drain"` / `"migrate"` / `"never"`: the maintenance window for schema-changing steps (migrate or `--restore-db`). See [The maintenance window](../deploy/index.md#the-maintenance-window) below; `fmx switch --maintenance VALUE` overrides it for one run |
| `backup_db` | `true` | `true` / `false` / `"auto"` (dump only when a schema step runs); one dump per site, since each site has its own schema. If a dump fails for a site a migrating switch is about to touch, the switch stops before migrating or swapping, regardless of `rollback_db`, and the old image keeps serving; `backup_db = false` is the only way to migrate without a dump |
| `rollback_image` | `true` | on a failed health gate: re-pin the previous image, but only if this deploy never migrated a schema. Once a schema has moved, the bench parks instead (see [`[deployments.in_progress]`](#deployments)) rather than rolling back (code only, never touches the DB) |
| `rollback_db` | `false` | on failure, also restore every touched site's DB dump (requires `backup_db`). The image only rolls back once every touched site's dump has been restored; if any restore is declined or fails, the bench parks instead |
| `install_apps` | `true` | during finalize, install apps the new image carries that a site does not have yet, computed per site from its own `bench list-apps` (the image is asked directly, so it works on any switch) |
| `keep_releases` | `7` | retention used by `fmx prune` |
| `common_site_config` | (none) | keys merged into `common_site_config.json` during finalize |
| `site_config` | (none) | keys merged into every site's `site_config.json` during finalize |
| `hooks` | (none) | switch hooks, one table per phase: `before_migrate`, `after_migrate`, `before_restart`, `after_restart`, and the terminal `after_switch`. Each runs in the container, and each has a `host.*` variant that runs on the host; see [Switch hooks](../deploy/index.md#switch-hooks) |

!!! info "Why `migrate` has no detect-it-for-me mode"
    The key is `true` or `false`. fmx cannot work out for you whether a given deploy needs a schema step: a DocType field change ships with no patch and no app version bump, so probing the new image for pending patches and app-version drift reports "clean" while `bench migrate` would still run `sync_schema` and alter the table. A mode that can silently skip a schema change it could not see is worse than no mode, so it was removed rather than patched.

    A bench file that still carries the removed `"auto"` value for this key fails validation. Set it to `true` or `false`.

!!! info "The maintenance page is instant and verified"
    Setting or clearing `maintenance_mode` reloads the bench's own web process right away, a graceful HUP to gunicorn in prod, a plain supervisor restart of the dev server, instead of waiting out Frappe's 60s per-worker config cache, then polls the site until it answers 503 (the maintenance response, regardless of the page's language or wording) or, once cleared, a normal response, before the step returns; a site that never confirms aborts the switch before anything schema-level runs. On Frappe 16, which serves GETs through `maintenance_mode` by default, raising the page also forces Frappe's own `allow_reads_during_maintenance` to `0` for the window and restores whatever it held before (or removes it, if it was never set) once the page comes down. A `maintenance_mode` an operator switched on themselves, outside this switch, is left alone.

!!! warning "A backward migrate warns before it runs"
    `fmx switch` keys a "backward" migrate off the deploy record, not off `--previous` itself: whenever the target image is the one [`[deployments].previous`](#deployments) already points to and `[deployments].current.migrate_status` is `migrated`, that image's older code would sync the schema from ITS OWN definitions on migrate, reverting type/index changes and deleting doctypes it does not know, whether reached via `--previous --migrate` or an explicit older image with `--migrate`. fmx warns and asks before running it; `--allow-backward-migrate` answers that question up front for an unattended run, `--yes` does not (it only ever answers `--restore-db`), and a run with no terminal to ask on refuses, naming `--allow-backward-migrate`.

!!! info "There is no `[registry]` table"
    Registry authentication is docker's. Run `docker login` once on each machine that pushes or pulls, or add a login step in CI: `~/.docker/config.json` stores credentials per registry and supports credential helpers (osxkeychain, `pass`, `ecr-login`) that fmx cannot reach. The registry host is already part of the [`image`](#images) ref. The table existed until 1.0.0 and did nothing but run `docker login` for you; a bench that still carries it loads fine, and the 1.0.0 migration strips it.

!!! warning "An unknown key is reported, not obeyed"
    `[switch]`, `[build]`, `[workers]`, `[telemetry]`, `[database]`, `[redis]` and the nested provider tables accept keys they do not define and keep them in the file, then name them on load: `Bench '<name>': bench_config.toml has unrecognised key(s) <keys>; check for a typo, since fmx will not use them.` A misspelled key is therefore never silently dropped, but it is also never interpreted, so the setting you meant to change stays at its default until you fix the spelling. A bench that is behind on migrations is warned about nothing, because `fmx migrate` is about to relocate or strip those keys itself.

    This is deliberate, and it is a safety property rather than laxity. Rejecting an unrecognised key would mean a bench fmx refuses to load, and `fmx list`, `fmx bake` and `fmx switch` skip the migration gate: one file carrying a key from a newer fmx, or a table a migration has not reached yet, would take `fmx list` down for every bench on the host.

    `[ssl]` carries one deliberately narrow exception. Keys fmx itself used to write into a `[[ssl.certificates]]` entry (`api_token`, `api_key`, `email`, `preferred_challenge`, `status`, `cert_path`, `key_path`, `issued_date`, `last_renewal_attempt`, `toml_exclude`) are dropped on read instead of rejected, and the 1.0.0 migration removes them from the file. They are ignored, never interpreted, so a retired key cannot change what fmx does. Rejecting them would mean a bench fmx cannot load until it is migrated, and `fmx list`, `fmx bake` and `fmx switch` skip the migration gate: one un-migrated file would take `fmx list` down for every bench on the host.

---

### `[workers]` {#workers}

Worker care: how `fmx restart` and the `fmx switch` pipeline treat RQ workers and their in-flight jobs.

| Key | Default | Meaning |
|---|---|---|
| `drain` | `true` | drain RQ workers before cycling or stopping (fmx restart, fmx update, fmx stop, fmx apps add, fmx switch) |
| `drain_timeout` | `300` | seconds to wait for **one in-flight job**; restart, stop, update and switch abort when exceeded |
| `drain_poll` | `5` | poll interval while draining |
| `skip_stale` | `true` | skip idle workers that stop responding |
| `stale_timeout` | `15` | seconds an idle unresponsive worker may block the drain wait |
| `kill_timeout` | `15` | seconds after SIGINT before escalating to a supervisor stop (no-drain path) |
| `kill_poll` | `3.0` | poll interval during the kill wait |

---

### `[jobs]` {#jobs}

Background job pause record: written by `fmx jobs pause`, cleared by `fmx jobs resume`.

| Key | Default | Meaning |
|---|---|---|
| `paused_at` | unset | ISO timestamp `fmx jobs pause` set; absent means fmx has not paused this bench |

---

### `[sites."<site>".database]` {#sites-database}

**Default:** `type = "mariadb"`, no host (fmx's own container)  
**File key:** `[sites."<site>".database]`, one table per site name

Which database one site runs on. Written for every site, and it names two independent things: `type` is the engine, `host` is whose server. A table with no `host` means fmx's own container for that engine, so being on fmx's MariaDB is stated rather than implied by a missing table.

| Key | Default | Meaning |
|---|---|---|
| `type` | `mariadb` | database engine: `mariadb` or `postgres`. This is Frappe's own `db_type`. MySQL is not a supported backend |
| `host` | (none) | database server hostname or IP. Absent means fmx's own container for this engine |
| `port` | engine default | database server port; absent takes `3306` for MariaDB and `5432` for Postgres |
| `name` | required when external | schema (database) name for this site |
| `user` | (none) | login user for the schema; absent means equal to `name`, and it must equal `name` on a v15 bench |
| `ca` | (none) | host path to the CA bundle; required when the server enforces TLS |
| `check_hostname` | `true` | verify the server certificate names the host dialled. Set `false` only for a certificate that cannot name it |

```toml
# fmx's own MariaDB, which is what a site gets by default
[sites."mybench.localhost".database]
type = "mariadb"

# a server fmx does not own
[sites."shop.localhost".database]
type = "mariadb"
host = "db.example.com"
port = 3306
name = "app_prod"
user = "app_prod"
ca = "/etc/ssl/certs/db-ca.pem"
```

!!! info "Postgres"
    `type = "postgres"` works on fmx's own server (no `host`) and on one you run (`host` set). fmx's Postgres container runs only while some site uses it, and its major version is pinned: Postgres has no automatic datadir upgrade, so fmx will never move you across a major by changing an image tag. Frappe's framework supports Postgres and ERPNext's support is newer than fmx's confidence in it, so verify your own apps rather than assuming parity with MariaDB.

Passwords never live here: the site's database password goes into `site_config.json`.

**Set via:** `fmx create BENCH --db-host ... --db-name ...`; `fmx update BENCH --db-ca` reinstalls the CA after a rotation.

**See also:** [External database guide](../guides/external-database.md)

---

### `[redis]` {#redis}

**Default:** (absent)  
**File key:** `[redis]`

External Redis for the whole bench. Absent means fmx starts and manages the per-bench `redis-cache` and `redis-queue` containers.

| Key | Default | Meaning |
|---|---|---|
| `cache` | required | Redis URL for the framework cache |
| `queue` | required | Redis URL for the queue and realtime |

```toml
[redis]
cache = "redis://r.example:6379/0"
queue = "redis://r.example:6379/1"
```

The two sides are independent, and a **split is a first-class shape**: each key names a redis fmx does not own, and an absent key leaves that side on fmx's own per-bench container. Moving only the queue out is the usual managed-redis setup, because the queue is the stateful half where a provider's durability and failover earn their keep, while the cache is throwaway and latency-sensitive.

```toml
[redis]
queue = "redis://r.example:6379/1"   # cache absent: stays on fmx's redis-cache container
```

An absent `[redis]` table means both sides are fmx's. A table naming neither side is refused, since that is what dropping the table already says.

!!! danger "Cache and queue need different logical databases"
    Loading the config fails when they share one. A restore calls `frappe.cache.delete_keys("")`, a mass delete, so a shared index would wipe the queue along with the cache.

**Set via:** `fmx create BENCH --redis-cache URL --redis-queue URL` at create time; `fmx update BENCH --redis-cache URL` and/or `--redis-queue URL` afterwards, with `--no-redis-cache`, `--no-redis-queue` and `--no-redis` to bring a side (or both) back to fmx's own per-bench redis containers. Either side can be moved on its own, and `--no-redis-cache`/`--no-redis-queue` bring one side back while leaving the other alone; `--no-redis` brings both back. Realtime rides the cache endpoint (`redis_socketio` is set from `redis_cache`), so moving the cache out moves realtime with it.

**Queued jobs are the one thing that cannot be regenerated, so the queue side is gated.** Before moving the queue, fmx counts what is still pending on the server being left; if anything is, it pauses the producers (Frappe's `maintenance_mode`, which also makes the scheduler inactive, plus the nginx 503) and waits for the workers to clear the backlog, so there is nothing to migrate. That wait is deliberately unbounded, since its scale is the queue rather than a job: it reports the remaining count each poll, and Ctrl-C aborts it, resuming producers and changing nothing. `--abandon-queued` is the way to skip the wait: it switches anyway and those jobs are never run. An empty queue needs no window and switches straight through.

The cache and realtime are deliberately NOT gated: the cache holds derived data (doctype meta, table columns) that is regenerated on the first miss and *wants* to be cold after a cutover, and realtime is pub/sub with nothing at rest. fmx never copies redis data in either direction, because a copy would carry the old server's worker-registry keys (workers that no longer exist, jobs recorded as started by them), and the transports that could do it (`SYNC`, `MIGRATE`, `DEBUG`) are exactly what managed providers block. Recent job history in `rq:failed`/`rq:finished` (what the RQ Job doctype reads) does not survive a queue cutover either.

Changing the endpoints re-renders the compose file and recreates the whole bench, because the two per-bench redis containers appear or disappear with this table and every process holds its connection from start-up. Queued jobs and cached sessions do **not** move with the endpoint: anything still in the old queue is left there, and sessions are invalidated by the cache change. Workers drain first, so in-flight jobs finish before the switch (see [`[workers]`](#workers)).

---

### `[[apps]]` {#apps}

**File key:** `[[apps]]` (the legacy name `[[apps_list]]` is still read)

Apps to install. Read by `fmx create --config` and `fmx bake --config`, and built from `fmx create --apps`. fmx never writes this array back, so a bench's own `bench_config.toml` normally has none; the installed apps are whatever the workspace or the image carries, and `fmx info` lists them.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | app module name, e.g. `erpnext` |
| `repo` | required | `owner/repo`, or a full HTTPS or `git@` URL |
| `ref` | (none) | branch, tag, or 40-character commit SHA |
| `repo_url` | (derived) | full clone URL; derived from `repo` when absent |
| `shallow_clone` | `true` | clone with `--depth 1` |
| `subdir_path` | (none) | path inside a monorepo holding the app |
| `symlink` | `false` | symlink the monorepo subdirectory instead of copying it |
| `hooks` | (none) | per-app build hooks `before_deps`, `after_deps`, `before_build`, `after_build`, plus a nested `host` table with the same four |

```toml
[[apps]]
name = "erpnext"
repo = "frappe/erpnext"
ref = "version-15"
```

Frappe is installed first whether or not it appears here.

---

### `[deployments]` {#deployments}

**File key:** `[deployments]`, `[deployments.current]`, `[deployments.previous]`, `[deployments.in_progress]` + `[[deployments.history]]`

Image deploy state, managed by `fmx switch`; do not edit. `[deployments]` holds `last_at` (the timestamp of the last successful deploy) plus one `Deployment` record shape reused three times: `current`, `previous` and every `history` row carry the same fields, so a bench that deployed one image twice is not ambiguous the way matching by image string used to be. `deployed_at` is the record's identity; there is no separate id field. A fourth, different record, `[deployments.in_progress]`, appears only while a switch is parked: see [below](#deployments-in-progress).

| Key | Default | Meaning |
|---|---|---|
| `app_image` | required | App image deployed (full reference, e.g. `repo:tag`) |
| `nginx_image` | optional | Its nginx companion image (full reference). Stamped by `fmx bake` as an `fm.nginx.image` label on the app image it builds; `fmx migrate` backfills it on records from before this field existed |
| `deployed_at` | required | ISO timestamp of the deploy; also this record's identity |
| `migrate_status` | required | `migrated`, `skipped`, `failed`, or `rollback` |
| `backups` | optional | pre-migrate DB dumps taken during this deploy, keyed by site |
| `hook_failed` | optional | switch hook phase name(s) that failed on this committed deploy (e.g. `after_restart`); the deploy still commits and stays live, and `fmx info`'s deploys rows show it |

```toml
[deployments]
last_at = "2026-07-28T10:31:02"

[deployments.current]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
deployed_at = "2026-07-28T10:31:02"
migrate_status = "migrated"

[deployments.previous]
app_image = "local/mybench:20260721091500-def456"
nginx_image = "local/mybench-nginx:20260721091500-def456"
deployed_at = "2026-07-21T09:15:00"
migrate_status = "migrated"

[[deployments.history]]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
deployed_at = "2026-07-28T10:31:02"
migrate_status = "migrated"      # migrated | skipped | failed | rollback
backups = { "mybench.localhost" = "/home/user/frappe/sites/mybench/..." }  # pre-migrate DB dump, used by `fmx switch --previous --restore-db`
```

`fmx prune` trims old history rows and their dumps/images, keeping the newest `keep_releases` (current + previous are always safe).

#### A parked switch: `[deployments.in_progress]` {#deployments-in-progress}

Once any site's migration has started, a switch that then fails or is interrupted does not unwind: it parks the bench instead. The maintenance page stays on, job processing stays suspended (jobs wait in redis), and `[deployments.in_progress]` records the target image, the image the switch started from, the phase it stopped in, each site's migration status, and the backup directory. `fmx info` shows `· parked` plus an "unfinished switch" section, and `fmx list` shows parked benches too.

Exception: if `[switch].rollback_db` restored every touched site's dump, the switch unwinds and rolls back as if the schema had never moved, and `[deployments.in_progress]` is never left behind.

There are three ways out of a parked bench:

- `fmx switch BENCH IMAGE`, with the same image, re-runs the stopped switch; add `--restore-db` to import the park's own pre-migrate dumps first. Finishing also drops the maintenance page and scheduler pause the park itself was holding, restoring whatever was recorded as there before the original switch: a pre-existing operator `maintenance_mode`/`pause_scheduler` is left on.
- `fmx switch BENCH --previous --restore-db` returns to the image the switch started from and restores that switch's dumps.
- `fmx switch BENCH --dismiss` clears the record, turns off the maintenance page it raised, and resumes the jobs it suspended; an `fmx jobs pause` hold of your own stays paused until `fmx jobs resume`. It needs the bench running: on a stopped bench it refuses, naming `fmx start BENCH` first.

While parked, a switch to a *different* image refuses, and `--previous` without `--restore-db` refuses too. `fmx start`/`fmx restart` warn once and proceed; a restart leaves a parked bench's job suspension in place.

A parked bench skips the lighter **leftovers** check every other bench-changing command runs (paused jobs, a stray `maintenance_mode` flag, a stray scheduler pause, drifted containers, and web/worker processes running different Pythons, reported in `fmx info` and on `fmx list` but never repaired) and shows this parked warning instead, since paused jobs, maintenance and the scheduler pause are deliberate here. See [Key properties](../deploy/index.md#the-switch-pipeline).

| Key | Default | Meaning |
|---|---|---|
| `app_image` | required | Target of the unfinished switch |
| `nginx_image` | optional | Its nginx companion, if resolved before the switch stopped |
| `from_image` | optional | What the bench ran when the switch began; the rollback target for `fmx switch BENCH --previous` |
| `started_at` | required | ISO 8601 UTC timestamp the switch entered its unwind window |
| `phase` | required | where the switch stopped: `prepare`, `migrate`, `swap`, `health`, or `finalize` |
| `sites` | optional | per-site migrate progress, keyed by site name; a site absent here was never started |
| `all_sites` | `false` | a custom `[switch].migrate_command` ran once for every site, so one sentinel entry stands in for all of them |
| `backup_dir` | optional | pre-migrate DB dump directory for this switch, once dumps exist |
| `backup_quiesced` | `false` | whether the dumps in `backup_dir` were taken with writes actually fenced off: true when the maintenance page went up (or Frappe was not running), false under `[switch].maintenance = never`, where the site kept serving writes while they were captured. Recorded at dump time so a later resume with a different `--maintenance` cannot change what the dumps are, and read when a restore runs so it can say whether it may not undo everything written since |
| `restore_db_dir` | optional | the dump directory the OPERATOR asked to land with `--restore-db`, recorded the moment that restore is attempted so it survives a park. Distinct from `backup_dir`, which is fmx's own insurance backup of the CURRENT database, taken fresh whenever this switch parks or resumes: this is the older dump the operator actually chose. Set together with `restore_db_requested` below (`true`); a record from before `--restore-db` was ever attempted for this park has both unset |
| `restore_db_requested` | optional | whether `--restore-db` was EVER attempted across this park's life. `null`/absent means neither this fmx nor any prior run of it has recorded an answer -- the shape of a park written before this field existed. Set to `false` the moment a switch first parks under a fmx that understands this field, even when that run never touched `--restore-db`, so a later resume can tell "proven no restore was ever requested" (`false`: `--restore-db` may safely fall back to `backup_dir`) apart from "cannot tell" (absent: refuse rather than guess `backup_dir` is the operator's requested dump). Flips to `true` together with `restore_db_dir` the moment a restore is attempted, and is never reset back by a later resume that carries the park forward without requesting one |
| `worker_image` | optional | what the workers compose is pinned to right now, once the workers diverge from `app_image` -- a rollback or abort pins them back while the record still names the target |
| `worker_nginx_image` | optional | its nginx companion, paired with `worker_image` |
| `worker_pin_set` | `false` | whether the two above were ever recorded; false means "not yet diverged", so both fall back to `app_image`/`nginx_image` rather than reading an unset `worker_image` as "no image" |
| `maintenance_recorded` | `false` | whether the switch has already recorded what it found before turning maintenance on; a retry reuses that record instead of reading fmx's own earlier writes as yours |
| `maintenance_mode_already_on` | `false` | Frappe's `maintenance_mode` was on before the switch; clearing leaves it on |
| `pause_scheduler_already_on` | `false` | `pause_scheduler` was on before the switch; clearing leaves it on |
| `allow_reads_prior_present` | `false` | the site config had `allow_reads_during_maintenance` before the switch set it to 0; when false, clearing removes the key |
| `allow_reads_prior` | optional | that earlier value, put back when maintenance is cleared |

Each entry under `sites`, `[deployments.in_progress.sites."<site>"]`, is:

| Key | Default | Meaning |
|---|---|---|
| `status` | required | `started` before this site's migrate runs, `done` once it finishes |
| `image` | required | the image whose code migrated (or is migrating) this site |

```toml
[deployments.in_progress]
app_image = "local/mybench:20260728103100-abc123"
nginx_image = "local/mybench-nginx:20260728103100-abc123"
from_image = "local/mybench:20260721091500-def456"
started_at = "2026-07-28T10:31:05Z"
phase = "migrate"
all_sites = false
backup_dir = "/home/user/frappe/sites/mybench/backups/deploy-20260728103100"

[deployments.in_progress.sites."mybench.localhost"]
status = "started"
image = "local/mybench:20260728103100-abc123"
```

#### An unfinished site create: `[site_creation]` {#site-creation}

`fmx create BENCH/SITE` (and a bench's first site) records `[sites."<site>"]` and a `[site_creation]` marker to disk once the database preflight passes and before `new-site` runs, and clears the marker as soon as the site exists, before apps install. A marker that survives means the create was killed or failed around `new-site` itself, so the site may be half made. `fmx info` shows `· unfinished` plus a row naming the site, and `fmx list` shows it too.

While it stands, every `fmx create` on that bench is refused, not only a rerun for the same site, and so is `fmx switch`; both name the way out.

The one way out: `fmx delete BENCH/SITE` removes the site (its schema and its directory) and clears the marker; the create can then be rerun.

| Key | Default | Meaning |
|---|---|---|
| `site` | required | the site this create is adding, or the bench's first site |
| `started_at` | required | ISO 8601 UTC timestamp this create began recording |

```toml
[site_creation]
site = "b.example.com"
started_at = "2026-07-28T10:31:05Z"
```

---

### `[prune]` (bench) {#bench-prune}

**Default:** (absent; every key falls through to the global `[prune]` table)
**File key:** `[prune]`

Per-bench overrides for [`fmx prune`](../commands/prune.md), same keys as the [global table](#fm-prune): `keep_backup_sessions`, `keep_log_archives`, `rotate_logs_over`. Set only what should differ, e.g. a production bench keeping more backup history:

```toml
[prune]
keep_backup_sessions = 5
```

Release retention is not here: it predates this table as [`[switch].keep_releases`](#deploy-tables) and stays there.

---

### `[schema]` {#schema}

**File key:** `[schema]`

fmx version this bench was last migrated to. Managed by `fmx migrate`; do not edit.

```toml
[schema]
version = "1.0.0"
last_migration_date = "2026-04-12T14:30:45"
```

---

### `[telemetry.newrelic]` {#telemetry-newrelic}

**Default:** (absent, NewRelic off)  
**File key:** `[telemetry.newrelic]`

NewRelic APM for the web process. The agent is wired into the generated Gunicorn wrapper, `config/fm-web-server.sh`, so it is the `prod` web process that reports; a `dev` bench serves through `bench serve` and never loads it.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | run the web process under the NewRelic agent |
| `license_key` | (none) | NewRelic ingest license key; required whenever `enabled` is `true` |

```toml
[telemetry.newrelic]
enabled = true
license_key = "eu01xx..."
```

`[telemetry]` declares `newrelic` and is the umbrella for future backends, so an unrecognised sub-table under it is accepted, retained and reported as an unknown key, not rejected. The table was named `[monitoring]` in the unreleased 0.20/0.21 development line and, before that, two flat top-level keys (`newrelic_enabled`, `newrelic_license_key`); the 1.0.0 migration moves either shape into `[telemetry.newrelic]` and deletes the old keys.

With both keys set, fmx seeds `workspace/frappe-bench/config/newrelic.ini` (app name `Frappe - <bench>`, SQL recorded obfuscated, `Authorization` and `Cookie` request headers excluded) and adds `NEWRELIC_ENABLED` and `NEWRELIC_LICENSE_KEY` to the `frappe` service's compose environment. The wrapper installs the `newrelic` package into the bench venv on first start when it is missing, exports the key as the agent's own `NEW_RELIC_LICENSE_KEY`, then execs Gunicorn under `newrelic-admin`. If the env vars are set but `newrelic.ini` is gone, the web process refuses to start; re-seed it with `fmx telemetry enable BENCH newrelic --force-config`.

The ini deliberately carries no `license_key`: the credential lives only in the container environment, so rotating it is one command and no stale copy on disk can outrank the new value. The file is seeded once and then belongs to you, which is why a disable/enable cycle preserves local tuning and only `--force-config` restores the generated version.

When `enabled` is `false`, `NEWRELIC_ENABLED` is written as an explicit `false` and the license key is removed from the compose file. The explicit value matters: compose environments are merged on every regeneration, so an omitted key would be a retained key, and the disable would not survive the container recreate.

!!! warning "Enabling without a license key is refused"
    `fmx telemetry enable` fails with a parameter error when no key is passed and none is already stored, and `fmx create` refuses a `--config` whose `[telemetry.newrelic]` enables monitoring without a `license_key`. There is no half-enabled state: the compose env vars and `newrelic.ini` are written only when `enabled` and `license_key` are both set, and the wrapper falls back to plain Gunicorn otherwise. `fmx telemetry status` reports such a bench as not reporting.

**Set via:** `fmx telemetry enable BENCH newrelic --license-key KEY` / `fmx telemetry disable BENCH newrelic`, which recreate the frappe container to apply the change. At create time the table can be supplied through `fmx create --config`; there are no monitoring flags on `fmx create`.

**See also:** [Monitoring (New Relic)](../concepts/environments.md#monitoring-new-relic)

---

## Environment variables

fmx also reads a handful of environment variables: some locate fmx itself, others override a config value for one run without editing the file.

### `FRAPPE_MANAGER_HOME` {#env-frappe-manager-home}

**Default:** `~/frappe`  
**Type:** directory path

Root directory for all fmx data (benches, services, logs, configs). Must be set before any `fmx` command.

```bash
export FRAPPE_MANAGER_HOME=/srv/frappe
fmx create mybench
```

Everything moves with it; [Where the files live](#directory-layout) shows the tree it produces. Export it from your shell profile to make it stick across sessions.

---

### `FM_LETSENCRYPT_STAGING` {#env-fm-letsencrypt-staging}

**Default:** unset (off)  
**Type:** `1`, `true` or `yes` enables staging; any other value, including unset, leaves it off

Force staging Let's Encrypt server for testing. Prevents hitting production rate limits.

```bash
export FM_LETSENCRYPT_STAGING=1
fmx ssl add mybench/example.com
```

!!! warning "Staging certificates are untrusted"
    Staging certificates are issued by "Fake LE Intermediate X1"; browsers will show security warnings. Use only for testing.

**Production rate limits:**

- 50 certificates per registered domain per week
- 5 duplicate certificates per week (same set of names)

**See also:** [SSL guide: Before you start](../guides/ssl.md#before-you-start)

---

### Other recognized variables {#env-other}

| Variable | Effect |
|---|---|
| `FM_THEME` | Output color theme override (`default`, `mono`, `high-contrast`); wins over `[output] theme` |
| `FM_STYLE` | Output layout override (`rail`, `box`, `flat`, `ascii`); wins over `[output] style` |
| `NO_COLOR` | Disables colored output entirely |
| `GITHUB_TOKEN` | GitHub token for private app repos (`fmx create` / `fmx bake`) |
| `NGROK_AUTHTOKEN` | ngrok auth token for `fmx ngrok` |
| `FM_DOCKER_IMAGE_TAG` | Override the fmx stack image tag (testing only) |

---

## Where the files live {#directory-layout}

Only the paths that hold configuration or credentials. The [Architecture reference](architecture.md) has the annotated tree of everything else.

```
~/frappe/                                    ← FRAPPE_MANAGER_HOME
├── fm_config.toml                           ← Global config
├── logs/fm.log                              ← CLI log (rotates at 10 MiB, keeping fm.log.1.gz to fm.log.3.gz)
├── services/
│   ├── docker-compose.yml                   ← Global services compose
│   ├── nginx-proxy/ssl/acmesh/              ← acme.sh certificate store
│   ├── nginx-proxy/ssl/custom/              ← imported custom certificates (fmx ssl add --custom)
│   ├── mariadb/conf/                        ← mariadb configuration
│   └── secrets/                             ← mariadb root and user password files
└── sites/<benchname>/
    ├── bench_config.toml                    ← Bench config
    ├── docker-compose.yml                   ← Main compose
    ├── docker-compose.workers.yml           ← Workers compose
    ├── docker-compose.admin-tools.yml       ← Admin tools compose
    ├── configs/nginx/conf/                  ← Bench nginx config, including the custom/ overlay
    └── workspace/frappe-bench/sites/        ← common_site_config.json and per-site site_config.json
```

Inside `configs/nginx/conf/`, fmx owns three files and rewrites them on every `fmx start`: `custom/real-ip.conf` from the frontend network subnet, plus the basic-auth server and map confs it derives from [`[auth]`](#auth). Editing those is pointless. Other files you drop into `custom/` are left alone, `custom/upload-limit.conf` among them, which is why `upload_limit` changes go through `fmx update` rather than the file.
