# Global configuration (/lookup/configuration/global)

Settings in `~/frappe/fm_config.toml` apply to all benches and fmx operations.

### `ngrok_auth_token` [#ngrok-auth-token]

<PropertyMeta defaultValue="`null`" type="`string | null`" fileKey="`ngrok_auth_token`" />

Saved ngrok authentication token for persistent tunneling. Written by `fmx ngrok --save-token`.

```toml
ngrok_auth_token = "2abc..."
```

**See also:** [`fmx ngrok` command](/lookup/commands/ngrok)

---

### `validation.enforce_domain_uniqueness` [#validation-enforce-domain-uniqueness]

<PropertyMeta defaultValue="`true`" type="`boolean`" fileKey="`[validation]` → `enforce_domain_uniqueness`" />

When `true`, fmx prevents creating multiple benches with the same domain. When `false`, allows domain conflicts (use with caution: causes nginx proxy conflicts).

```toml
[validation]
enforce_domain_uniqueness = true
```

<Callout type="warn" title="Nginx conflicts with duplicate domains">
Setting this to `false` allows creating benches with duplicate domains, but nginx-proxy can only route to one of them. Use unique domains or `alias_domains` instead.
</Callout>

---

### `logs.file_level` [#logs-file-level]

<PropertyMeta defaultValue="`\"DEBUG\"`" type="`string`" fileKey="`[logs]` → `file_level`" />

Log verbosity written to `~/frappe/logs/fm.log`. Does not affect console output verbosity (use `--verbose` flag for that).

```toml
[logs]
file_level = "DEBUG"
```

**Valid values:** `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`

**See also:** [Logs reference](/lookup/logs)

---

### `logs.container_max_size`, `logs.container_max_files` [#logs-container-caps]

<PropertyMeta defaultValue="`container_max_size = \"10m\"`, `container_max_files = 3`" type="`string`, `integer`" fileKey="`[logs]` → `container_max_size` / `container_max_files`" />

Caps container log files on disk, applied to every service fmx writes into a compose file: `frappe`, workers, mariadb, redis, the proxy, all of it.

Docker's default `json-file` driver never rotates on its own, so without a cap a long-running container's output grows on disk for the life of the container.

`container_max_size` is docker's own size syntax (`10m`, `512k`, `1g`) for one log file before docker rotates it; `container_max_files` is how many rotated files docker keeps per container. Worst case on disk for one service is `container_max_size` x `container_max_files`; a bench runs about ten services.

```toml
[logs]
container_max_size  = "10m"
container_max_files = 3
```

A compose file fmx already wrote is read as-is and never re-rendered, so a logging block edited by hand survives untouched; a new value here only reaches a compose file that gets written fresh, by `fmx create`, a migration, or anything else that regenerates it.

