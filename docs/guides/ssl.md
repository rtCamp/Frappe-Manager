# HTTPS certificates

Frappe Manager issues and installs Let's Encrypt certificates for your benches using either the HTTP-01 challenge (the default) or DNS-01 through Cloudflare. It can also mint locally-trusted certificates from its own CA for development, import a certificate you already have with `--custom`, and front external Docker projects that share its proxy network.

This page covers what `fmx ssl add` does, the two challenge types, what to check before you start, and the default HTTP-01 setup. The sibling pages linked at the bottom cover DNS-01 and wildcard certificates, bringing your own certificate, where TLS terminates, and renewals and troubleshooting.

## What `fmx ssl add` does

With no mode flag, `fmx ssl add` issues from Let's Encrypt:

1. Installs acme.sh on first use into `~/frappe/services/nginx-proxy/ssl/acmesh/.acme.sh/`.
2. Runs the ACME challenge against Let's Encrypt. For HTTP-01, acme.sh drops the validation file into the bench's nginx webroot, which is served at `/.well-known/acme-challenge/`. For DNS-01, acme.sh creates and then removes a `_acme-challenge` TXT record through the Cloudflare API.
3. Copies the issued certificate to `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/` and symlinks it into the proxy's `certs/` directory, where nginx-proxy reads it.
4. Writes a `vhostd/<domain>` snippet that redirects HTTP to HTTPS, then restarts nginx-proxy.
5. Records the certificate in the bench's `bench_config.toml`, and updates the site's `host_name` the same way in every mode.
6. Rewrites the bench's compose files to match, and prints `Run 'fmx start BENCH'`: only the services whose definition changed are recreated, so jobs already running are undisturbed until then. This happens on every successful add or remove, not only `--dev`/`--custom`.

When the domain is the site's own name, issuing also sets that site's `host_name` to `https://<domain>`. A certificate for an alias leaves `host_name` alone: a site's name is its canonical domain, and an alias is an alternate for it. Frappe builds emails, password resets and links from `host_name`, so writing the alias there would silently rename the site.

`fmx ssl remove` applies the same rule in reverse. Either direction, a write that fails is a warning naming the `bench set-config host_name` command to run by hand, not silence: the certificate change itself still succeeded.

`--dev` and `--custom` ([details](ssl-custom.md)) replace the first three steps: `--dev` signs a certificate from fmx's local CA, and `--custom` validates and copies files you supply, into `ssl/dev/<domain>/` and `ssl/custom/<domain>/` respectively. The symlink, redirect, restart and config steps are identical in every mode.

