# Auth and SSL (/lookup/configuration/security)

Continuing `~/frappe/benches/<benchname>/bench_config.toml`: the `[auth]` table that guards a bench's web and admin-tools surfaces, and the `[[ssl.certificates]]` / `[ssl.dns_providers]` tables behind `fmx ssl`.

### `[auth]` [#auth]

<PropertyMeta defaultValue="both surfaces open, admin tools included" fileKey="`[auth]`" />

HTTP basic auth for the bench's two nginx surfaces: `web` (frappe and socketio, every path bar the admin tools) and `tools` (`/adminer/` and `/mailpit/`).

The two surfaces have separate credentials: `tools_user`/`tools_password` guard the admin tools, falling back to `user`/`password` when unset, which is what every bench does until you set tools credentials explicitly. The bench nginx enforces both surfaces.

This table is what every site of the bench follows. A single site can override the web half with a `[sites."<name>".auth]` table of its own, described below.

| Key | Default | Meaning |
|---|---|---|
| `user` | generated | basic auth username for the web surface, and the tools surface's fallback; a first `fmx auth enable` with no `--user` mints a random 12-character name |
| `password` | generated | basic auth password for the web surface, and the tools surface's fallback; minted on first enable |
| `web` | `false` | prompt on the frappe and socketio surface |
| `tools` | `false` | prompt on the admin tools paths |
| `tools_user` | falls back to `user` | basic auth username for the admin tools only |
| `tools_password` | falls back to `password` | basic auth password for the admin tools only |
| `allow_ips` | `[]` | addresses or CIDRs that skip the prompt |
| `allow_paths` | `[]` | path prefixes served without a prompt, web surface only |

#### Separate credentials for the admin tools [#auth-tools-credentials]

`tools_user` and `tools_password` exist so the admin tools can carry their own login, distinct from the one that guards frappe and socketio. Neither is required: leave them unset and the tools surface uses `user`/`password`, which is what every bench did before these two fields existed.

Set only `tools_password` to keep the same username on both surfaces with a different password, or set both for a fully separate tools login.

<Callout type="info">
Protection is something `fmx auth` records, never something a model default claimed for you.

The old `true` meant every bench's config stated its admin tools were guarded whether or not anyone had asked, which then needed something to mint a password later just to keep that claim true.

Nothing mints one while rendering nginx config any more: `fmx auth enable BENCH --tools` is the only thing that creates a tools password now, in its own run, and `fmx tools enable` warns when it has routed a surface that call has not protected.
</Callout>

```toml
[auth]
user = "admin"
password = "secret123"
web = true
tools = true
allow_ips = ["203.0.113.0/24"]
allow_paths = ["/api/method/payment_webhook"]

# optional: a separate login for the admin tools, instead of reusing user/password above
tools_user = "ops"
tools_password = "tools-secret"
```

**Change via:** `fmx auth enable BENCH --web --tools` turns both surfaces on with one shared credential. Name a surface to give it its own: `fmx auth enable BENCH --tools --user ops --password -` sets `tools_user`/`tools_password` without touching the web surface's `user`/`password`. `fmx auth status BENCH` reports the current state.

#### Per-site auth [#site-auth]

`[sites."<name>".auth]` gives one site its own prompt and its own credentials, and leaves the bench's other sites serving exactly as before.

It carries the same keys as `[auth]` except `tools`, `tools_user` and `tools_password`, which are bench-wide: there is one Adminer and one Mailpit per bench and both answer on every hostname it serves, so protecting them for one site would leave the same tools reachable unprotected on its neighbours.

A site with no `auth` table of its own follows the bench's.

```toml
[auth]
web = true
password = "bench-secret"

[sites."b.example.com".auth]
web = true
user = "customer"
password = "site-secret"
```

**Change via:** `fmx auth enable BENCH/SITE --web`; `fmx auth status BENCH/SITE` reports whether that site has its own auth or inherits the bench's.

On disk each site's directives land in `configs/nginx/conf/custom/<site>/auth.conf`, which the bench nginx includes from that site's server block only. Basic auth is a server-context directive, so this is what makes a per-site prompt possible at all.

A bench whose nginx conf predates per-site server blocks cannot serve this: the conf is rendered once at the nginx container's first boot, so it reflects whatever image created the bench.

`fmx auth enable BENCH/SITE` is refused there rather than recording an override nginx would never read, and a `[sites."<name>".auth]` table already on disk is reported as not enforced while the whole bench follows `[auth]`.

Update the bench's nginx image, then `fmx restart BENCH --nginx --recreate`.

#### Per-site admin tools [#site-admin-tools]

`[sites."<name>".serve_admin_tools]` decides whether `/adminer/` and `/mailpit/` are routed from that site's hostnames. Absent means the site follows the bench's top-level `admin_tools`.

This is routing only. There is one Adminer and one Mailpit container per bench and the bench-level `admin_tools` is what starts and stops them, so it acts as a floor: nothing is routed while the containers are off.

```toml
admin_tools = true

[sites."b.example.com"]
serve_admin_tools = false
```

