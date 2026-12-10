# Bench identity, sites and lifecycle (/lookup/configuration/bench-basics)

Settings in `~/frappe/benches/<benchname>/bench_config.toml` apply to a single bench. This page covers its identity, lifecycle and the sites it serves, plus the inputs read only at creation time.

### `name` [#name]

<PropertyMeta defaultValue="(set on creation)" type="`string`" fileKey="`name`" />

Bench hostname and primary domain. Must be unique if `validation.enforce_domain_uniqueness = true`.

```toml
name = "mybench.localhost"
```

<Callout type="info" title="Immutable after creation">
Cannot be changed after creation (requires bench recreation). This value determines:

- Bench directory name: `~/frappe/benches/mybench.localhost/`
- Container prefix: `fm__mybench_localhost__*`
- Default URL: `http://mybench.localhost`
</Callout>

---

### `developer_mode` [#developer-mode]

<PropertyMeta defaultValue="`true` (dev environment), `false` (prod environment); always `false` on image runtime" type="`boolean`" fileKey="`developer_mode`" />

Frappe Developer Mode toggle. When `true`, enables debug toolbar, disables caching, shows detailed error pages.

```toml
developer_mode = true
```

<Callout type="warn" title="Refused on image runtime">
`developer_mode = true` cannot be combined with `runtime = "image"`.

DocType authoring writes app *source* files, and standard doctypes only sync files into the database, never back, so those writes would land in the container's ephemeral layer and be lost on the next deploy.

`fmx create` rejects both the flag and a config overlay that sets it. Runtime is fixed at create time, so an image bench cannot gain developer mode: create a mount bench instead, seeding it from the same release with `fmx create NAME --apps-from REPO:TAG` if you want the same code.
</Callout>

**Change via:** `fmx update BENCH --developer-mode enable|disable` (needs an editable workspace: mount runtime)

**See also:** [Environments](/understand/environments), [`fmx update` command](/lookup/commands/update)

---

### `admin_tools` [#admin-tools]

<PropertyMeta defaultValue="`false` (every environment, at create time)" type="`boolean`" fileKey="`admin_tools`" />

Enable Mailpit (email testing) and Adminer (database UI) containers. Off by default: Adminer is a full database console routed on the bench's own hostname, and a dev bench is not always a laptop, so `fmx create` never turns it on for you, even with `--environment dev`. Routing only: enabling this does not protect the tools, `fmx auth enable BENCH --tools` does, as a separate step.

```toml
admin_tools = true
```

**Access URLs (when enabled):**

- Mailpit: `http://<benchname>/mailpit/`
- Adminer: `http://<benchname>/adminer/`

**Change via:** `fmx tools enable|disable BENCH`

