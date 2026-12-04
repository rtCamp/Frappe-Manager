# Password-protecting a bench

`fmx auth` puts a basic auth prompt in front of a bench. A bench has two independently protectable surfaces, both enforced by the bench nginx against one credential pair:

| Surface | Covers |
| --- | --- |
| `tools` | `/adminer/` and `/mailpit/` only. Off by default; `fmx tools enable` routes them without protecting them. |
| `web` | frappe and socketio, so every other path including `/api/*`. Off by default. The ACME challenge path opts out, so certificate renewal keeps working. |

`fmx auth enable` turns a surface on, `fmx auth disable` turns it off, and `fmx auth status` reports without writing. `--web` and `--tools` select which surfaces the call acts on, and naming one says nothing about the other: `fmx auth enable mybench --web` leaves the admin tools exactly as they were. Naming neither acts on both.

```bash
# Password-protect every site of the bench, admin tools included
fmx auth enable mybench

# Protect the site only, leaving the tools as they are
fmx auth enable mybench --web

# Turn the site prompt off again; admin tools are untouched either way
fmx auth disable mybench --web

# Report the current state, writing nothing
fmx auth status mybench
```

`fmx auth status --json` reports `web_enforced` separately from the recorded `web`: a bench can record web protection that nginx cannot actually serve, for example behind a conf that predates per-site server blocks, and `web_enforced` catches that gap. The non-JSON card prints a hint to fix it when the two disagree.

Credentials and allow lists are kept when a surface goes off, so re-enabling asks for nothing.

## One site at a time

`fmx auth enable BENCH` sets what every site of the bench follows. On a bench serving several sites, one of them can have a prompt of its own instead:

```bash
# This site's hostnames prompt, with credentials of its own. The bench's other sites are untouched.
fmx auth enable mybench/b.example.com --web

# Whether that site has its own auth or follows the bench
fmx auth status mybench/b.example.com
```

A site with no auth of its own follows the bench's, so `fmx auth enable mybench --web` still covers every site. Giving a site its own is a clean break: it stops following the bench, including the bench's password, and `fmx auth disable mybench/b.example.com --web` turns that one site's prompt off while its neighbours keep theirs.

`--tools` takes no site part: all the bench's hostnames share one Adminer and one Mailpit, so a per-site password there would be a bypass rather than a scope limit (see [why](../develop/admin-tools.md#why-this-and-not-a-per-site-password)). fmx refuses rather than applying it bench-wide behind your back.

Per-site auth also needs two things in place already: a recorded entry for that site under `[sites]` in `bench_config.toml`, and an nginx conf with one server block per site. `fmx auth enable BENCH/SITE` refuses a site missing either.

With no recorded site there is nowhere for its own auth to live; with an older conf, nginx never reads a per-site override even once recorded. `fmx migrate` re-renders the conf, or `fmx restart BENCH --nginx --recreate`; the bench-wide `fmx auth enable BENCH` works on both today.

## Credentials

One shared username and password protect both surfaces by default, and a site with its own auth has its own pair. Leave `--user` and `--password` off the first `fmx auth enable` for a scope and fmx mints both: a random 12-character username, not `admin`, and a random password. To set your own without leaving it in the shell history, read the password from stdin:

```bash
fmx auth enable mybench --user alice --password -
```

`--rotate` replaces the password with a fresh random one, which invalidates any browser session that cached the old one; it cannot be combined with `--password` on the same call.

`--tools` can carry a credential pair of its own instead of sharing the bench's: pass `--tools --user ... --password ...` without `--web` and fmx writes a tools-only pair, falling back to the shared one until you set it. Protecting one surface this way never re-credentials the other, so handing Adminer access to a DBA does not also hand them the site's password.

```bash
fmx auth enable mybench --tools --user dba --password -
```

## TLS

Basic auth sends the credentials base64-encoded on every request, not encrypted. On a bench with no certificate:

- Protecting `web` is refused outright, because it would put those credentials in front of every path including `/api`. Add HTTPS with `fmx ssl add mybench/example.com`, or pass `--insecure` to accept it.
- Protecting `tools` warns and proceeds, since that is fmx's own default state. `--insecure` silences the warning.

## Exemptions

Two allow lists let specific callers skip the prompt, and they are OR'd: a request matching either one is served without a challenge.

```bash
# Addresses or CIDRs, on whichever surfaces are protected
fmx auth enable mybench --web --allow-ip 203.0.113.4 --allow-ip 10.0.0.0/8

# Absolute path prefixes, web surface only
fmx auth enable mybench --web --allow-path /api/method/payment_webhook
```

Each flag **replaces** its stored list rather than appending, and omitting the flag leaves that list alone. `--clear-exemptions` empties both, and is applied before any `--allow-ip`/`--allow-path` in the same call.

!!! note "`--allow-path` is web-surface only"
    Passing it when the resulting state does not protect `web` is an error, not a silent no-op. There is no path-level exemption for the admin tools: `/adminer/` and `/mailpit/` are all-or-nothing.

!!! warning "Allow lists behind a proxy"
    `--allow-ip` matches the address nginx sees. Behind a CDN or load balancer that is the proxy, not your client, until the front is trusted. See `fmx services trusted-proxies`.

## Two things that catch people out

- `fmx auth enable --tools` on a bench whose admin tools are **disabled** stores the intent and warns: there are no `/adminer/` and `/mailpit/` locations to gate yet. It starts applying once you run `fmx tools enable mybench`.
- `fmx tools enable` on a bench whose `[auth]` does not protect `tools` warns the mirror way, routing Adminer and Mailpit without protecting them; see [Neither is password-protected by default](../develop/admin-tools.md#neither-is-password-protected-by-default) for what the warning says and how to fix it.
- Protecting `web` is refused on a bench whose nginx conf predates the `Authorization`-header fix, because nginx would forward the credentials it just checked and frappe would answer 401 to every authenticated request. `fmx migrate` re-renders the conf on a mount bench; an image bench needs `fmx bake` then `fmx switch`. The `tools` surface is unaffected either way.

See also: [Admin tools](../develop/admin-tools.md) for Mailpit and Adminer themselves, [Environments](../concepts/environments.md) for the dev/prod defaults behind these tools, [`[auth]`](../reference/configuration/security.md#auth) for the config keys `fmx auth` writes, and [Architecture](../reference/architecture/index.md) for how the tools are routed inside the bench.
