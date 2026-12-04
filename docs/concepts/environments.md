# Environments: dev vs prod

Environment decides how the web process runs: `dev` serves through Frappe's auto-reloading dev server, `prod` through Gunicorn. It also sets a few defaults that come bundled with each, restart policy and developer mode. Admin tools are their own create-time default, off either way; see [below](#4-admin-tools-mailpit-and-adminer).

!!! note "Runtime comes first"
    Environment does not decide where your code lives; that's the [runtime (mount vs image)](runtimes.md). A `prod` bench can still be fully editable (`mount`), and an immutable `image` bench can run `dev`. Read [Concepts](index.md) first if you haven't.

Running `dev` on a public server is asking for trouble: it exposes debug tools, runs an unsupervised dev server, and won't come back after a crash. Switch such benches to `prod`.

## Switching environments

```bash
# Create a production bench
fmx create mybench --environment prod

# Switch existing bench to production
fmx update mybench --environment prod

# Switch back to development
fmx update mybench --environment dev
```

!!! warning "What gets restarted"
    Only the `frappe` container is recreated when switching environments. Workers, nginx, and Redis stay running. The bench will be briefly unavailable during the switch.

---

## Quick comparison

| | `dev` | `prod` |
|---|---|---|
| **Web server** | Werkzeug, a thread per request | Gunicorn (multi-worker) |
| **Restart on crash** | ❌ supervisord leaves the process down | ✅ supervisord restarts the web process |
| **Hot-reload** | ✅ Assets + Python | ❌ Disabled |
| **Performance** | Slower (for DX) | Optimized for load |
| **Use for** | Local development | Staging, production servers |

---

## What actually changes

### 1. Web server process

**Development (`dev`):** supervisord runs two Frappe bench processes.

```bash
bench serve --host 0.0.0.0 --port 80   # Werkzeug development server
bench watch                            # asset rebuild watcher
```

fmx runs `bench serve` as a single process, with no worker pool; [Web serving](web-serving.md) has the concurrency comparison against Gunicorn. `--host` and `--port` are `bench serve`'s own options; fmx supplies `0.0.0.0:80`, and falls back to `--port 80` alone on bench releases that do not accept `--host`. supervisord is told not to restart either process if it dies.

**Production (`prod`):** supervisord runs a generated wrapper, `workspace/frappe-bench/config/fm-web-server.sh`, which execs Gunicorn with worker and thread counts fmx sizes from the host's CPU and RAM. See [Web serving and concurrency](web-serving.md) for the sizing formula and the `common_site_config.json` keys that override each value.

This same wrapper is also where New Relic APM gets wired in, when enabled; see [Monitoring with New Relic](../server/telemetry.md).

!!! warning "`--preload` rules out an in-place code reload"
    fmx always passes `--preload`, so Gunicorn imports `frappe.app` in the master process before forking workers.

    A HUP to the master therefore does not pick up changed Python, and restarting the web process takes the whole tier down for as long as the master needs to come back.

    Prod is not a place to edit code: ship it as an image with `fmx bake` and `fmx switch`, or work on a `dev` bench.

---

### 2. Restart policy

The Docker restart policy is a **per-bench setting** (`restart_policy` in `bench_config.toml`), applied to the `frappe` container, workers, and all bench services.

Environment only picks the *default at create time*: a `dev` bench's containers stay down after a crash or host reboot (run `fmx start mybench` manually), while a `prod` bench's containers auto-restart unless you explicitly stopped them with `fmx stop`.

