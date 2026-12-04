# HTTPS certificates

Issue a Let's Encrypt certificate for a bench and serve it over HTTPS:

```bash
fmx ssl add mybench/example.com --test-ca   # rehearse against the staging CA first
fmx ssl add mybench/example.com             # then issue for real
```

Verify:

```bash
fmx ssl list mybench
curl -I https://example.com
```

A `200` over HTTPS means the certificate is installed and the domain is live. `fmx ssl list mybench` also flags any configured domain that has no certificate yet.

!!! warning "Nothing renews on its own"
    fmx installs no cron job, timer, or daemon. Set up the renewal cron the same day you issue your first certificate: see [Renewals](ssl-renewals.md#renewals).

## Before you start

The domain must already be configured on the bench — `fmx ssl add` only accepts the bench's own name or one of its alias domains:

```bash
fmx domain add mybench example.com
```

Then, for the default HTTP-01 challenge used above:

- The domain's A record points at this server's public IP.
- Ports 80 and 443 are open in your firewall and security group.
- No other process owns port 80 on the host.

No public server, or port 80 closed to you? Two alternatives, covered on their own pages:

- **No internet access at all** (local development): [`--dev` issues from fmx's own CA](ssl-custom.md#local-development-certificates-dev).
- **Port 80 blocked, or you need a wildcard domain**: [`--challenge dns01` through Cloudflare](ssl-dns.md).

Already hold a certificate from your own issuer? [Import it with `--custom`](ssl-custom.md#custom-certificates) instead of issuing one.

Secure every alias domain the bench serves in one pass:

```bash
fmx ssl add mybench/all
```

## If it fails

- **Refused outright, naming `--challenge dns01`, `--dev`, or `--custom`**: the proxy's HTTP port has moved off 80 (`fmx services ports`), so Let's Encrypt cannot reach it to validate. Use one of the named alternatives.
- **A domain already holds a certificate**: `fmx ssl add` refuses to add a second one. Run `fmx ssl remove mybench/example.com` first (the domain serves plain HTTP for the gap between the two commands), or see [replacing a `--custom` certificate in place](ssl-custom.md#custom-certificates).
- **Behind Cloudflare's proxy (orange cloud) or another edge**: trust it once for the whole host, or the origin's own redirect loops: `fmx services trusted-proxies set --cdn cloudflare`. Details: [Where TLS terminates](ssl-topology.md#behind-proxy).
- **Anything else**: [Renewals and troubleshooting](ssl-renewals.md) covers the full set of failures and fixes.

---

!!! info "What `fmx ssl add` actually does"
    For the full step-by-step (what acme.sh does, which files get written, what `--dev` and `--custom` replace instead), see [What `fmx ssl add` does](#what-fmx-ssl-add-does) below — or skip it if the commands above already worked.

!!! info "See also"
    - [fmx ssl command reference](../commands/ssl.md): every flag and subcommand
    - [Environments](../concepts/environments.md): prod and dev differences
    - [Configuration reference](../reference/configuration/security.md#ssl-certificates): how certificates are recorded in `bench_config.toml`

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

---

## What `fmx ssl add` does {#what-fmx-ssl-add-does}

Appendix, for the reader who wants the mechanism rather than the task above.

With no mode flag, `fmx ssl add` issues from Let's Encrypt:

1. Installs acme.sh on first use into `~/frappe/services/nginx-proxy/ssl/acmesh/.acme.sh/`.
2. Runs the ACME challenge against Let's Encrypt. HTTP-01 drops a validation file into the bench's nginx webroot; DNS-01 creates and removes a `_acme-challenge` TXT record through the Cloudflare API.
3. Copies the issued certificate into `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/` and symlinks it into the proxy's `certs/` directory.
4. Writes a `vhostd/<domain>` redirect snippet and restarts nginx-proxy.
5. Records the certificate in the bench's `bench_config.toml`, and sets the site's `host_name` when the domain is the site's own name (never for an alias — Frappe builds emails and links from `host_name`, so writing an alias there would silently rename the site).
6. Rewrites the bench's compose files to match and prints `Run 'fmx start BENCH'`.

`--dev` and `--custom` ([details](ssl-custom.md)) replace steps 1-3 only; the symlink, redirect, restart and config steps are identical in every mode.

| | HTTP-01 | DNS-01 |
|---|---|---|
| **Port 80 required** | Yes | No |
| **Wildcard certs** | No | Yes |
| **Supported DNS providers** | N/A | Cloudflare |
