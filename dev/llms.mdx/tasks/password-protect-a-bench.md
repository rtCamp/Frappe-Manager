# Password-protecting a bench (/tasks/password-protect-a-bench)

Put a basic auth prompt in front of a bench:

```bash
fmx auth enable mybench
```

fmx mints a random 12-character username and a random password the first time, and prints both. Check the result without writing anything:

```bash
fmx auth status mybench
```

A browser visiting the bench now gets a credential prompt before anything else loads.

```bash
# Protect the site only, leaving the admin tools as they are
fmx auth enable mybench --web

# Turn the site prompt off again; admin tools are untouched either way
fmx auth disable mybench --web
```

## Before you start [#before-you-start]

A bench has two independently protectable surfaces, both enforced by the bench nginx against one credential pair:

| Surface | Covers |
| --- | --- |
| `tools` | `/adminer/` and `/mailpit/` only. Off by default; `fmx tools enable` routes them without protecting them. |
| `web` | frappe and socketio, so every other path including `/api/*`. Off by default. The ACME challenge path opts out, so certificate renewal keeps working. |

`--web` and `--tools` select which surfaces a call acts on, and naming one says nothing about the other. Naming neither acts on both. Credentials and allow lists are kept when a surface goes off, so re-enabling asks for nothing.

<Callout type="warn" title="Protecting web needs HTTPS first">
Basic auth sends credentials base64-encoded on every request, not encrypted. Protecting `web` with no certificate on the bench is refused outright, because it would put those credentials in front of every path including `/api`. Add HTTPS first ([Issuing a certificate](/tasks/issue-https-certificate)), or pass `--insecure` to accept the risk. Protecting `tools` only warns and proceeds, since that is fmx's own default state; `--insecure` silences the warning.
</Callout>

## Setting your own credentials [#credentials]

Read the password from stdin instead of leaving it in shell history:

```bash
fmx auth enable mybench --user alice --password -
```

`--rotate` replaces the password with a fresh random one, which invalidates any browser session that cached the old one; it cannot be combined with `--password` on the same call.

`--tools` can carry a credential pair of its own instead of sharing the bench's: pass `--tools --user ... --password ...` without `--web` and fmx writes a tools-only pair, falling back to the shared one until you set it. Protecting one surface this way never re-credentials the other, so handing Adminer access to a DBA does not also hand them the site's password.

```bash
fmx auth enable mybench --tools --user dba --password -
```

## Protecting one site instead of the whole bench [#one-site-at-a-time]

On a bench serving several sites, one of them can have a prompt of its own instead of following the bench:

```bash
# This site's hostnames prompt, with credentials of its own. The bench's other sites are untouched.
fmx auth enable mybench/b.example.com --web

# Whether that site has its own auth or follows the bench
fmx auth status mybench/b.example.com
```

A site with no auth of its own follows the bench's, so `fmx auth enable mybench --web` still covers every site. Giving a site its own is a clean break: it stops following the bench, including the bench's password, and `fmx auth disable mybench/b.example.com --web` turns that one site's prompt off while its neighbours keep theirs.

`--tools` takes no site part: all the bench's hostnames share one Adminer and one Mailpit, so a per-site password there would be a bypass rather than a scope limit. fmx refuses rather than applying it bench-wide behind your back.

Per-site auth also needs two things in place already: a recorded entry for that site under `[sites]` in `bench_config.toml`, and an nginx conf with one server block per site. `fmx auth enable BENCH/SITE` refuses a site missing either; `fmx migrate` re-renders the conf, or `fmx restart BENCH --nginx --recreate`.

## Exempting specific callers [#exemptions]

Two allow lists let specific callers skip the prompt, and they are OR'd: a request matching either one is served without a challenge.

```bash
# Addresses or CIDRs, on whichever surfaces are protected
fmx auth enable mybench --web --allow-ip 203.0.113.4 --allow-ip 10.0.0.0/8

# Absolute path prefixes, web surface only
fmx auth enable mybench --web --allow-path /api/method/payment_webhook
```

Each flag **replaces** its stored list rather than appending, and omitting the flag leaves that list alone. `--clear-exemptions` empties both, and is applied before any `--allow-ip`/`--allow-path` in the same call. There is no path-level exemption for the admin tools: `/adminer/` and `/mailpit/` are all-or-nothing, so passing `--allow-path` when the resulting state does not protect `web` is an error, not a silent no-op.

<Callout type="warn" title="Allow lists behind a proxy">
`--allow-ip` matches the address nginx sees. Behind a CDN or load balancer that is the proxy, not your client, until the front is trusted. See [Running fmx behind a proxy or CDN](/tasks/run-fmx-behind-a-proxy-or-cdn).
</Callout>

---

## If it does not work the first time [#two-things-that-catch-people-out]

| Symptom | Cause | Fix |
|---|---|---|
| `fmx auth enable --tools` warns that there are no locations to gate | The bench's admin tools are disabled | `fmx tools enable mybench`; protection starts applying from then on |
| `fmx tools enable` warns that Adminer/Mailpit are unprotected | The bench's `[auth]` does not protect `tools` | Either is fine depending on intent; see [Browsing a site's database](/tasks/browsing-a-sites-database#password-protecting-it) for the warning and the fix |
| Protecting `web` is refused on an otherwise-HTTPS bench | The nginx conf predates the `Authorization`-header fix, so nginx would forward credentials it just checked and frappe would answer 401 to every authenticated request | `fmx migrate` re-renders the conf on a mount bench; an image bench needs `fmx bake` then `fmx switch`. The `tools` surface is unaffected either way |
| `fmx auth status --json` shows `web_enforced` false while `web` is recorded true | nginx cannot actually serve the protection, for example behind a conf that predates per-site server blocks | The non-JSON card prints a hint to fix it; re-render the conf as above |

See also: [Browsing a site's database](/tasks/browsing-a-sites-database) for Mailpit and Adminer themselves, [`[auth]`](/lookup/configuration/security#auth) for the config keys `fmx auth` writes.