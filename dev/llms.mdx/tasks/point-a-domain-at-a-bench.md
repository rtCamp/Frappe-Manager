# Pointing a domain at a bench (/tasks/point-a-domain-at-a-bench)

Point DNS at the server, then create or name the bench with that domain:

```bash
fmx create shop.example.com   # any domain works; DNS is your job
```

Check it resolves and routes:

```bash
curl -I http://shop.example.com
```

A response from the bench (not a connection error or someone else's site) means DNS and the proxy both line up. Add HTTPS next: see [Issuing a certificate](/tasks/issue-https-certificate).

## Before you start [#before-you-start]

| Where the bench runs | What you need |
|---|---|
| your machine, `*.localhost` name | nothing, resolves automatically |
| your machine, real domain name | an `/etc/hosts` entry: `127.0.0.1 shop.example.com` |
| a server | real DNS: point an `A`/`AAAA` (or `CNAME`) record at the server |

`*.localhost` names resolve to `127.0.0.1` automatically on modern systems, so a bench named `mybench.localhost` works in the browser with zero DNS setup; `fmx create mybench` is enough.

Every bench registers its domains with the shared **nginx-proxy** (one per machine, listening on ports 80/443). The proxy routes each request by its `Host:` header: no per-bench ports, no manual proxy config.

A domain with no certificate is served over plain HTTP only. Once it has one, fmx writes a per-domain redirect that turns a plain-HTTP request into a 301 to HTTPS, except for internal `/api/method/frappe.realtime.*` calls, which stay on HTTP because Node's `fetch` drops the `Cookie` header across a protocol redirect.

## Alias domains [#alias-domains]

Serve the same bench under more than one name:

```bash
# at create time
fmx create shop/erp.localhost --alias-domains www.example.com,api.example.com

# on an existing bench
fmx domain add shop shop.example.com
fmx domain remove shop/shop.example.com
fmx domain list shop
```

`fmx domain list shop` prints every site's primary domain and its aliases, one per line. A wildcard alias (`*.example.com`) is accepted; pair it with a wildcard certificate, see [Issuing a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed#wildcard-certificates).

The two commands take opposite halves of an address on purpose. `fmx domain add BENCH/SITE DOMAIN...` takes the site the aliases are joining, because the domain does not exist yet to be named on its own; an alias belongs to one site, so `all` is refused. `fmx domain remove BENCH/DOMAIN` takes the domain itself and looks up which site serves it.

Certificates are per-domain, so an alias needs its own: see [Issuing a certificate](/tasks/issue-https-certificate). `fmx domain remove` refuses to drop an alias that still holds a Let's Encrypt or custom certificate (both cost real work to re-create) until you run `fmx ssl remove BENCH/DOMAIN` first; a dev certificate is removed along with the alias automatically. Removing an alias also drops its proxy settings for upload limit, HSTS and redirect, so a hostname reused by a different bench later starts clean.

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| `fmx domain add`/`fmx domain remove` refused | The bench is stopped | `fmx start BENCH` first |
| `fmx create`/`fmx domain add` refuses the domain | Another bench on this machine already claims it | Use a different domain, or pass `--allow-domain-conflicts` for one command, or turn off [`[validation].enforce_domain_uniqueness`](/lookup/configuration/global#validation-enforce-domain-uniqueness) host-wide |
| Two benches answer for the same hostname unpredictably | A domain conflict was allowed on purpose | This is not cosmetic: the proxy alternates between them, so remove the conflict rather than live with it |
| `fmx domain remove` refuses, citing a certificate | The alias still holds a Let's Encrypt or custom certificate | `fmx ssl remove BENCH/DOMAIN` first, then remove the alias |
| `fmx ssl list` flags a re-added alias `orphaned` with a stale expiry | The domain was removed and re-added while its old certificate stayed on disk | Check the date, then renew or remove it; see [Keeping certificates renewed](/tasks/keep-certificates-renewed#orphaned-certificates) |

Aliases are stored as [`alias_domains`](/lookup/configuration/bench-basics#alias-domains) in `bench_config.toml`. See [What is on the machine](/understand/request-path) for the full routing topology, and [Exposing a local bench temporarily](/tasks/expose-a-local-bench-temporarily) for a bench with no domain of its own yet.