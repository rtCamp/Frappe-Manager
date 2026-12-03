# Hosting on a server

The end-to-end runbook: from a fresh Ubuntu server to production benches served over HTTPS, one domain per client. Every step links to the guide that covers it in depth.

For a server you intend to keep, build the bench on the `image` runtime: the code, venv and assets are baked ahead of time, a release is one `fmx switch`, and a bad one is undone by another. `mount` puts an editable workspace on the server, which is what makes a production box drift from anything you can rebuild, so this runbook uses `image` and says where `mount` is the honest choice instead.

## 1. Prepare the server

On a fresh Ubuntu server:

- **Install Docker Engine**: follow [Docker's official instructions](https://docs.docker.com/engine/install/ubuntu/).
- **Let your user run Docker without root**: `sudo usermod -aG docker $USER`, then log out and back in. Verify with `docker ps`.
- **Never run fmx with sudo**: fmx refuses to run as root and exits without doing anything. Frappe's own bench refuses root too, and fmx's service containers are shared per host rather than per user, so a root run would fight the benches your own user owns. Adding your user to the `docker` group above is what removes the temptation.
- **Open ports 80 and 443** in your firewall or cloud security group; the global nginx proxy listens on them, and Let's Encrypt HTTP-01 validation needs port 80.
- **Point DNS at the server**: create an `A` (or `AAAA`) record for each client domain, e.g. `clientone.example.com -> your.server.ip`. See [Domains](domains.md).

## 2. Install fmx

```bash
uv tool install --python 3.13 frappe-manager
```

See [Installation](../getting-started/installation.md) for pipx and other options.

## 3. Create the production bench

Name the bench after the domain it will serve; the bench name is the primary domain. Build the image first, then create the bench onto it:

```bash
fmx bake --apps frappe --apps erpnext:version-16 --app-image local/clientone:v1
fmx create clientone.example.com -e prod --runtime image --app-image local/clientone:v1
```

`prod` gives you Gunicorn, restart-on-crash defaults, and no admin tools, the right defaults for a public server. See [Environments](../concepts/environments.md) for exactly what changes, and [How a bake works](../deploy/bake.md) for what goes into the image.

Every release after this is a bake and a switch, with a rollback that is one command: see [Deployment](../deploy/index.md).

!!! info "When `mount` is the honest choice"
    A bench you will edit on the server itself, a staging box, or a one-off demo: `fmx create clientone.example.com -e prod` with no `--runtime` gives you an editable workspace under Gunicorn. The cost is that the server's code becomes the only copy of what is running, and `fmx switch` refuses a mount bench, so there is no rollback to reach for. The way out is `fmx bake clientone.example.com`, which builds an image FROM that workspace; a new image bench created on it runs the same code with releases you can switch between.

## 4. Add HTTPS

```bash
fmx ssl add clientone.example.com/clientone.example.com --test-ca   # validate first
fmx ssl add clientone.example.com/clientone.example.com             # then issue
```

fmx installs no renewal timer, so add the renewal once per server:

```bash
# crontab: safe to run daily, certificates that are not due are skipped.
# Use the absolute path: cron's PATH does not include fmx, and the job fails silently without it.
0 3 * * * /full/path/to/fmx ssl renew all
```

The [DNS-01 and wildcard certificates](ssl-dns.md) guide covers the Cloudflare challenge for when port 80 is blocked or you need a wildcard certificate (`--challenge dns01`).

## 5. Verify

```bash
fmx info clientone.example.com
curl -I https://clientone.example.com
```

A `200` over HTTPS means DNS, the proxy, the certificate and the bench are all in place. `fmx info` shows the environment, the domains, the credentials and the live state of every service.

## Adding more client benches

One machine runs many benches behind the same nginx proxy; each new client is a repeat of steps 3-5 with its own domain:

```bash
fmx create clienttwo.example.com -e prod --runtime image --app-image local/clienttwo:v1
fmx ssl add clienttwo.example.com/clienttwo.example.com
```

- Point the new domain's DNS record at the same server first.
- Domains must be unique across the machine: fmx refuses to create a bench whose domain another bench already claims.
- Certificates are per-domain: run `fmx ssl add` for each bench (and each [alias domain](domains.md#alias-domains)).

## Staying safe

- **Backups**: fmx does not back up site data; `bench backup` does, and the artefacts live inside the bench you are backing up. See [Backup and restore](backup-restore.md), then get the files off the server.
- **Disk**: nothing in fmx cleans up on its own, so a server that runs for months accumulates migration sessions, deploy dumps and service logs. `fmx services info` shows a disk row naming what is reclaimable; `fmx prune BENCH` and `fmx services prune` are the commands that reclaim it, both plan first and ask before deleting anything.
- **HSTS**: off by default. fmx sends no Strict-Transport-Security header until you set one per bench in `bench_config.toml`: see [SSL certificates](../reference/configuration/security.md#ssl-certificates).
- **Upgrading fmx**: keep the CLI and your benches in sync; see [Upgrading fmx](../getting-started/installation.md#upgrading-fmx). Three commands in order: `fmx self upgrade`, then `fmx services migrate`, then `fmx migrate all`. Skipping the middle one makes the last refuse.
- **Behind a CDN or load balancer**: trusting the front is one host-level setting, not a per-certificate flag. See [Running fmx behind something else](#running-fmx-behind-something-else) below.
- **Monitoring**: report the web process to New Relic APM; see [Monitoring with New Relic](telemetry.md).
- **Web concurrency**: Gunicorn worker and thread counts have sensible RAM/CPU-based defaults; see [Web serving and concurrency](../concepts/web-serving.md).
- **Background jobs**: queue and worker tuning; see [Background jobs and workers](../concepts/background-jobs.md).

## When the shared tier stops

Every bench reaches the outside world through the shared `nginx-proxy`, and most keep their data in the shared `mariadb` (or `postgres`): one host, one point of failure for either. Stopping one of them does not stop a bench's containers:

```bash
fmx services stop mariadb   # bench containers stay up, but unreachable and without a database
fmx services stop all       # every bench on the host loses its route in and its database at once
```

Check what is actually running before you debug a bench that answers nothing:

```bash
fmx services info
```

The `services` row shows each shared service's live state (running or stopped), and the proxy's address is pinned, so a restart or a brief outage never strands a bench pointed at a stale address.

Bring a stopped service back the same way:

```bash
fmx services start mariadb
fmx services start all
```

## Running fmx behind something else

Three shapes fmx supports on one host:

| | Nothing in front | A local front (nginx, Caddy, another reverse proxy on this machine) | An edge or CDN (Cloudflare, a cloud load balancer) |
|---|---|---|---|
| Terminates TLS | fmx | the front | the edge |
| fmx receives | the real connection | plain HTTP + `X-Forwarded-Proto` | plain HTTP + `X-Forwarded-Proto` |
| Trust | nothing | `--local` | the edge's published ranges |

Two commands describe a fronted host, and neither is a per-certificate flag. The common case, a front on the same machine:

```bash
# Move the proxy off 80/443 so the local front can have them, and keep fmx
# reachable from nowhere but that front
fmx services ports --http 8080 --https 8443 --bind 127.0.0.1

# Tell fmx which peer is allowed to speak for the client
fmx services trusted-proxies set --local
```

`fmx services ports` also works before any stack exists: run it on a fresh host whose 80/443 are already taken, and it records the setting without creating anything. On a live host it recreates the proxy instead, briefly interrupting every bench, and asks first unless you pass `--yes`.

`--local` is the flag for a front on this same machine; `--trust 127.0.0.1` will not work, because fmx's proxy runs in a container and never sees the front's connection as loopback.

For an edge that owns its own IP ranges instead of running on this machine, fmx keeps listening on 80/443 and the trusted set names the edge:

```bash
fmx services trusted-proxies set --cdn cloudflare
```

`fmx services trusted-proxies status` prints the trusted set actually in force, so you can check it without re-reading the command that set it. See [fmx services](../commands/services.md) for `--client-ip-header` and every other flag.

!!! warning "Moving off port 80 breaks Let's Encrypt HTTP-01"
    The CA connects to port 80 at the domain's public name to validate it, and nothing on this host can change that. `fmx ssl add --challenge http01` is refused once `fmx services ports` has moved off 80, naming the alternatives: `--challenge dns01`, `--dev`, or `--custom`.

A fronted bench still needs its own certificate for its self-calls, and trusting the front has a residual gap of its own against a forged header: see [Behind an external TLS terminator](ssl-topology.md#behind-proxy) and [HTTPS and the client's address](../concepts/web-serving.md#https-and-the-clients-address) for both.

## Prefer an editable server instead?

This runbook builds immutable releases: bake an image, switch onto it, roll back in one command. A bench you intend to edit on the server itself is a `mount` bench, created without `--runtime image`; [Runtimes](../concepts/runtimes.md) is the comparison, and the cost is named in step 3 above.