**See also:** [`[auth]`](/lookup/configuration/security#auth), which puts a password prompt in front of these tools

---

### `environment` [#environment-type]

<PropertyMeta defaultValue="`\"dev\"`" type="`\"dev\" | \"prod\"`" fileKey="`environment` (legacy key `environment_type` is still read)" />

Environment profile determining web server, restart policy, and the default setting for `developer_mode`.

```toml
environment = "prod"
```

| Aspect | `dev` | `prod` |
|---|---|---|
| Web server | Frappe dev server (Werkzeug, hot reload) | Gunicorn (`gthread`), sized from the host, see [below](#gunicorn-sizing) |
| Restart policy | `no` (manual start) | `unless-stopped` (auto-recovery) |
| Developer mode | ON by default | OFF by default |
| Logs | `web.dev.log` (single file) | `web.log` + `web.error.log` (split) |

<Callout type="warn" title="Switching recreates only the frappe container">
`fmx update -e` recreates the frappe web container alone: workers, nginx, Redis and MariaDB keep running.

`developer_mode` is left exactly as it is, so the default in the table above applies at create time only; change it afterwards with `--developer-mode`.

`admin_tools` is unrelated to environment entirely now; see [`admin_tools`](#admin-tools) and `fmx tools enable|disable`.
</Callout>

**Change via:** `fmx update BENCH --environment dev|prod`

**See also:** [Environments](/understand/environments)

### Gunicorn sizing [#gunicorn-sizing]

Prod's web server is sized from the host automatically; every value is read from `common_site_config.json` when present, otherwise computed.

| Key | Default | What it sets |
|---|---|---|
| `gunicorn_workers` | `min(CPU count, RAM MB / 256)` | `-w`, the worker process count |
| `gunicorn_threads` | `max(2, min(CPU count, 4))` | `--threads`, threads per worker (`gthread` class) |
| `gunicorn_max_requests` | `1000` | `--max-requests`, after which a worker is recycled (jitter is 10% of it) |
| `http_timeout` | `120` | `-t`, the seconds a request may take before Gunicorn kills the worker |

<Callout type="warn">
The bench's own nginx proxies with a fixed timeout well under what Gunicorn is told to tolerate, so a slow request is cut off at that hop regardless of how long Gunicorn would wait. Long-running work belongs in a [background job](/understand/background-jobs), not a long request.
</Callout>

A new value needs a regeneration pass before the restart picks it up:

```bash
fmx shell mybench -c "bench set-config -g gunicorn_workers 4"
fmx update mybench --reconfigure-supervisor --yes
```

**See also:** [Web serving and concurrency](/understand/web-serving), [What each container runs](/lookup/processes#what-each-container-runs)

---

### `upload_limit` [#upload-limit]

<PropertyMeta defaultValue="`\"50M\"`" type="`string`" fileKey="`upload_limit`" />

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

<Callout type="warn">
`site_config.json` is Frappe's file and holds keys fmx never touches, but `max_file_size` is not one of them: every `fmx start` puts it back to match `upload_limit`, so an edit made there is reverted the next time the bench starts.

fmx says so when it happens. Change the limit with `fmx update BENCH --upload-limit`, which writes all four layers at once.

It is written for every site, not only the one named after the bench. Writing just that one left sites added later on Frappe's own default while both nginx layers advertised the bench's limit, so an upload under the bench limit but over Frappe's was accepted by nginx and then refused by the app.
</Callout>

**Valid formats:** digits followed by `M` or `G`, case-insensitive (`50M`, `500M`, `1G`), stored uppercased. The units are binary, so `100M` becomes `104857600` bytes. Bare byte counts and a `K` suffix are rejected even though nginx itself accepts them.

**Change via:** `fmx update BENCH --upload-limit 500M`

<Callout type="info" title="There is no compose variable for this">
The bench's nginx service used to also carry a `CLIENT_MAX_BODY_SIZE` environment variable, described as the value the proxy reads. It was read by nothing: the pinned `jwilder/nginx-proxy` template contains no `client_max_body_size`, and neither does any fmx template.

Because `fmx update --upload-limit` does not re-render compose, that copy also went stale the moment the limit changed. It is no longer written, and it is removed from a bench's compose file the next time anything regenerates it.
</Callout>

<Callout type="idea">
Avoid editing proxy or nginx files by hand; `fmx update` writes every layer consistently and reloads nginx for you. Frappe's own **System Settings, Max Attachment Size** can still impose a lower limit from inside the application.
</Callout>

---

### `flow_server` [#flow-server]

<PropertyMeta defaultValue="`true`" type="`boolean`" fileKey="`flow_server`" />

Run frappe's AI agent daemon (`bench flow-server`) under the bench's supervisor, so it is restarted with everything else.

```toml
flow_server = true
```

Frappe otherwise forks that daemon itself, once, detached, with nothing watching it: it dies whenever the container is recreated (`fmx stop` then `start`, a switch, a reboot, a Docker daemon restart) and never comes back. Supervising it is the difference between a daemon that survives those and one that does not.

When this is on, fmx writes `flow_server_manager = "supervisor"` into the bench's `common_site_config.json`, which is what stops frappe forking a second copy of its own. **When it is off, fmx writes nothing there at all**: the key is absent rather than `false`, so frappe's own default governs. An operator who turns this off and goes looking for the key will not find it, which is the intended state, not a failed write.

A bench on frappe older than v16 has no such daemon, and that is not an error: the program starts, finds no `flow` binary, says so once and stops, with no retry loop.

**Change via:** `fmx create BENCH --flow-server enable|disable`. Existing benches are adopted by the 1.0.0 migration.

---

### `restart_policy` [#restart-policy]

<PropertyMeta defaultValue="`\"no\"` (dev), `\"unless-stopped\"` (prod)" type="`\"no\" | \"always\" | \"on-failure\" | \"unless-stopped\"`" fileKey="`restart_policy`" />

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

### `[sites."<site>"]` [#sites]

<PropertyMeta defaultValue="one entry, the site created with the bench" type="`table per site name`" fileKey="`[sites.\"<site>\"]`" />

The sites this bench serves. One table per site, keyed by the site's own name, which is not necessarily the bench's: `fmx create shop` makes a bench called `shop` serving a site called `shop.localhost`.

This table is the record of which sites exist. fmx acts on what is written here and never on what it merely finds on disk, which is why a site created by hand with `bench new-site` is reported rather than adopted.

```toml
[sites."mybench.localhost"]
alias_domains = ["www.mybench.com", "alt.mybench.com"]

[sites."shop.example.com"]
```

An entry with no keys is a complete record: it says the bench serves that site on the fmx-managed `mariadb` container with no aliases.

**Change via:** `fmx create BENCH/SITE` to add one, `fmx delete BENCH/SITE` to remove one.

---

### `[sites."<site>"].alias_domains` [#alias-domains]

<PropertyMeta defaultValue="`[]`" type="`array of strings`" fileKey="`alias_domains`, inside that site's table" />

Additional hostnames this SITE answers on. Each alias can have its own SSL certificate.

```toml
[sites."mybench.localhost"]
alias_domains = ["www.mybench.com", "alt.mybench.com"]
```

<Callout type="warn" title="Per site, not per bench">
This key belongs to a site's table. A bench serving several sites has to say which one an alias reaches, because a hostname routes to exactly one schema.

Written at the TOP LEVEL of `bench_config.toml` it does nothing: the alias simply does not exist, though fmx now warns about the unrecognised key rather than loading it in silence.

`fmx migrate` moves a top-level list from an older bench under its primary site.
</Callout>

**Change via:** `fmx domain add BENCH www.example.com,alt.example.com` / `fmx domain remove BENCH/www.example.com`

**See also:** [`fmx ssl add` command](/lookup/commands/ssl)

---

### `[sites."<site>"].upload_limit` [#site-upload-limit]

<PropertyMeta defaultValue="(absent, falls back to the bench's [`upload_limit`](#upload-limit))" type="`string | null`" fileKey="`upload_limit`, inside that site's table" />

Maximum upload size for just THIS site's hostnames, overriding the bench default. Same format as the bench-level key: digits followed by `M` or `G`.

```toml
[sites."shop.example.com"]
upload_limit = "200M"
```

Written to the same three places as the bench-level key, scoped to the one site: that site's `max_file_size` in `site_config.json`, the proxy's per-domain `vhost.d/<domain>` fragment for each of its domains (including its [`alias_domains`](#alias-domains)), and the bench's own nginx conf.

A bench-level `fmx update BENCH --upload-limit` leaves a site that set its own alone; `fmx info BENCH` marks which sites carry an override of their own versus inheriting the bench default.

**Change via:** `fmx update BENCH/SITE --upload-limit 200M`

---

### Which site a bench-scoped command means [#primary-site]

`fmx shell BENCH`, `fmx switch BENCH`, `fmx ssl add BENCH/DOMAIN` and every other command that names a bench without naming a site has to pick one. That site is called the bench's PRIMARY, and it is not stored in `bench_config.toml`: it is resolved, in this order.

1. **`default_site` from `common_site_config.json`**, when it names a site the bench records. This is Frappe's own answer to the same question, the one `bench use <site>` writes and the one a bare `bench` command inside the container obeys. fmx writes it when it creates a bench's first site, and `fmx migrate` fills it in for a bench that predates that.

2. **The site named after the bench**, in either spelling: `shop` for a bench called `shop`, or `shop.localhost` for one whose name is not already a hostname. This is the relationship `fmx create shop` establishes.

3. **The only site there is**, when the bench serves exactly one.

4. Otherwise **no primary**, and a bench-scoped command refuses rather than guess. Address the site explicitly: `fmx shell BENCH/SITE`.

A site whose `sites/<site>/site_config.json` is missing is skipped by every rule above, including the first. Frappe cannot open such a site, so choosing it would give fmx a primary that no command could act on. `fmx info` lists those entries under `missing`.

<Callout type="info">
Because rule 1 reads Frappe's file, running `bench use other.localhost` inside `fmx shell` changes which site fmx's bench-scoped commands mean, too. That is deliberate: one question, one answer, one place to write it. Run `fmx info BENCH` to see which site fmx currently resolves to, marked `● primary`.
</Callout>

**See also:** [`[sites."<site>"]`](#sites)

---

### `db_name` [#db-name]

<PropertyMeta defaultValue="(auto-generated)" type="`string`" fileKey="`db_name`" />

Schema this site uses on the fmx-managed `mariadb` container. Generated at creation as `fm_<site>_<16 hex chars>`, where `<site>` is the site name with every `.` and `-` replaced by `_`. Off the site, not the bench, so a bench serving several sites holds one schema per site.

```toml
db_name = "fm_mybench_localhost_9f4c1a77d0e35b62"
```

<Callout type="error" title="Do not modify manually">
Changing this value points the bench at a schema that does not exist. fmx expects the database name to match this field exactly.
</Callout>

<Callout type="info" title="Unused on an external database">
A site with a [`[sites."<site>".database]`](/lookup/configuration/deploy#sites-database) entry lives on that server, under `[database]` `name`. `db_name` is still generated and stored, but nothing reads it for that site.
</Callout>

---

### `github_token` [#github-token]

<PropertyMeta type="`string | null`, create-time input only, never written to `bench_config.toml`" />

GitHub Personal Access Token for cloning a private app repository. This is a command-line input, not a config key: fmx reads it for the `fmx create` run that needs it and never persists it, the same way it refuses to persist `db_admin_password` and `db_password`.

A token copied into the file would outlive the command that needed it and sit readable by anything that can read the bench's config, with no way for fmx to notice it had been revoked.

Supply it per run, or export it so every run in the shell picks it up without retyping it:

```bash
export GITHUB_TOKEN=ghp_...
fmx create BENCH --apps myorg/private-app
```

**Required permissions:** `repo` (full control of private repositories)

**Set via:** `fmx create BENCH --github-token ghp_...` or the `GITHUB_TOKEN` environment variable

**See also:** [`fmx create` command](/lookup/commands/create)

---

### `python_version` [#python-version]

<PropertyMeta defaultValue="(auto-detected from frappe app)" type="`string | null`" fileKey="`python_version`" />

Python version override. Auto-detected on creation from the frappe app's `pyproject.toml` (`[project]` `requires-python`, or Poetry's `tool.poetry.dependencies.python`).

```toml
python_version = "3.13"
```

**Set via:** `fmx create BENCH --python 3.13` or `fmx update BENCH --python 3.13`

---

### `node_version` [#node-version]

<PropertyMeta defaultValue="(auto-detected from frappe app)" type="`string | null`" fileKey="`node_version`" />

Node.js version override. Auto-detected on creation from the frappe app's `package.json` (`engines.node`).

```toml
node_version = "20"
```

**Set via:** `fmx create BENCH --node 20` or `fmx update BENCH --node 20`