A domain already holding any certificate refuses a new `fmx ssl add`, except `--custom` replacing another `--custom` in place (see [Bringing your own certificate](ssl-custom.md#custom-certificates)). Changing type, or re-adding the same type, needs `fmx ssl remove BENCH/DOMAIN` first: the domain serves plain HTTP for the gap between the two commands.

!!! warning "Nothing renews on its own"
    fmx installs no cron job, timer, or daemon. `fmx ssl renew` only runs when you run it. Set up the cron job in [Renewals](ssl-renewals.md#renewals) the same day you issue your first certificate.

## Challenge types

| | HTTP-01 | DNS-01 |
|---|---|---|
| **How it works** | Let's Encrypt fetches a validation file from `http://yourdomain/.well-known/acme-challenge/` | acme.sh adds a TXT record to your Cloudflare zone, then removes it |
| **Port 80 required** | ✅ Yes | ❌ No |
| **Wildcard certs** | ❌ No | ✅ Yes |
| **Best for** | Public domains with open ports | Firewalled servers, wildcard domains, internal infrastructure |
| **Supported DNS providers** | N/A | Cloudflare |
| **Setup complexity** | Simple (default) | Requires API credentials |

Neither applies to local development: `--dev` issues a locally-trusted certificate from fmx's own CA, with no internet, public DNS, or open port (see [Local development certificates](ssl-custom.md#local-development-certificates-dev)).

!!! note "HTTP-01 and a password prompt coexist; maintenance mode does not"
    `fmx auth` puts an HTTP basic auth prompt in front of a bench, but the bench nginx serves `/.well-known/acme-challenge/` with `auth_basic off`, so issuance and renewal are never blocked by it.

    `fmx maintenance` is different: it exempts nothing by default, so if a renewal falls due while the maintenance page is up, allow the path explicitly with `fmx maintenance enable <bench> --allow-path '/.well-known/acme-challenge/*'`.

---

## Before you start

**Both challenge types:** the domain must already be configured on the bench. `fmx ssl add` only accepts the bench's own name or one of its alias domains, and refuses anything else. Add an alias first:

```bash
fmx domain add mybench example.com
```

`fmx ssl add` takes a `BENCH/DOMAIN` address. `BENCH/all` issues one certificate per domain the bench serves; a bare `all` is refused, because issuing for every domain of every bench in one command can cross Let's Encrypt's rate limit before you notice.

### HTTP-01 checklist

- [ ] The domain's A record points to this server's public IP
- [ ] Ports 80 and 443 are open in your firewall and security group
- [ ] No other process owns port 80 on the host

!!! note "A moved HTTP port refuses HTTP-01 outright"
    Let's Encrypt's CA dials port 80 directly, so if the proxy's own HTTP port has moved off 80 (`fmx services ports`), `fmx ssl add` refuses before it starts, naming `--challenge dns01`, `--dev`, or `--custom` as the alternatives.

### DNS-01 checklist

- [ ] Cloudflare manages the DNS zone for the domain
- [ ] You have a Cloudflare API Token scoped to **Zone > DNS > Edit** for that zone
- [ ] The token is saved with `fmx ssl dns-config cloudflare`

!!! warning "Rehearse first"
    `--test-ca` issues against the Let's Encrypt **staging** CA and keeps nothing: no certificate is installed, no symlink or `vhostd` redirect is written, and nginx is not restarted. It does still reach the staging endpoint and register an account there, so it is a network operation, not an offline check.

    Use it to burn mistakes on staging instead of your [production rate limit](https://letsencrypt.org/docs/rate-limits/) (50 certificates per registered domain per week, 5 per identical set of names per week).

---

## HTTP-01 setup

```bash
fmx ssl add mybench/example.com --test-ca
```

A successful rehearsal ends with `Certificate generated successfully (staging)` followed by the skipped-step lines (symlinks, redirect config, nginx restart, config save). Then issue for real:

```bash
fmx ssl add mybench/example.com
```

Verify:

```bash
fmx ssl list mybench
curl -I https://example.com
```

`fmx ssl list mybench` also shows configured domains that have no certificate yet, which is the fastest way to spot an alias you forgot to secure.

Secure every alias in one pass with `fmx ssl add mybench/all`, which issues one certificate per domain the bench serves.

---

!!! info "See also"
    - [fmx ssl command reference](../commands/ssl.md): every flag and subcommand
    - [Cloudflare DNS config: `fmx ssl dns-config cloudflare`](../commands/ssl.md#fmx-ssl-dns-config-cloudflare)
    - [Environments](../concepts/environments.md): prod and dev differences
    - [Configuration reference](../reference/configuration.md#ssl-certificates): how certificates are recorded in `bench_config.toml`

## Go deeper

<div class="grid cards" markdown>

-   :lucide-cloud:{ .lg .middle } &nbsp; **[DNS-01 and wildcard certificates](ssl-dns.md)**

    ---

    Issuing through Cloudflare, covering a wildcard domain, and delegating the challenge record when your zone lives elsewhere.

-   :lucide-key-round:{ .lg .middle } &nbsp; **[Bringing your own certificate](ssl-custom.md)**

    ---

    Importing a certificate with `--custom`, trusting a private CA, and locally-trusted certificates for development with `--dev`.

-   :lucide-route:{ .lg .middle } &nbsp; **[Where TLS terminates](ssl-topology.md)**

    ---

    Standalone mode for external Docker projects, and putting fmx behind Cloudflare or a load balancer.

-   :lucide-refresh-cw:{ .lg .middle } &nbsp; **[Renewals and troubleshooting](ssl-renewals.md)**

    ---

    The renewal cron, fixes for the most common failures, where certificate files live, and credential security notes.

</div>
