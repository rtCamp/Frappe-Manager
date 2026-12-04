# Web serving and concurrency

How a request reaches your site, and how many requests a bench can handle at once.

## The request path

Every request hits the machine-wide `nginx-proxy` (ports 80/443), which routes by the `Host:` header to the right bench's own nginx, which proxies to the bench's web process. Full topology: [What is on the machine](../machine/index.md).

Before it proxies anywhere, `nginx-proxy` applies whatever per-domain drop-ins are configured for that hostname: a 413 on upload or a maintenance 503 is decided at this first hop, before the request ever reaches the bench's own nginx. [The request path](../machine/request-path.md) has the fixed order those drop-ins apply in.

```
browser -> nginx-proxy (routes by domain) -> bench nginx -> web process
```

The bench's nginx does more than forward. It serves the site's own `public/` files off disk, sends `/socket.io` to the socketio container instead of the web process, and handles certificate renewal itself, without touching Frappe.

The bench nginx is also where HTTP basic auth is enforced, once `fmx auth enable` has turned it on, and it renders one `server` block per site the bench serves, so one site's auth or admin-tools routing never leaks onto a neighbouring site's hostnames. See [Bench, site, domain](index.md#bench-site-domain).

`/assets` is the interesting one, because where nginx looks depends on the [runtime](runtimes.md): a missing asset is a rebuild on mount, a rebake on image. [The request path](../machine/request-path.md) has the full lookup order and why a miss is recoverable only in `dev`.

## The web process: dev server vs Gunicorn

Which web process runs is decided by the bench's [environment](environments.md):

| | `dev` | `prod` |
|---|---|---|
| Process | `bench serve` (Werkzeug) + `bench watch` | Gunicorn, via the generated `config/fm-web-server.sh` |
| Concurrency | one process, a thread per request, no worker pool | workers x threads |
| Hot reload | yes (Werkzeug's reloader for Python, `bench watch` for assets) | no |
| On crash | stays down: supervisor does not restart the dev server | restarted by supervisor |

Switching is a settings change: `fmx update mybench --environment prod` (see [Environments](environments.md)).

## Gunicorn workers and threads

fmx sizes Gunicorn automatically:

```
workers = min(CPU count, RAM in MB / 256)
```

One worker per CPU core, capped so each worker has roughly 256 MB of RAM available, and never below 1. Workers use the `gthread` class, so each worker additionally serves several concurrent requests on threads.

Every value is read from `common_site_config.json` when present, otherwise computed:

| Key | Default | What it sets |
|---|---|---|
| `gunicorn_workers` | `min(CPU count, RAM MB / 256)` | `-w`, the worker process count |
| `gunicorn_threads` | `max(2, min(CPU count, 4))` | `--threads`, threads per worker |
| `gunicorn_max_requests` | `1000` | `--max-requests`, after which a worker is recycled (jitter is 10% of it) |
| `http_timeout` | `120` | `-t`, the seconds a request may take before Gunicorn kills the worker |

!!! warning "`http_timeout` above 120 does nothing on its own"
    The bench nginx proxies with a hardcoded `proxy_read_timeout 120`, so a request that outlives 120 seconds is cut off at that hop whatever Gunicorn is willing to wait. Long work belongs in a [background job](background-jobs.md), not a long request.

**Examples:**

- 4-core machine, 8 GB RAM -> 4 workers (CPU-bound)
- 8-core machine, 1 GB RAM -> 4 workers (RAM-bound: 1024 MB / 256)
- 2-core machine, 512 MB RAM -> 2 workers

### Overriding the worker count

The Gunicorn command line lives in a generated script, `config/fm-web-server.sh`, so a new value needs a regeneration pass before the restart picks it up:

```bash
fmx shell mybench -c "bench set-config -g gunicorn_workers 4"
fmx update mybench --reconfigure-supervisor --yes   # rewrites config/fm-web-server.sh and re-execs it
```

!!! warning "Too few = slow, too many = OOM"
    Too few workers and requests queue up; too many and RAM runs out. The default formula balances CPU utilization and memory; override only with a measured reason.

## HTTPS and the client's address

TLS terminates at the global proxy, so the bench's nginx and Frappe both speak plain HTTP. Two headers carry what was lost, and both hops are configured to pass them:

- **`X-Forwarded-Proto`.** fmx's own HTTP→HTTPS redirect, which lives on the global proxy, does not trust this header by its mere presence: a peer-keyed `geo`/`map` pair decides `$fm_client_scheme` per request, using the forwarded value for a peer in `fmx services trusted-proxies`' trusted set and the scheme of the connection fmx actually received for everyone else.

    That is what makes the redirect unforgeable: a forged `X-Forwarded-Proto` from an untrusted address cannot skip it.

    The bench nginx and gunicorn are a separate story: they see the raw header the global proxy relays inward, unrewritten, and gunicorn is told to trust it at all only once a trusted set is configured (see the warning below).

    Frappe reads the header directly, not the WSGI scheme: `frappe.utils.get_url()` treats exactly the value `https` as HTTPS and anything else as HTTP, and that decides every absolute URL it builds (email links, redirects, OAuth callbacks).

    Setting `host_name` in the site config overrides all of it, which is why `fmx ssl add` writes it only when the certified domain is the site's own canonical name, and leaves it alone for an alias.
- **`X-Real-IP`.** The bench nginx only ever sees the global proxy's address; fmx restores the real client address with a generated `real-ip.conf` overlay. See [Restoring the visitor's IP](../machine/request-path.md#real-ip) for the overlay and what re-materialises it on every `fmx start`.

    Behind a CDN the proxy's own `remote_addr` is the edge, not the visitor: `fmx services trusted-proxies set` is what teaches it otherwise.

!!! warning "Gunicorn still sees the raw header"
    `$fm_client_scheme` only protects fmx's own redirect. Once a trusted set makes the global proxy relay `X-Forwarded-Proto` inward at all (`TRUST_DOWNSTREAM_PROXY`), gunicorn trusts whatever value arrives, including from a request that reaches fmx directly, bypassing whatever sits in front of it.

    fmx cannot rewrite the header itself; close the gap by making fmx unreachable except through the front (`fmx services ports --bind 127.0.0.1`) or a firewall rule.

## Customizing the bench's nginx yourself

fmx renders one file in a bench's nginx config and leaves everything else alone. To add your own directives or take over a domain, see [Customizing the bench's nginx](../server/nginx-customization.md).

## See also

- [Background jobs and workers](background-jobs.md): the other kind of "worker"
- [Environments](environments.md): switching dev/prod
- [What is on the machine](../machine/index.md): containers and networking
