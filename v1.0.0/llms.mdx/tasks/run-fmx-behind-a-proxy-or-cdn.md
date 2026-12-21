# Running fmx behind a proxy or CDN (/tasks/run-fmx-behind-a-proxy-or-cdn)

Tell fmx what sits in front of it so redirects, cookies and client IPs are all correct. The common case, a front on the same machine:

```bash
fmx services ports --http 8080 --https 8443 --bind 127.0.0.1
fmx services trusted-proxies set --local
```

For an edge that owns its own IP ranges instead (Cloudflare, a cloud load balancer), fmx keeps listening on 80/443 and the trusted set names the edge:

```bash
fmx services trusted-proxies set --cdn cloudflare
```

Check which set is actually in force:

```bash
fmx services trusted-proxies status
```

A correct redirect no longer loops: `curl -I http://example.com` through the front answers a single 301 to `https://`, not a repeating one.

`fmx services trusted-proxies set` prints "Trusted proxies active" only once the proxy is confirmed serving the new trust set, waiting up to 10 seconds for a new nginx worker to come up. Past that bound it warns "Trusted proxies written and validated (...), but the proxy did not reload; run 'fmx services restart nginx-proxy' to apply it" instead, so a request can still reach fmx with the OLD trust in force (or none at all) until you run that command: do not treat the write alone as the edge or front being trusted yet.

## Which shape you have [#which-shape-you-have]

| | Nothing in front | A local front (nginx, Caddy, another reverse proxy on this machine) | An edge or CDN (Cloudflare, a cloud load balancer) |
|---|---|---|---|
| Terminates TLS | fmx | the front | the edge |
| fmx receives | the real connection | plain HTTP + `X-Forwarded-Proto` | plain HTTP + `X-Forwarded-Proto` |
| Trust | nothing | `--local` | the edge's published ranges |

`--local` is the flag for a front on this same machine; `--trust 127.0.0.1` will not work, because fmx's proxy runs in a container and never sees the front's connection as loopback.

## Before you start [#before-you-start]

`fmx services ports` also works before any stack exists: run it on a fresh host whose 80/443 are already taken, and it records the setting without creating anything. On a live host it recreates the proxy instead, briefly interrupting every bench, and asks first unless you pass `--yes`.

Whether something in front of fmx terminates TLS is a fact about the host, not about one certificate, so it does not belong on `fmx ssl add`: configure it once here instead. See every other flag, including `--client-ip-header`, at [`fmx services`](/lookup/commands/services).

<Callout type="warn" title="Moving off port 80 breaks Let's Encrypt HTTP-01">
`fmx ssl add --challenge http01` is refused once `fmx services ports` has moved off port 80. See [Issuing a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed) for the alternatives: `--challenge dns01`, `--dev`, `--custom`.
</Callout>

## What trusting the front fixes, and what it does not [#what-trusting-the-front-fixes-and-what-it-does-not]

Without a trusted set, fmx's HTTP to HTTPS redirect keys on its own connection scheme. Behind a Flexible-style edge that connection is always plain HTTP, so every request answers 301 and the browser reports a redirect loop.

Trusting the front fixes the redirect, and it also fixes the request-scoped things that depend on gunicorn believing the forwarded scheme: the post-login redirect, the session cookie's Secure flag, and the endpoints OAuth advertises.

<Callout type="warn" title="The origin still needs its own certificate">
The front holds the public certificate, but Frappe records its own address as `https://<domain>`, and fmx points that domain at its own listener inside the bench containers. Every server-side self-call the bench makes to itself (PDF rendering, OAuth callbacks, `get_url` fetches) still asks fmx's own listener for TLS, and with no fmx-side certificate those calls fail while visitors see nothing wrong.

`fmx ssl add BENCH/DOMAIN --dev` gives the domain a locally-trusted certificate for exactly this: self-calls never leave the host, so they never needed a publicly-trusted one. See [Issuing a local development certificate](/tasks/issue-a-local-development-certificate).

The domain usually already holds a Let's Encrypt certificate from before it moved behind the front, and `fmx ssl add` refuses a different type onto an existing one: remove it first with `fmx ssl remove BENCH/DOMAIN`, then add `--dev`. The gap is harmless here, because visitors reach the front's certificate the whole time; only the bench's own self-calls are affected while the dev certificate is missing.
</Callout>

<Callout type="warn" title="A forged header still reaches gunicorn directly">
Trusting the front makes fmx's own redirect unforgeable, but the proxy still relays whatever `X-Forwarded-Proto` a request carries on to gunicorn, and fmx cannot rewrite that header itself: a location that overrides one `proxy_set_header` replaces the base image's whole inherited set rather than adding to it, and re-declaring that set by hand is a fork that drifts on every image update.

The trust is safe for traffic that actually came through the front, since fmx only believes the header from a trusted peer, but a request that reaches fmx directly still carries whatever scheme it claims, and gunicorn believes it.

Closing that path is the operator's job: `fmx services ports --bind 127.0.0.1` makes the front the only address that can reach fmx, or put fmx behind a firewall rule to the same effect.
</Callout>

fmx checks where the domain resolves when you run `fmx ssl add`. A domain inside Cloudflare's published ranges with no trusted proxies configured gets a hint that `fmx services trusted-proxies set --cdn cloudflare` may be wanted. It is advisory: nothing blocks, and when DNS cannot answer within a few seconds fmx says nothing rather than guessing.

Real client IPs are the other half of sitting behind an edge, and the same command supplies them: logs, `fmx auth enable --allow-ip` and frappe's rate limiting all see the visitor rather than the edge once it is set.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| `ERR_TOO_MANY_REDIRECTS` behind Cloudflare | The domain is proxied (orange-clouded) but the host has no trusted proxies configured, so fmx's redirect keys on a connection scheme that is always http | `fmx services trusted-proxies set --cdn cloudflare` |
| HTTP-01 issuance refused after moving ports | `fmx services ports` moved the proxy off port 80 | See [port 80 closed](/tasks/issue-certificate-when-port-80-is-closed) for `--challenge dns01`, `--dev`, `--custom` |
| Self-calls (PDF rendering, OAuth, `get_url`) fail behind the front | The bench has no certificate of its own for its internal listener | `fmx ssl add BENCH/DOMAIN --dev` |
| `--trust 127.0.0.1` does nothing for a local front | fmx's proxy runs in a container and never sees the front's connection as loopback | Use `--local` instead |