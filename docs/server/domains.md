# Domains and remote access

How requests reach a bench, how to serve it on more than one domain, and how to expose a local bench to the internet.

## How routing works

Every bench registers its domains with the shared **nginx-proxy** (one per machine, listening on ports 80/443). The proxy routes each request by its `Host:` header: no per-bench ports, no manual proxy config. See [Architecture](../reference/architecture/index.md) for the full topology.

`*.localhost` names resolve to `127.0.0.1` automatically on modern systems, so a bench named `mybench.localhost` works in the browser with zero DNS setup.

```bash
fmx create mybench            # http://mybench.localhost just works
fmx create shop.example.com   # any domain works; DNS is your job (see below)
```

A domain with no certificate is served over plain HTTP only. Once it has one, fmx writes a per-domain redirect that turns a plain-HTTP request into a 301 to HTTPS, except for internal `/api/method/frappe.realtime.*` calls, which stay on HTTP because Node's `fetch` drops the `Cookie` header across a protocol redirect.

## Alias domains

A bench can serve additional domains alongside its primary name:

```bash
# at create time
fmx create mybench --alias-domains www.example.com,api.example.com

# on an existing bench
fmx domain add mybench shop.example.com
fmx domain remove mybench/shop.example.com
fmx domain list mybench
```

- Aliases are registered with the proxy and land on the same site.
- `fmx domain list mybench` prints every site's primary domain and its aliases, one per line.
- A wildcard alias (`*.example.com`) is accepted. Pair it with a wildcard certificate: see [Wildcard certificates](https/ssl-dns.md#4-wildcard-certificates).
- `fmx domain add` and `fmx domain remove` both refuse on a stopped bench; run `fmx start BENCH` first.
- The two commands take opposite halves of an address on purpose. `fmx domain add BENCH/SITE DOMAIN...` takes the site the aliases are joining, because the domain does not exist yet to be named on its own; an alias belongs to one site, so `all` is refused. `fmx domain remove BENCH/DOMAIN` takes the domain itself and looks up which site serves it.
- fmx checks that no other bench on the machine already claims the domain. `--allow-domain-conflicts` skips that check for one command; turning off [`[validation].enforce_domain_uniqueness`](../reference/configuration/global.md#validation-enforce-domain-uniqueness) in `fm_config.toml` skips it host-wide without needing the flag.
- An accepted conflict is not cosmetic: both benches answer for the hostname, and the proxy alternates between them, so which site a visitor reaches is not predictable.
- Certificates are per-domain, so an alias needs its own: see [HTTPS certificates](https/ssl.md). `fmx domain remove` refuses to drop an alias that still holds a Let's Encrypt or custom certificate (both cost real work to re-create) until you run `fmx ssl remove BENCH/DOMAIN` first; a dev certificate is removed along with the alias automatically.
- Removing an alias also drops its proxy settings for upload limit, HSTS and redirect, so a hostname reused by a different bench later starts clean.
- Aliases are stored as [`alias_domains`](../reference/configuration/bench-basics.md#alias-domains) in `bench_config.toml`.

## Making a domain resolve

| Where the bench runs | What you need |
|---|---|
| your machine, `*.localhost` name | nothing, resolves automatically |
| your machine, real domain name | an `/etc/hosts` entry: `127.0.0.1 shop.example.com` |
| a server | real DNS: point an `A`/`AAAA` (or `CNAME`) record at the server, then `fmx ssl add` for HTTPS |

## Exposing a local bench to the internet

For webhooks, mobile testing, or an OAuth provider that will not accept `http://mybench.localhost` as a redirect URI, tunnel the bench through ngrok:

```bash
fmx ngrok mybench --auth-token YOUR_TOKEN --save-token   # first run: save the token
fmx ngrok mybench                                        # later runs reuse it
```

The token can also come from `NGROK_AUTHTOKEN` or fmx's config, and `fmx ngrok` asks whether to save a new one when neither `--save-token` nor `--no-save-token` is passed.

The tunnel lives only while the command runs, and without a paid ngrok plan the URL changes on every run.

Anything registered with a third party, a Google OAuth redirect URI, a webhook endpoint, has to be updated each time.

Treat it as a development convenience, not a deployment mechanism: to serve a bench publicly, use a server with real DNS and the [Hosting guide](hosting.md) or the [Deployment guide](../deploy/index.md).
