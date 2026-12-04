# Where TLS terminates

This page is about placement, not issuance: running fmx's own nginx in front of a Docker project that is not a bench, and putting something else, such as Cloudflare or a load balancer, in front of fmx itself. See [HTTPS certificates](ssl.md) for issuing the certificate itself.

## Standalone mode

`--standalone` secures a domain served by an external Docker project rather than a bench. fmx writes a server block into `~/frappe/services/nginx-proxy/confd/<domain>.conf` so the ACME challenge can be answered and TLS terminated even before a backend exists, and records the domain in `external_domains.toml`.

It refuses a domain a bench already serves, or one that already has a live backend in the proxy (a container publishing `VIRTUAL_HOST` for it): point those at the bench instead with `fmx ssl add BENCH/DOMAIN`, or drop the conflicting backend first.

```bash
fmx ssl add example.com --standalone
```

`list`, `renew` and `remove` take `--standalone` the same way, and `fmx ssl list all` covers external domains and every bench at once.

Connect the backend by giving its container the nginx-proxy environment variables and joining fmx's proxy network:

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

Until that is in place the domain answers `503 Backend Not Connected` over HTTPS, which means the certificate is fine and only the backend is missing.

An add interrupted partway through, by Ctrl-C or a crash, leaves this placeholder vhost behind with no certificate and no entry in `external_domains.toml`: an orphan. `fmx ssl list --standalone` shows it with status `orphan`, and `fmx ssl remove --standalone DOMAIN` finds and removes it, which is the only cleanup it needs.

A failed issuance rolls back its own vhost automatically, so a plain failure, rather than an interruption, leaves nothing behind to clean up by hand.

`--skip-dns-check` and `--wait-for-dns` apply to standalone mode only; bench mode ignores them. `--skip-dns-check` turns off the pre-flight lookup (the A record for HTTP-01, the delegation CNAME when `--cname` is given), and `--wait-for-dns` polls for the delegation CNAME for up to 5 minutes, so it is only meaningful together with `--cname`.

## Behind an external TLS terminator {#behind-proxy}

Whether something in front of fmx terminates TLS (Cloudflare's proxied orange-cloud mode, or a load balancer of your own) is a fact about the host, not about one certificate, so it does not belong on `fmx ssl add`. Configure it once for the whole host instead:

```bash
fmx services trusted-proxies set --cdn cloudflare
```

See [Running fmx behind something else](../hosting.md#running-fmx-behind-something-else) for every deployment shape and the full command reference. The rest of this section is what the setting fixes on a certificate and what it does not.

Without a trusted set, fmx's HTTP to HTTPS redirect keys on its own connection scheme. Behind a Flexible-style edge that connection is always plain HTTP, so every request answers 301 and the browser reports a redirect loop.

Trusting the front fixes the redirect, and it also fixes the request-scoped things that depend on gunicorn believing the forwarded scheme: the post-login redirect, the session cookie's Secure flag, and the endpoints OAuth advertises.

!!! warning "The origin still needs its own certificate"
    The front holds the public certificate, but Frappe records its own address as `https://<domain>`, and fmx points that domain at its own listener inside the bench containers.

    So every server-side self-call the bench makes to itself (PDF rendering, OAuth callbacks, `get_url` fetches) still asks fmx's own listener for TLS. With no fmx-side certificate those calls fail while visitors see nothing wrong.

    `fmx ssl add BENCH/DOMAIN --dev` gives the domain a locally-trusted certificate for exactly this: self-calls never leave the host, so they never needed a publicly-trusted one.

The domain usually already holds a Let's Encrypt certificate from before it moved behind the front, and `fmx ssl add` refuses to add a different type onto an existing one (see [What fmx ssl add does](ssl.md#what-fmx-ssl-add-does)).

Remove it first: `fmx ssl remove BENCH/DOMAIN`, then add `--dev`. The gap is harmless here, because visitors reach the front's certificate the whole time; only the bench's own self-calls are affected while the dev certificate is missing.

!!! warning "A forged header still reaches gunicorn directly"
    Trusting the front makes fmx's own redirect unforgeable, but the proxy still relays whatever `X-Forwarded-Proto` a request carries on to gunicorn, and fmx cannot rewrite that header itself: a location that overrides one `proxy_set_header` replaces the base image's whole inherited set rather than adding to it, and re-declaring that set by hand is a fork that drifts on every image update.

    The trust is safe for traffic that actually came through the front, since fmx only believes the header from a trusted peer, but a request that reaches fmx directly still carries whatever scheme it claims, and gunicorn believes it.

    Closing that path is the operator's job: `fmx services ports --bind 127.0.0.1` makes the front the only address that can reach fmx, or put fmx behind a firewall rule to the same effect.

### The Cloudflare hint

fmx checks where the domain resolves when you run `fmx ssl add`. A domain inside Cloudflare's published ranges with no trusted proxies configured gets a hint that `fmx services trusted-proxies set --cdn cloudflare` may be wanted. It is advisory: nothing blocks, and when DNS cannot answer within a few seconds fmx says nothing rather than guessing.

Real client IPs are the other half of sitting behind an edge, and the same command supplies them: run `fmx services trusted-proxies set` so logs, `fmx auth enable --allow-ip` and frappe's rate limiting see the visitor rather than the edge ([Hosting guide](../hosting.md#running-fmx-behind-something-else)).
