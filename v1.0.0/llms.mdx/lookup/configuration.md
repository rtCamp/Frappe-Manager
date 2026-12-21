# Configuration files (/lookup/configuration)

Frappe Manager stores settings in TOML configuration files at two scopes:

- **Global**: `~/frappe/fm_config.toml`, machine-wide settings (ngrok tokens, DNS credentials, logging)
- **Per-bench**: `~/frappe/benches/<benchname>/bench_config.toml`, bench-specific settings (environment, SSL, upload limits)

Changes take effect on next `fmx start` or service restart.

<Callout type="warn">
These files are managed by fmx. Manual edits may be overwritten or cause validation errors. Use `fmx update` commands whenever possible.
</Callout>

<Callout type="idea" title="Annotated examples, generated from the schema">
Every key with its description and default, one file per scope: [`bench_config.example.toml`](/lookup/configuration/bench_config.example.toml) and [`fm_config.example.toml`](/lookup/configuration/fm_config.example.toml). Both are generated from the models by `just config-example`, drift-tested so they cannot describe a key fmx no longer reads.

Every line is commented out: references, not starting files, since fmx writes both files itself. Comments you add to a real config file are preserved when fmx saves it, so notes about why a value was chosen survive `fmx update` and `fmx migrate`.
</Callout>

## Quick reference [#quick-reference]

### Global config (`fm_config.toml`) [#global-config-example]

```toml
ngrok_auth_token = "2abc..."

[validation]
enforce_domain_uniqueness = true

[logs]
file_level = "DEBUG"

[output]                # optional: only values you change are written
theme = "mono"          # default | mono | high-contrast
style = "rail"          # none | box | rail

[ssl.dns_providers.cloudflare]
api_token = "abc123..."

[ssl.dns_providers.client-zones]
api_token = "def456..."
```

### Bench config (`bench_config.toml`) [#bench-config-example]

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

## The rest of this section [#the-rest-of-this-section]

<Cards>
<Card title="Global config (`fm_config.toml`)" href="/lookup/configuration/global">
Keys that apply to every bench: the ngrok token, DNS-01 credential labels, logging, terminal output, network addressing, the proxy's published ports, retention defaults.
</Card>

<Card title="Bench identity, sites and lifecycle" href="/lookup/configuration/bench-basics">
`name`, `developer_mode`, `admin_tools`, `environment`, `upload_limit`, `restart_policy`, the per-bench `[sites."<site>"]` table, which site a bench-scoped command means, and create-time-only inputs (`db_name`, `github_token`, `python_version`, `node_version`).
</Card>

<Card title="Auth and SSL" href="/lookup/configuration/security">
The `[auth]` table guarding a bench's web and admin-tools surfaces, per-site overrides, and the `[[ssl.certificates]]` / `[ssl.dns_providers]` tables behind `fmx ssl`.
</Card>

<Card title="Runtime, deploy and backing services" href="/lookup/configuration/deploy">
`runtime`, `image`/`base_image`/`apps_from`, the `[build]`/`[switch]` pipeline tables, `[workers]`, `[jobs]`, an external `[sites."<site>".database]`, `[redis]`, `[[apps]]`.
</Card>

<Card title="Deploy history and other bench settings" href="/lookup/configuration/state">
`[deployments]` and a parked switch's `[deployments.in_progress]`, the per-bench `[prune]` override, `[schema]`, `[telemetry.newrelic]`.
</Card>

<Card title="Environment variables" href="/lookup/configuration/environment">
`FMX_HOME`, `FMX_LETSENCRYPT_STAGING`, `DOCKER_HOST`, CI detection, and every other variable fmx reads.
</Card>

<Card title="Workspace layout" href="/lookup/workspace">
The on-disk tree under `~/frappe/`: where each config file sits, which files fmx rewrites under you.
</Card>
</Cards>

## See also [#see-also]

- [What is on the machine](/understand): the runtime topology these settings control
- [Logs and debugging](/lookup/logs): `fm.log`, `fmx logs`, log retention
- [Migrations](/lookup/migrations): how `fmx migrate` and `fmx services migrate` apply config changes over time