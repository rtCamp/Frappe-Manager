# Browsing a site's database (/tasks/browsing-a-sites-database)

```bash
fmx tools enable mybench
```

Then open `http://mybench.localhost/adminer/`. It opens on one-click login cards, one per site database plus the bench's Redis cache and Redis queue, rather than a blank login form; click a card to connect.

<Callout type="error" title="Unauthenticated by default">
`fmx tools enable` only routes the path; it is not password-protected. On a bench reachable from outside the machine, that is a real database console with no lock on the door. Protect it before exposing the bench:

```bash
fmx auth enable mybench --tools
```

![Adminer's login page: one card per site database, one for each Redis, and the manual login form below](/assets/admin-tools-adminer.png)

`fmx tools enable` warns on every run when you skip this.
</Callout>

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx tools status mybench
```

Reports whether the containers are configured and enabled, plus a routed or not-routed row for every site the bench serves. `--json --fields sites` reads back just the per-site rows. `fmx tools enable mybench --json` reports the Adminer and Mailpit URLs as data, so there's no need to curl the bench to confirm they came up.

## Before you start [#before-you-start]

- Needs a bench whose nginx conf has one server block per site; that conf is rendered once, at the nginx container's first boot. On a bench predating per-site blocks, `fmx tools enable`/`disable BENCH/SITE` (the per-site form below) is refused rather than recorded and ignored. Update the bench's nginx image, then `fmx restart BENCH --nginx --recreate`; the bench-wide form works on every bench.
- `fmx create --environment dev` does **not** turn this on by itself, on any environment. Turning a full database console on automatically would expose it to anyone who reaches the host, since nothing mints a password for you either.

## Limiting it to some sites [#limiting-it-to-some-sites]

On a bench serving several sites, Adminer answers on every hostname by default, because it is path-routed under the bench URL, not per site. Take the route away from one:

```bash
# /adminer/ (and /mailpit/) stop answering on this site's hostnames
fmx tools disable mybench/b.example.com

# and back
fmx tools enable mybench/b.example.com
```

Reach for this when a bench serves an internal hostname you administer from alongside a customer-facing domain: keep the tools on the first, remove them from the second.

| Address | Acts on | Effect |
| --- | --- | --- |
| `mybench` | the bench | Starts or stops the one Adminer/Mailpit pair; off can stop the containers since nothing is left needing them. |
| `mybench/SITE` | one site | Adds or removes the routes from that site's server block only; the containers keep running for the bench's other sites. |
| `mybench/all` | every site | Clears several per-site opt-outs in one call. Not the same as the bench form: the containers stay up. |

The bench-wide form is a floor: `fmx tools enable mybench/SITE` is refused while the bench's tools are off, since routing a hostname at a stopped container is a 502, not an enable.

<Callout type="info" title="Why not a per-site password instead">
There is exactly one Adminer and one Mailpit per bench; every hostname routes to the same pair, so a per-site password would be a bypass, not a boundary: an attacker who found the weaker hostname would reach the identical database access. Removing the route is a real reduction: a hostname with no `/adminer/` location has no way in at all, and that's also why `fmx auth` refuses a site part for `--tools`.
</Callout>

## Password-protecting it [#password-protecting-it]

```bash
fmx auth enable mybench --tools
```

The tools can share the bench's own site password, or carry a credential pair of their own, so handing a DBA Adminer access never also hands them the site password:

```bash
fmx auth enable mybench --tools --user dba --password -
```

`fmx info mybench` prints the credentials once a password exists.

## If something goes wrong [#if-something-goes-wrong]

- **A card's subtitle ends in `· TLS not applied by Adminer`**: that site's external database has a CA pinned with `--db-ca`. The CA lives under the bench's `config/tls/<site>/` directory, outside the directory the Adminer container mounts, and Adminer has no override to apply it. The card still connects, but without the CA: unencrypted and unverified against a server where TLS is optional, refused outright against one that enforces it. fmx's own tooling (`bench`, dumps, restores, Frappe's own driver) is unaffected, since those run inside the bench container, where the CA is mounted.
- **A site with `db_socket` set has no card at all**: `db_socket` silently overrides `db_host`/`db_port` for Frappe, and the Adminer container can never reach a unix socket belonging to a different container. Without `db_host` also set, the fallback the other cards use would point this one at the bench's shared `mariadb`, a different, real, writable database, so fmx shows no button rather than the wrong one. Set `db_host` alongside `db_socket` and the card comes back.
- **`fmx tools enable mybench/SITE` refused**: either the bench's tools are off (enable the bench first), or its nginx conf predates per-site server blocks (see [Before you start](#before-you-start)).