**See also:** [per-service override](#logs-containers), [Logs reference](/lookup/logs)

---

### `logs.containers` [#logs-containers]

<PropertyMeta defaultValue="(none)" type="`table of tables`" fileKey="`[logs.containers.<service>]`" />

Overrides `container_max_size` and/or `container_max_files` for one compose service, keyed by its service name, for example `[logs.containers.frappe]` or `[logs.containers."long-worker"]`.

Each of `max_size` and `max_files` inherits independently from the `[logs]` defaults above: set only `max_size` to raise a chatty service's file size while leaving its file count at the global default, or only `max_files` the other way round.

```toml
[logs.containers.frappe]
max_size = "100m"

[logs.containers.redis]
max_files = 1
```

A worker service only resolves its own entry once fmx has renamed it from the template placeholder, so an override meant for one worker has to name that worker's final name, not the template's.

**See also:** [`container_max_size` / `container_max_files`](#logs-container-caps)

---

### `ssl.dns_providers` [#global-dns-providers]

<PropertyMeta defaultValue="(none)" type="`table of tables`" fileKey="`[ssl.dns_providers.<label>]`" />

DNS-01 credential sets available to every bench on this machine, each stored under a label you choose. The key is a label rather than a provider name, so two Cloudflare accounts sit side by side in one file. A bench's `bench_config.toml` accepts the identical key, and a certificate picks a set by naming its label in `dns_provider`.

```toml
[ssl.dns_providers.cloudflare]
api_token = "token-for-the-main-account"

[ssl.dns_providers.client-zones]
api_token = "token-for-the-client-account"
```

`cloudflare` is not a special table, only the label a certificate that names none falls back to. Store the account you issue most certificates against under it and everything issued without `--dns-provider` picks it up.

**Fields, and the resolution order across both scopes:** [DNS providers](/lookup/configuration/security#dns-providers), which documents the identical bench-scoped table.

**Set via:** `fmx ssl dns-config cloudflare --api-token TOKEN` writes the `cloudflare` label; `fmx ssl dns-config cloudflare --name client-zones --api-token TOKEN` writes any other.

**See also:** [DNS providers](/lookup/configuration/security#dns-providers), [Issue a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed), [`fmx ssl dns-config cloudflare`](/lookup/commands/ssl#fmx-ssl-dns-config-cloudflare)

---

### `output.theme`, `output.style`, `output.colors` [#output]

<PropertyMeta defaultValue="`theme = \"default\"`, `style = \"none\"`, `colors = {}`" fileKey="`[output]` → `theme` / `style` / `colors`" />

Terminal output appearance for the `fmx` CLI. `style` dresses BOTH the help page and the cards `fmx info` and `fmx list` print, so the two cannot drift into looking like different products.

```toml
[output]
style = "rail"             # none (headings and indentation) | box (a drawn border) | rail (a ┃ down the left)
theme = "mono"             # default | mono (color-blind safe) | high-contrast

[output.colors]
"fm.env.prod" = "bold magenta"   # per-token style overrides
```

The whole table is optional, and fmx writes only what you chose: a value left at its default is not written back, and an empty `[output.colors]` is not written at all, so a host that has never changed its appearance has no `[output]` section. This is the opposite of the operational tables, where a written `http_port` or `subnet_cidr` pins that value against a future default changing under a host that is already built.

There is no ascii style to choose: on a terminal whose encoding cannot carry `┃`, `box` and `rail` fall back to 7-bit characters on their own, so a bare console shows `|` rather than mojibake.

**Env overrides:** `FMX_THEME` and `FMX_STYLE` win over the config file. `NO_COLOR` is honored automatically.

---

### `network.subnet_cidr`, `network.proxy_ip`, `network.backend_subnet_cidr` [#network]

<PropertyMeta defaultValue="`null` (auto-managed)" fileKey="`[network]` → `subnet_cidr` / `proxy_ip` / `backend_subnet_cidr`" />

Static addressing for fmx's two shared Docker networks, picked once on the first `fmx services` setup and reused on every run after that:

- `subnet_cidr`: CIDR of the frontend network, `fm-frontend-network` (e.g. `10.1.0.0/16`), the one every bench's nginx and the global proxy share
- `proxy_ip`: fixed IP of `nginx-proxy` on that network
- `backend_subnet_cidr`: CIDR of the backend network, `fm-backend-network` (e.g. `10.2.0.0/16`), which carries bench-to-database traffic

Both subnets are chosen the same way: fmx checks what Docker already has in use on the host and picks a free `/16` out of `10.0.0.0/8`, preferring `10.1.0.0/16` for the frontend.

Once a value is recorded here it is never reassigned, because the networks already exist at those addresses and every container is attached to them. Set one by hand only if fmx's chosen subnet collides with something on your LAN.

---

### `[proxy]` [#proxy]

<PropertyMeta defaultValue="`http_port = 80`, `https_port = 443`, `bind` unset (every interface)" fileKey="`[proxy]`" />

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

**Written by:** `fmx services ports --http <port> --https <port> [--bind <addr>] [--yes]`. On a host with no services stack yet it only writes the setting and creates nothing; on a live host it patches the running compose file's publish mapping and recreates the proxy container instead, a brief outage for every bench on the host, so it asks before doing so (`--yes` skips the prompt).

Not meant to be hand-edited on a live host: changing a published port here has no effect until the proxy container is recreated, which only `fmx services ports` does.

**See also:** [`fmx services` command reference](/lookup/commands/services)

---

### `[prune]` (global) [#fm-prune]

<PropertyMeta defaultValue="`keep_backup_sessions = 3`, `keep_log_archives = 3`, `rotate_logs_over = \"10M\"`" fileKey="`[prune]`" />

Retention for the disk-hygiene commands, [`fmx prune`](/lookup/commands/prune) and [`fmx services prune`](/lookup/commands/services#fmx-services-prune). Nothing in fmx cleans up on its own: these values only take effect when one of those commands runs. A bench's own `[prune]` table (below) overrides per key; command flags override both for one run.

```toml
[prune]
keep_backup_sessions = 3      # backup sessions kept per backups/migrations and backups/workers dir
keep_log_archives    = 3      # rotated .gz files kept per log file
rotate_logs_over     = "10M"  # only log files larger than this get rotated
```

---

### `schema` [#fm-schema]

<PropertyMeta fileKey="`[schema]` → `version`" />

fmx version the global services & configuration were last migrated to, stamped by `fmx services migrate` (the same key name the per-bench ledger uses in `bench_config.toml`). Do not edit. fmx reads `[schema].version`; it still accepts the older `[migration_state]` table and the `migrated_to` / `system_migrated_to` key spellings on read, rewriting them to the new names on the next migration.

This is the only version key. Older releases also wrote a top-level `version` recording the fmx that last touched the file; it carried no meaning, fmx deletes it on the next write, and a leftover `version` line in an old file is harmless.

```toml
[schema]
version = "1.0.0"
```