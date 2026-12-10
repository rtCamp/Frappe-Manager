# Issuing a certificate (/tasks/issue-https-certificate)

Issue a Let's Encrypt certificate for a bench and serve that domain over HTTPS:

```bash
fmx ssl add mybench/example.com --test-ca   # rehearse against the staging CA
fmx ssl add mybench/example.com             # then issue for real
```

A successful rehearsal ends with `Certificate generated successfully (staging)`, followed by the lines naming the steps it skipped: symlinks, the redirect config, the nginx restart, the config save. The real run performs them.

Then check it:

```bash
fmx ssl list mybench
curl -I https://example.com
```

A `200` over HTTPS means DNS, the proxy, the certificate and the bench all line up. `fmx ssl list` also shows configured domains with no certificate yet, which is the fastest way to spot an alias you forgot. `fmx ssl add mybench/all` secures every domain the bench serves in one pass.

<Callout type="warn" title="Nothing renews on its own">
fmx installs no cron job, timer or daemon, so a certificate issued today expires in ninety days unless something runs `fmx ssl renew`. Set the renewal up the same day you issue your first one: [Keeping certificates renewed](/tasks/keep-certificates-renewed#renewals) has the crontab entry and the `PATH` trap that makes a silent nightly failure.
</Callout>

## Before you start [#before-you-start]

**Both challenge types:** the domain must already be configured on the bench. `fmx ssl add` only accepts the bench's own name or one of its alias domains, and refuses anything else. Add an alias first:

```bash
fmx domain add mybench example.com
```

See [Pointing a domain at a bench](/tasks/point-a-domain-at-a-bench) for adding the alias in the first place.

`fmx ssl add` takes a `BENCH/DOMAIN` address. `BENCH/all` issues one certificate per domain the bench serves; a bare `all` is refused, because issuing for every domain of every bench in one command can cross Let's Encrypt's rate limit before you notice.

### HTTP-01 checklist [#http-01-checklist]

- The domain's A record points to this server's public IP
- Ports 80 and 443 are open in your firewall and security group
- No other process owns port 80 on the host

<Callout type="info" title="A moved HTTP port refuses HTTP-01 outright">
Let's Encrypt's CA dials port 80 directly, so if the proxy's own HTTP port has moved off 80 (`fmx services ports`), `fmx ssl add` refuses before it starts, naming `--challenge dns01`, `--dev`, or `--custom` as the alternatives. Port 80 moves when a host sits behind [another front](/tasks/run-fmx-behind-a-proxy-or-cdn).
</Callout>

No port 80 at all, or need a wildcard? See [Issuing a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed).

<Callout type="info" title="HTTP-01 and a password prompt coexist; maintenance mode does not">
`fmx auth` puts an HTTP basic auth prompt in front of a bench, but the bench nginx serves `/.well-known/acme-challenge/` with `auth_basic off`, so issuance and renewal are never blocked by it.

`fmx maintenance` is different: it exempts nothing by default, so if a renewal falls due while the maintenance page is up, allow the path explicitly with `fmx maintenance enable <bench> --allow-path '/.well-known/acme-challenge/*'`.
</Callout>

---

## If it does not work the first time [#if-it-does-not-work-the-first-time]

| Symptom | Cause | Fix |
|---|---|---|
| `Domain 'example.com' is not configured for bench 'mybench'` | The domain is neither the bench name nor an alias | `fmx domain add mybench example.com`, then retry |
| The domain already holds a certificate | A second `fmx ssl add` is refused, except `--custom` replacing another `--custom` in place | `fmx ssl remove BENCH/DOMAIN` first; the domain serves plain HTTP for the gap between the two commands |
| `fmx ssl add` refuses before it starts, naming `--challenge dns01`, `--dev` or `--custom` | The CA dials port 80 directly, and `fmx services ports` has moved the proxy off it | Use one of the named alternatives; see [port 80 closed](/tasks/issue-certificate-when-port-80-is-closed) |
| Connection refused on port 80 | Firewall or security group | Open port 80 to the internet |
| Connect timeout | The A record points elsewhere | Correct the A record and wait for the TTL to expire |
| Let's Encrypt gets an unexpected response from `/.well-known/acme-challenge/` | Another web server is answering port 80 | Stop or move it; only fmx's nginx-proxy should own port 80 |
| Rate limit refusal | More than 5 certificates for the same name set this week | Wait, and use `--test-ca` while experimenting |
| `NET::ERR_CERT_COMMON_NAME_INVALID` in the browser | The name you visited is not in the certificate | `fmx ssl list mybench` to see which domains are covered; a wildcard does not cover the apex |
| A password prompt is in front of the bench | `fmx auth` is on, but the bench nginx serves `/.well-known/acme-challenge/` with `auth_basic off`, so that is never the cause | If `fmx maintenance` is also on, add `--allow-path '/.well-known/acme-challenge/*'` |

<Callout type="warn" title="Rehearse first">
`--test-ca` issues against the Let's Encrypt **staging** CA and keeps nothing: no certificate is installed, no symlink or `vhostd` redirect is written, and nginx is not restarted. It does still reach the staging endpoint and register an account there, so it is a network operation, not an offline check.

Use it to burn mistakes on staging instead of your [production rate limit](https://letsencrypt.org/docs/rate-limits/) (50 certificates per registered domain per week, 5 per identical set of names per week).
</Callout>

## Challenge types [#challenge-types]

| | HTTP-01 | DNS-01 |
|---|---|---|
| **How it works** | Let's Encrypt fetches a validation file from `http://yourdomain/.well-known/acme-challenge/` | acme.sh adds a TXT record to your Cloudflare zone, then removes it |
| **Port 80 required** | Yes | No |
| **Wildcard certs** | No | Yes |
| **Best for** | Public domains with open ports | Firewalled servers, wildcard domains, internal infrastructure |

Neither applies to local development: `--dev` issues a locally-trusted certificate from fmx's own CA, with no internet, public DNS, or open port. See [Issuing a local development certificate](/tasks/issue-a-local-development-certificate).

---

## What `fmx ssl add` does [#what-fmx-ssl-add-does]

With no mode flag, `fmx ssl add` issues from Let's Encrypt:

1. Installs acme.sh on first use into `~/frappe/services/nginx-proxy/ssl/acmesh/.acme.sh/`.

2. Runs the ACME challenge against Let's Encrypt. For HTTP-01, acme.sh drops the validation file into the bench's nginx webroot, which is served at `/.well-known/acme-challenge/`. For DNS-01, acme.sh creates and then removes a `_acme-challenge` TXT record through the Cloudflare API.

3. Copies the issued certificate to `~/frappe/services/nginx-proxy/ssl/acmesh/<domain>/` and symlinks it into the proxy's `certs/` directory, where nginx-proxy reads it.

4. Writes a `vhostd/<domain>` snippet that redirects HTTP to HTTPS, then restarts nginx-proxy.

5. Records the certificate in the bench's `bench_config.toml`, and updates the site's `host_name` the same way in every mode.

6. Rewrites the bench's compose files to match, and prints `Run 'fmx start BENCH'`: only the services whose definition changed are recreated, so jobs already running are undisturbed until then. This happens on every successful add or remove, not only `--dev`/`--custom`.

When the domain is the site's own name, issuing also sets that site's `host_name` to `https://<domain>`. A certificate for an alias leaves `host_name` alone: a site's name is its canonical domain, and an alias is an alternate for it. Frappe builds emails, password resets and links from `host_name`, so writing the alias there would silently rename the site.

`fmx ssl remove` applies the same rule in reverse. Either direction, a write that fails is a warning naming the `bench set-config host_name` command to run by hand, not silence: the certificate change itself still succeeded.

`--dev` and `--custom` replace the first three steps with a locally-signed or imported certificate instead of an ACME issuance. The symlink, redirect, restart and config steps are identical in every mode. See [Issuing a local development certificate](/tasks/issue-a-local-development-certificate) and [Installing a certificate you already hold](/tasks/install-a-certificate-you-already-hold).

## Go further [#go-further]

<Cards>
<Card title="Issuing a certificate when port 80 is closed" href="/tasks/issue-certificate-when-port-80-is-closed">
DNS-01 through Cloudflare, wildcard domains, and delegating the challenge record when your zone lives elsewhere.
</Card>

<Card title="Installing a certificate you already hold" href="/tasks/install-a-certificate-you-already-hold">
Importing a certificate you already hold, and trusting a private CA for the bench's own self-calls.
</Card>

<Card title="Securing a domain for a container that isn't a bench" href="/tasks/secure-a-domain-for-a-non-bench-container">
Standalone mode: terminate TLS for an external Docker project through fmx's own proxy.
</Card>

<Card title="Keeping certificates renewed" href="/tasks/keep-certificates-renewed">
The renewal cron, and what to check when a renewal fails.
</Card>
</Cards>