**Change via:** `fmx tools disable BENCH/SITE`. The same command without a site part addresses the bench and starts or stops the containers instead.

A site with no route carries no `location ^~ /adminer/` in its server block at all, so the request falls through to Frappe. That is a reduction rather than a second lock: every hostname reaches the same container pair, so a per-site password would be a bypass, which is why `fmx auth` refuses a site part for `--tools`.

<Callout type="warn" title="Stored in plaintext">
The password is stored unencrypted in the TOML file, and basic auth sends it base64-encoded on every request. Restrict file permissions and only enable a surface on a bench with TLS:

```bash
chmod 600 ~/frappe/benches/<benchname>/bench_config.toml
```
</Callout>

---

### SSL certificates [#ssl-certificates]

<PropertyMeta defaultValue="(none)" type="`array of tables`" fileKey="`[[ssl.certificates]]`" />

List of SSL certificates for the primary domain and aliases. Each domain gets an individual certificate entry under the `[ssl]` table.

```toml
[[ssl.certificates]]
domain = "mybench.com"
ssl_type = "letsencrypt"
challenge_type = "http01"
acme_client = "acme.sh"

[[ssl.certificates]]
domain = "www.mybench.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"
acme_client = "acme.sh"

[[ssl.certificates]]
domain = "internal.mybench.com"
ssl_type = "custom"
```

**Certificate fields:**

