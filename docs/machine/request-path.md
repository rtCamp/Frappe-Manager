# The request path

From the port the machine listens on to the process that runs your code.


Every request crosses the same hops, and each one changes something that the next hop depends on.

```
client (or CDN edge)
  → nginx-proxy               published :80/:443, TLS terminates here
  → bench nginx               on fm-frontend-network, :80 exposed only
  → gunicorn / bench serve    or socketio for /socket.io
```

1. **The global proxy** is the only fmx container that publishes host ports. It reads the `Host:` header and picks the bench whose nginx carries a matching `VIRTUAL_HOST` (fmx sets it to the bench's primary domain plus every `alias_domains` entry). It terminates TLS using the certs under `services/nginx-proxy/certs/`. Before it proxies anywhere, it applies whatever per-domain drop-ins are configured for that hostname, in a fixed order: upstream retry, then the upload limit, then the maintenance page, then HSTS, then the HTTP-to-HTTPS redirect.
2. **The bench's nginx** serves `/assets` and public site files as static files, proxies `/socket.io` to the `socketio` container, and sends everything else to the web process as `@webserver`. It also answers `/.well-known/acme-challenge/` itself, so certificate renewal never touches Frappe; its document root is `/workspace/frappe-bench/sites`. Admin tools, when enabled, are proxied from `/mailpit/` and `/adminer/` here too.
3. **The web process** is gunicorn in prod and `bench serve` in dev, both on port 80 inside the container.

!!! warning "The `/assets` fallthrough is a dev-only safety net"
    `/assets` is `try_files $uri @webserver`, so a bundle nginx cannot find is retried against the web process. That recovers the file only in `dev`: frappe wraps its app in `application_with_statics()` inside `serve()`, whereas prod runs `gunicorn frappe.app:application`, the bare module-level app with no static middleware.

    In prod the miss is a hard 404, and where nginx was looking depends on the runtime:

    - **`mount`:** the stock `-nginx` image plus the single `./workspace:/workspace` bind, so nginx reads `/workspace/frappe-bench/sites/assets` live off the host. A missing bundle means the bench has not built it; rebuild it in the bench.
    - **`image`:** the baked `<repo>-nginx:<tag>` image (`Docker/nginx/Dockerfile`, the `app-assets` stage) carries its own copy of the built bundles at that same path; the image-mode bind only covers the whole `sites/` directory, whose own `sites/assets` is a symlink to `/workspace/frappe-bench/assets` (where the app image keeps the real files), so nothing on the host masks what was baked.

      A missing bundle needs a rebake.

### The frontend network is the only way in {#frontend-network}

Bench nginx declares `expose: 80`, never `ports:`. Nothing about a bench is reachable from the host or the LAN; the only route in is the shared `fm-frontend-network` that the global proxy also sits on.

Both shared networks get a `/16` in `10.0.0.0/8`, chosen the same way: fmx reuses the subnet of a same-named network that is already running (from a previous install, say), and otherwise picks the first free `10.x.0.0/16`, preferring `10.1.0.0/16` for the frontend and a different free range for the backend once the frontend's is taken.

Each choice is made once and persisted in `fm_config.toml`: the frontend as [`network.subnet_cidr`](../reference/configuration/global.md#network) and the proxy's static address as `network.proxy_ip`, the backend as `network.backend_subnet_cidr`. Both are written into the services compose file.

!!! note "Containers resolve their own domain to the proxy"
    `frappe`, `socketio` and `schedule` get `extra_hosts` entries mapping the bench's domains to the proxy's frontend-network IP. An outbound HTTP call from inside the bench to its own site therefore travels the full chain rather than short-circuiting, so it sees the same nginx rules and the same TLS as an external visitor.

### Restoring the visitor's IP {#real-ip}

Because every request reaches bench nginx from the proxy's own frontend-network address, `$remote_addr` there would otherwise be the proxy for the entire internet, and frappe's `request_ip`, its per-IP rate limiting and the Activity Log would see one address for every visitor.

fmx fixes this in two halves:

- **Bench nginx** gets an fmx-generated `configs/nginx/conf/custom/real-ip.conf` containing `set_real_ip_from <frontend subnet>;` and `real_ip_header X-Real-IP;`. The frontend network being the only route in is what makes trusting that whole subnet safe.

  The file is regenerated whenever the compose file is regenerated and on every `fmx start`, so a bench never boots without it once the subnet is known.
- **The global proxy** needs the same treatment only when something else sits in front of it. `fmx services trusted-proxies set --cdn cloudflare` (or `--trust <CIDR>`, repeatable) writes the trusted ranges and the header to read into the proxy's `conf.d`. Without it, a CDN's edge address is what the proxy calls the client, and that is what it forwards on.

The same trusted set now decides two more things, not only the logged address: the scheme fmx's HTTP-to-HTTPS redirect believes a visitor arrived on, and whether gunicorn trusts a forwarded scheme at all (`TRUST_DOWNSTREAM_PROXY`).

A `geo`/`map` pair in the proxy's `conf.d` resolves `$fm_client_scheme` per request from the connecting peer, using the forwarded value for a peer in the trusted set and the scheme of the connection fmx actually received for everyone else.

See [Web serving: HTTPS and the client's address](../concepts/web-serving.md#https-and-the-clients-address) for the full chain and its one residual gap.

```bash
# Trust Cloudflare's published ranges, reading the client from CF-Connecting-IP
fmx services trusted-proxies set --cdn cloudflare

# Trust your own load balancer instead (X-Forwarded-For by default)
fmx services trusted-proxies set --trust 203.0.113.0/24

# Show what is trusted right now
fmx services trusted-proxies status
```

!!! warning "Trust only what you actually sit behind"
    Whatever the proxy trusts fully controls the client IP that fmx, your logs and frappe go on to see, and now the scheme its redirect and gunicorn believe too.

    Each `set` replaces the whole trusted set, so pass every range you sit behind in one call; `fmx services trusted-proxies clear` returns to trusting nothing, which behind a front that still forwards plain HTTP means an immediate redirect loop.

### Why a TLS-terminating CDN does not loop {#https-method}

fmx pins `HTTPS_METHOD=noredirect` on every bench nginx container. `jwilder/nginx-proxy` would otherwise 301 plain HTTP to HTTPS; behind a CDN that terminates TLS and forwards HTTP to the origin, that redirect is what produces a redirect loop. With `noredirect` the proxy serves both schemes and leaves the redirect decision to the edge.

Per-domain HTTP-to-HTTPS redirects that fmx *does* want live in `services/nginx-proxy/vhostd/<domain>`, written by `fmx ssl add`.

---

**See also:** [Web serving and concurrency](../concepts/web-serving.md), [Docker networks and volumes](docker.md)