Accepted values and defaults: [`restart_policy` reference](../reference/configuration/bench-basics.md#restart-policy).

Change it any time, independently of the environment:

```bash
fmx update mybench --restart-policy unless-stopped   # no | always | on-failure | unless-stopped
```

!!! warning "Switching environments does not change the restart policy"
    `fmx update mybench --environment prod` switches the serving mode but keeps the bench's existing restart policy. A bench created as `dev` keeps policy `no` until you set `--restart-policy unless-stopped` yourself. FM warns if you set policy `no` on a production bench.

---

### 3. Frappe developer mode

**Developer mode** is Frappe's built-in development flag (stored in `common_site_config.json`). It controls:

- Unminified JS/CSS assets (easier debugging)
- Full Python tracebacks in the browser
- Hot-reloading of Python changes without restart

It is on by default in `dev` benches and off in `prod` ones; see the [`developer_mode` reference](../reference/configuration/bench-basics.md#developer-mode).

You can toggle `developer_mode` **independently** of the environment:

```bash
# Enable developer mode in production (not recommended)
fmx update mybench --developer-mode enable

# Disable developer mode in development (rare)
fmx update mybench --developer-mode disable
```

`--developer-mode` is a mount-runtime option, with one asymmetry on an `image` bench: `--developer-mode enable` is refused outright, because image runtime bakes developer mode in and there's nothing left to turn on.

`--developer-mode disable` goes through fine, it just reports "already disabled," since `fmx create` sets developer mode off on every image bench to begin with.

Runtime is fixed at create time, so if you actually want developer mode on, use a mount bench; seed it from the same release with `fmx create NAME --apps-from REPO:TAG` if you want the same code.

!!! info "Environment vs developer mode"
    **Environment** (`dev`/`prod`) controls the web server type and restart policy. **Developer mode** controls Frappe's debug features. They're related but independent: you can run prod environment with developer mode enabled, though this isn't recommended for production servers.

---

### 4. Admin tools (Mailpit and Adminer)

| Tool | Purpose | Access URL |
|------|---------|------------|
| **Mailpit** | Email testing (catches all outgoing emails) | `http://mybench.localhost/mailpit` |
| **Adminer** | Database web UI | `http://mybench.localhost/adminer` |

Both are off by default, on `dev` and `prod` alike.

Adminer is a full database console routed on the bench's own hostname, and a dev bench isn't always a laptop, so `fmx create` never turns it on for you, not even with `--environment dev`.

This is a **create-time default**; existing benches keep whatever `admin_tools` they recorded.

See the [`admin_tools` reference](../reference/configuration/bench-basics.md#admin-tools).

Turn them on explicitly:

```bash
fmx tools enable mybench
fmx tools disable mybench
```

See [Admin tools](../develop/admin-tools.md) for details.

---

### 5. Dev packages

If your apps declare dev dependencies in `pyproject.toml` under `[tool.bench.dev-dependencies]`, you can sync them:

```bash
fmx update mybench --sync-dev-packages
```

| Environment | Effect |
|-------------|--------|
| `dev` | **Installs** dev packages |
| `prod` | **Removes** dev packages (keeps the venv lean) |

---

## When to use each environment

Use `dev` on your own machine, while you're editing app code and want the asset watcher and browser tracebacks; add `fmx tools enable` if you want Mailpit and Adminer too. Use `prod` anywhere the bench is reachable by other people: multi-worker serving, containers that come back after a crash or reboot, and no debug surface.

!!! tip "Staging servers"
    For staging that mirrors production, run `prod` with `--developer-mode enable` if you need detailed error tracebacks during testing.

---

!!! info "See also"
    - [VS Code integration](../develop/vscode.md): attach debugger to dev benches
    - [Hosting on a server](../server/hosting.md): the full dev-to-prod go-live sequence
    - [Deployment](../deploy/index.md): ship production code as immutable images
    - [Admin tools](../develop/admin-tools.md): Mailpit and Adminer details
    - [Logs and debugging](../reference/logs.md): file layout and `fmx logs` usage in each environment
    - [Web serving and concurrency](web-serving.md): Gunicorn workers and threads
    - [Monitoring with New Relic](../server/telemetry.md): APM instrumentation for a prod bench
    - [Issuing a certificate](../server/https/ssl.md): secure production benches with HTTPS
