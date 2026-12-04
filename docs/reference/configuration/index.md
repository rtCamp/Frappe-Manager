# Configuration files

Frappe Manager stores settings in TOML configuration files at two scopes:

- **Global**: `~/frappe/fm_config.toml`, machine-wide settings (ngrok tokens, DNS credentials, logging)
- **Per-bench**: `~/frappe/sites/<benchname>/bench_config.toml`, bench-specific settings (environment, SSL, upload limits)

Changes take effect on next `fmx start` or service restart.

!!! warning "Use `fmx update` commands for safe editing"
    These files are managed by fmx. Manual edits may be overwritten or cause validation errors. Use `fmx update` commands whenever possible.

!!! tip "Annotated examples, generated from the schema"
    Every key with its description and default, in one file per scope: [`bench_config.example.toml`](../bench_config.example.toml) and [`fm_config.example.toml`](../fm_config.example.toml). Both are generated from the models by `just config-example` and a test fails if they fall behind, so they cannot describe a key fmx no longer reads.

    Every line is commented out: they are references, not starting files, since fmx writes both files itself.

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

## The rest of this section

<div class="grid cards" markdown>

-   **[Global config (`fm_config.toml`)](global.md)**

    ---

    Keys that apply to every bench: the ngrok token, DNS-01 credential labels, logging, terminal output, network addressing, the proxy's published ports, and retention defaults.

-   **[Bench identity, sites and lifecycle](bench-basics.md)**

    ---

    `name`, `developer_mode`, `admin_tools`, `environment`, `upload_limit`, `restart_policy`, the per-bench `[sites."<site>"]` table, which site a bench-scoped command means, and the create-time-only inputs (`db_name`, `github_token`, `python_version`, `node_version`).

-   **[Auth and SSL](security.md)**

    ---

    The `[auth]` table guarding a bench's web and admin-tools surfaces, per-site overrides, and the `[[ssl.certificates]]` and `[ssl.dns_providers]` tables behind `fmx ssl`.

-   **[Runtime, deploy and backing services](deploy.md)**

    ---

    `runtime`, `image`/`base_image`/`apps_from`, the `[build]`/`[switch]` pipeline tables, `[workers]`, `[jobs]`, an external `[sites."<site>".database]`, `[redis]`, and `[[apps]]`.

-   **[Deploy history and other bench settings](state.md)**

    ---

    `[deployments]` and a parked switch's `[deployments.in_progress]`, the per-bench `[prune]` override, `[schema]`, and `[telemetry.newrelic]`.

-   **[Environment variables](environment.md)**

    ---

    `FRAPPE_MANAGER_HOME`, `FM_LETSENCRYPT_STAGING`, `DOCKER_HOST`, CI detection, and every other variable fmx reads.

-   **[Workspace layout](../architecture/workspace.md)**

    ---

    The on-disk tree under `~/frappe/`: where each config file sits, and which files fmx rewrites under you.

</div>

## See also

- [Architecture reference](../architecture/index.md): the runtime topology these settings control
- [Logs and debugging](../logs.md): `fm.log`, `fmx logs`, and log retention
- [Migrations](../migrations.md): how `fmx migrate` and `fmx services migrate` apply config changes over time
