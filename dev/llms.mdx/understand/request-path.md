# The request path (/understand/request-path)

Every request crosses the same two nginx hops before it reaches a web process, and each hop changes something the next one depends on.

```
client (or CDN edge)
  -> nginx-proxy               the only fmx container that publishes host ports; TLS terminates here
  -> bench nginx               reachable only from the shared frontend network
  -> gunicorn / bench serve    or socketio for /socket.io
```

## What each hop is responsible for [#what-each-hop-is-responsible-for]

**The global proxy** picks a bench by matching the `Host:` header against the domains its nginx advertises. Before it proxies anywhere, it applies whatever per-domain rules are configured for that hostname, in a fixed order: upstream retry, then the upload limit, then a maintenance page, then HSTS, then the HTTP-to-HTTPS redirect. That order is why, for example, a maintenance page always wins over a plain redirect for the same domain, never the reverse.

**The bench's own nginx** does more than forward: it serves the site's static files off disk directly rather than asking the web process for them, sends `/socket.io` to the socketio container instead, enforces HTTP basic auth once that's turned on, and answers certificate-renewal challenges itself without Frappe ever seeing them. It renders one server block per site the bench serves, so one site's auth or admin-tools routing can never leak onto a neighbouring site's hostname on the same bench. See [Bench, site, domain](/understand#bench-site-domain).

**The web process** is the only hop where [runtime](/understand/runtimes) and [environment](/understand/environments) actually show up: which binary runs, and where it looks for built assets.

## Why a missing asset behaves differently in dev and prod [#assets-fallthrough]

Bench nginx falls back to asking the web process for a static file it can't find on disk. That fallback only ever recovers the file in `dev`: Frappe's dev server wraps itself with static-file handling, while the prod process is the bare application with nothing to fall back to.

So a missing bundle means two different things depending on runtime: on `mount` it means the workspace hasn't built its assets yet, and rebuilding fixes it immediately; on `image` the built assets live inside the image itself, so a missing bundle needs a new bake, not a rebuild in place. Either way, in prod a miss is a hard 404, never a slow recovery.

## The frontend network is the only way in [#frontend-network]

A bench's own nginx never publishes a host port; the only route to it is a network shared with the global proxy and nothing else outside fmx. That single entry point is what makes two other things safe to do: trusting a whole subnet's worth of addresses as "this really did come through the proxy", and mapping each bench's own domain, from inside its own containers, back to the proxy rather than to itself. An outbound call a bench makes to its own site therefore travels the same path an external visitor's request would, seeing the same TLS and the same nginx rules, instead of silently skipping them.

## Restoring the visitor's IP [#real-ip]

Because every request reaches bench nginx from the proxy's own frontend-network address, the connection's own address there would otherwise be the proxy for every visitor, and Frappe's per-IP rate limiting and activity log would see one address for everyone. Bench nginx is told to trust addresses from the frontend network specifically, and nothing wider, because that network being the only route in is exactly what makes trusting it safe.

The global proxy needs the same treatment only once something else sits in front of it, a CDN or a load balancer: without being told which ranges to trust, a CDN's own edge address is what the proxy calls the client, and that's what it forwards on to every bench behind it. See [Running fmx behind a proxy or CDN](/tasks/run-fmx-behind-a-proxy-or-cdn) for turning that trust on.

## HTTPS and the client's address [#https-and-the-clients-address]

TLS terminates at the global proxy; everything behind it, bench nginx and the web process both, speaks plain HTTP. Two facts get lost at that boundary, and fmx restores both rather than letting the bench guess.

**The real client IP**, restored the way described above.

**Whether the original request was HTTPS.** Frappe decides every absolute URL it builds, email links, redirects, OAuth callbacks, from one header, not from the connection it's actually serving. fmx's own HTTP-to-HTTPS redirect **does not** trust that header by its mere presence: it only believes a forwarded scheme from a peer explicitly marked as trusted, and falls back to the scheme of the connection it actually received for everyone else. That's what makes the redirect unforgeable: a request claiming HTTPS over a plain connection, from an address nobody vouched for, cannot skip it.

<Callout type="warn" title="Trusting a forwarded header is an all-or-nothing switch">
Gunicorn itself doesn't get the narrow version of this trust. Once anything is marked as a trusted forwarder at all, Gunicorn trusts whatever scheme header arrives, including on a request that reaches fmx directly, bypassing whatever sits in front of it. Closing that gap means making the bench genuinely unreachable except through the front, not something fmx can apply on your behalf.
</Callout>

Setting a site's own canonical hostname explicitly overrides both of these mechanisms, which is why fmx only ever writes that setting for a site's own certified domain, never for an alias.

## Why a CDN that terminates TLS doesn't loop [#why-a-cdn-doesnt-loop]

Left to its defaults, the global proxy would redirect any plain HTTP request to HTTPS. Behind a CDN that already terminated TLS and forwards plain HTTP to fmx, that default redirect is exactly what produces a redirect loop: the edge sends HTTP, the origin bounces it to HTTPS, the CDN follows the redirect and sends HTTP again. fmx disables that automatic redirect on every bench's nginx and leaves the HTTPS decision to whichever edge is actually terminating TLS, raising its own redirect only for the domains that explicitly asked for one.

## See also [#see-also]

- [How the pieces fit together](/understand/architecture): the full container diagram this page zooms into
- [Web serving and concurrency](/understand/web-serving): what runs behind the web-process hop
- [Running fmx behind a proxy or CDN](/tasks/run-fmx-behind-a-proxy-or-cdn) and [every network and volume](/lookup/docker): the exact commands and membership tables