- `domain`: hostname this certificate covers
- `ssl_type`: `"letsencrypt"`, `"dev"` for a certificate from fmx's local CA (`fmx ssl add --dev`), or `"custom"` for an operator-supplied certificate imported by `fmx ssl add --custom`. `"disable"` is accepted on read and means no certificate; fmx never writes such an entry, it drops the domain from the array instead
- `challenge_type`: `"http01"` or `"dns01"`, Let's Encrypt only. Absent, it defaults to `"http01"`
- `acme_client`: always `"acme.sh"`, Let's Encrypt entries only
- `dns_provider`: label of the [`[ssl.dns_providers]`](#dns-providers) entry that authenticates this domain's DNS-01 challenge, written by `fmx ssl add --dns-provider`. Absent means the label `cloudflare`. A label that exists at neither scope is an error, not a fallback
- `delegation_cname`: delegated zone for `_acme-challenge`, written by `fmx ssl add --cname`
- `hsts`: the `Strict-Transport-Security` header value the global proxy sends for every domain the bench serves, or `"off"` (the default), which sends no such header at all. Any other value is sent verbatim on every HTTPS response for the domain, error responses included.

  fmx applies it where TLS actually terminates: a marked `# fm:hsts` block in the proxy's `vhost.d/<domain>` file, which also strips the header the bench's own nginx image hardcodes, so `"off"` genuinely means absent.

  The block is written on `fmx start`, at bench creation and on site add, so an existing bench picks up a change on its next start, with no image rebuild. There is no flag for it; set it here. Only the primary domain's certificate is consulted.

- `enabled`: `true` by default. `false` leaves the entry in the file but makes issuance and renewal a no-op for that domain. No flag writes it

<Callout type="info">
Until v1.0.0 every bench sent `Strict-Transport-Security: max-age=63072000; includeSubDomains; preload` on HTTPS responses regardless of this setting, because the bench nginx image hardcoded it and nothing stripped it at the proxy. A browser that visited an fmx-served site over HTTPS in that era cached a two-year HTTPS-only pin for the domain and its subdomains.

The fix stops new pins; it cannot retract one already issued: those visitors keep being forced to HTTPS until the pin expires or is cleared per browser (`chrome://net-internals/#hsts` in Chrome and Edge, "Forget About This Site" in Firefox).
</Callout>

A `custom` entry records only the domain, the type and the shared flags above: the imported bytes live under `~/frappe/services/nginx-proxy/ssl/custom/<domain>/`, and fmx keeps no record of the original `--cert`/`--key`/`--ca` paths.

`fmx ssl renew` never renews one, because fmx does not rotate a certificate it did not issue; re-run `fmx ssl add BENCH/DOMAIN --custom` with the replacement files instead. [Install a certificate you already hold](/tasks/install-a-certificate-you-already-hold) covers the import and its validation.

That is the whole entry, and an unrecognised key in one is an error. A certificate never holds a credential: DNS-01 credentials are resolved from [`[ssl.dns_providers]`](#dns-providers) at issuance and again at every renewal.

Earlier releases copied the global token onto every certificate, which put a secret in this world readable file and kept it working after `fmx ssl dns-config cloudflare --remove` had reported success; the 1.0.0 migration moves any such copy into `[ssl.dns_providers]` and deletes it from the certificate.

**Managed by:** `fmx ssl add`, `fmx ssl remove`, `fmx ssl renew`, `fmx ssl list`

**See also:** [Issue an HTTPS certificate](/tasks/issue-https-certificate), [`fmx ssl` commands](/lookup/commands/ssl)

---

### An unfinished SSL add/remove: `[ssl.pending]` [#ssl-pending]

<PropertyMeta defaultValue="(none)" type="`table of tables`" fileKey="`[ssl.pending.<domain>]`" />

`fmx ssl add` and `fmx ssl remove` record a `[ssl.pending."<domain>"]` marker before doing anything irreversible (before acme.sh issues a certificate, or before an existing one's symlinks are unlinked), and clear it in the same save that records the operation's own outcome.

A marker that survives means a kill or crash left that domain mid-operation. An unfinished `add` may already have a live certificate with no `[[ssl.certificates]]` entry, so `fmx ssl renew` does not know it exists and it silently expires unrenewed. An unfinished `remove` may already have deleted the files without telling the proxy, so its next reload can fail.

| Key | Default | Meaning |
|---|---|---|
| `domain` | required | the domain this add/remove is acting on |
| `action` | required | `"add"` or `"remove"` |
| `ssl_type` | `""` | the certificate type being added or removed; empty for a `remove` record whose certificate is still in `[[ssl.certificates]]`, carried over when a `remove` instead undoes an abandoned `add` |
| `started_at` | required | ISO 8601 UTC timestamp this operation began recording |

```toml
[ssl.pending."shop.example.com"]
domain = "shop.example.com"
action = "add"
ssl_type = "letsencrypt"
started_at = "2026-07-28T10:31:05Z"
```

`fmx info` and `fmx ssl list` both show an `unfinished` row naming the domain and the action, and `fmx ssl renew` names the stuck domain and reports the bench as failed (exit 1) instead of silently skipping it, while the bench's other, recorded certificates still renew.

**The way out:** `fmx ssl add BENCH/DOMAIN` finishes an unfinished add; `fmx ssl remove BENCH/DOMAIN` either finishes an unfinished remove or undoes an unfinished add, using the recorded `ssl_type` to find the right certificate files when no `[[ssl.certificates]]` entry exists yet to read it from.

---

### DNS providers [#dns-providers]

<PropertyMeta defaultValue="(none)" type="`table of tables`" fileKey="`[ssl.dns_providers.<label>]`" />

Named DNS-01 credential sets. The table key is a **label** you choose, not a provider name, so one bench can hold certificates authenticated against different Cloudflare accounts, or against different least-privilege tokens for the same account. The global `~/frappe/fm_config.toml` accepts the same key, so a labelled set can be shared by every bench or confined to one.

Each entry accepts:

- `provider`: which DNS API drives the challenge. `"cloudflare"` is the default and, today, the only accepted value. The field exists because the table key is a label rather than a provider name
- `api_token`: scoped Cloudflare API token, the recommended credential
- `api_key`: legacy Cloudflare Global API Key. It grants full account access and cannot be scoped or revoked in isolation, so prefer `api_token`. Requires `email`
- `email`: Cloudflare account email. Required with `api_key`, unused with `api_token`

<Callout type="idea" title="Required scoped permissions">
An API token needs:

- **Zone → DNS → Edit** for the target zones
- **Zone → Zone → Read** for all zones

Create at: [Cloudflare Dashboard → My Profile → API Tokens](https://dash.cloudflare.com/profile/api-tokens)
</Callout>

Two accounts on one bench:

```toml
[ssl.dns_providers.cloudflare]
api_token = "token-for-the-main-account"

[ssl.dns_providers.client-zones]
api_token = "token-for-the-client-account"

[[ssl.certificates]]
domain = "mybench.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"

[[ssl.certificates]]
domain = "client.example.com"
ssl_type = "letsencrypt"
challenge_type = "dns01"
dns_provider = "client-zones"
```

`mybench.com` names no label, so it authenticates with the entry labelled `cloudflare`. `client.example.com` names `client-zones` and authenticates against that account instead.

**How a certificate's credentials are resolved:**

| Certificate | Lookup order | Nothing matched |
|---|---|---|
| `dns_provider = "<label>"` | that label in the bench table, then that label in the global table | error naming the missing label and listing the labels that do exist |
| no `dns_provider` | the label `cloudflare` in the bench table, then in the global table | error: no DNS-01 credentials configured |

There is no third tier. A machine set up before 1.0.0 kept its default Cloudflare credential in a table of its own in `~/frappe/fm_config.toml`, consulted after the labels; the 1.0.0 migration moves that credential to the `cloudflare` label here, after which it is an ordinary labelled set a certificate can also name explicitly. See the [migration history](/lookup/migration-history#inventory).

A named label is never quietly substituted. If a certificate sets `dns_provider = "client-zones"` and no `client-zones` entry exists at either scope, issuance and renewal fail. Falling back would authenticate against whichever account happened to be configured and report success, which is the one outcome worth failing over.

**Set via:** `fmx ssl dns-config cloudflare BENCH --name client-zones --api-token TOKEN`, or the same command without `BENCH` to store the label globally. Drop `--name` to write the `cloudflare` label instead. The [command reference](/lookup/commands/ssl#fmx-ssl-dns-config-cloudflare) has the full scope matrix.

**See also:** [`ssl.dns_providers` in the global file](/lookup/configuration/global#global-dns-providers), [Issue an HTTPS certificate](/tasks/issue-https-certificate)