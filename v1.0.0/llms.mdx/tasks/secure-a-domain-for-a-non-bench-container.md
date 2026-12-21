# Securing a domain for a container that isn't a bench (/tasks/secure-a-domain-for-a-non-bench-container)

Terminate TLS through fmx's own proxy for a container that isn't a bench:

```bash
fmx ssl add example.com --standalone
```

fmx writes a server block into `~/frappe/services/nginx-proxy/confd/<domain>.conf` so the ACME challenge can be answered and TLS terminated even before a backend exists, and records the domain in `external_domains.toml`.

Check it:

```bash
fmx ssl list all   # covers external domains and every bench at once
curl -I https://example.com
```

Until a backend is connected the domain answers `503 Backend Not Connected` over HTTPS, which means the certificate is fine and only the backend is missing.

## Before you start [#before-you-start]

- The domain must not already be served by a bench, or already have a live backend in the proxy (a container publishing `VIRTUAL_HOST` for it). Point those at the bench instead with `fmx ssl add BENCH/DOMAIN`, or drop the conflicting backend first.
- `list`, `renew` and `remove` all take `--standalone` the same way.

## Connecting the backend [#connecting-the-backend]

Give the container the nginx-proxy environment variables and join fmx's proxy network:

```yaml
services:
  your-app:
    environment:
      VIRTUAL_HOST: example.com
      VIRTUAL_PORT: 80
    networks:
      - fm-frontend-network

networks:
  fm-frontend-network:
    external: true
```

## Pre-flight checks on the DNS record [#pre-flight-checks-on-the-dns-record]

`--skip-dns-check` and `--wait-for-dns` apply to standalone mode only; bench mode ignores them. `--skip-dns-check` turns off the pre-flight lookup (the A record for HTTP-01, the delegation CNAME when `--cname` is given), and `--wait-for-dns` polls for the delegation CNAME for up to 5 minutes, so it is only meaningful together with `--cname`. See [CNAME delegation](/tasks/issue-certificate-when-port-80-is-closed#cname-delegation) for the flag itself.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| `fmx ssl add example.com --standalone` is refused | A bench already serves the domain, or a container already publishes `VIRTUAL_HOST` for it | Use `fmx ssl add BENCH/DOMAIN` instead, or drop the conflicting backend first |
| Domain answers `503 Backend Not Connected` | No backend joined the proxy network yet | Add the `VIRTUAL_HOST`/`VIRTUAL_PORT` environment and `fm-frontend-network` to your container |
| `fmx ssl list --standalone` shows status `orphan` | An add was interrupted partway through (Ctrl-C or a crash), leaving the placeholder vhost behind with no certificate and no `external_domains.toml` entry | `fmx ssl remove --standalone DOMAIN`, which finds and removes it; this is the only cleanup it needs |

A failed issuance (as opposed to an interruption) rolls back its own vhost automatically, so a plain failure leaves nothing behind to clean up by hand.

See [Issuing a certificate](/tasks/issue-https-certificate) for securing an actual bench's domain, and [Running fmx behind a proxy or CDN](/tasks/run-fmx-behind-a-proxy-or-cdn) for placement the other direction, something in front of fmx itself.