# Taking over a host you didn't build (/tasks/taking-over-a-host)

Two commands put the whole host on one screen before you touch anything: `fmx services info` for the shared services and this install's own version and paths, `fmx list` for every bench and its state.

```bash
fmx services info
fmx list
```

`fmx services info` reports live container state for the shared proxy and database, the ports the proxy publishes, which proxies in front of it are trusted, and how many benches sit on it. `fmx list` cards up every bench's status, runtime, installed apps and deploy state.

<Callout type="info" title="Not under ~/frappe?">
Both commands fail to find anything if `FMX_HOME` was set to something other than `~/frappe` in the previous operator's shell profile. Check there before assuming nothing was installed.
</Callout>

## Get a bench's credentials [#credentials]

```bash
fmx info mybench
```

Returns the bench's URL, apps, deploy history and live service state, and prints every secret in cleartext: the site administrator password, the site's database password, and the basic auth password while a surface is protected. The shared MariaDB root password is not here: `fmx services info` carries it instead, since it belongs to the one database container every bench shares, not to any single bench.

```bash
fmx services info --json --fields benches
```

Naming only the field you need is the one way to read `fmx services info` without the root password landing on screen.

## Check what's password-protected [#exposure]

```bash
fmx auth status mybench
fmx tools status mybench
```

`fmx auth status` reports both surfaces, web and admin tools, and prints the credentials for whichever one is currently protected. `fmx tools status` only reports whether Adminer and Mailpit are configured, running and routed; it never protects them; that's a separate `fmx auth enable mybench --tools` call. A bench with the tools on and no `--tools` auth is a live, unauthenticated database console. See [Browsing a site's database](/tasks/browsing-a-sites-database) for the full trap.

## Find what the previous person customised [#customization]

`bench_config.toml` and `fm_config.toml` hold your choices alongside fmx's own, including any comments left on a value, so reading them directly is reliable: nothing in them is regenerated out from under you by an unrelated command. Each bench's nginx `custom/` directory can hold hand-written drop-ins too; the ownership table in [Workspace layout](/lookup/workspace#ownership) says which files there are fmx's own and which are the previous operator's.

## Before you edit anything by hand [#before-you-edit]

Some of what's on disk is regenerated on every run and some is durable state fmx never touches except when you ask. [When fmx writes to your files](/lookup/state-changes) has the rule; check it before changing a file you didn't write.

## See what's been happening [#recent-activity]

```bash
tail -f ~/frappe/logs/fm.log
fmx logs mybench -f
```

The first is every `fmx` invocation on the host; the second is one bench's own web/worker logs. [Logs and debugging](/lookup/logs) has the line format and every other log location.

<Callout type="warn" title="fm.log mirrors the screen, secrets included">
Every line printed to your terminal is also written to `fm.log`. Running `fmx info` or `fmx services info` puts the same cleartext passwords into that file that it puts on your screen, so grepping or sharing `fm.log` can hand out a credential the same way reading it off the card would.
</Callout>

## Common snags [#common-snags]

- **A bench is missing from `fmx list`.** A bench whose config fails to load is reported as a warning and left out of the plain listing; `fmx list --json` includes it instead, as a row carrying the error.
- **`fmx auth enable --tools` looks like it did nothing.** On a bench whose admin tools are disabled it stores the credentials and warns; they take effect once `fmx tools enable mybench` actually routes `/adminer/` and `/mailpit/`.
- **Deleting a marker in a shared file strands it.** `vhost.d` and bench nginx `custom/` files fmx owns are found by a marker comment it writes; remove the marker and fmx can no longer find or update its own block. See [Workspace layout](/lookup/workspace#ownership).

---

**See also:** [Workspace layout](/lookup/workspace), [When fmx writes to your files](/lookup/state-changes), [Logs and debugging](/lookup/logs), [Configuration files](/lookup/configuration), [Browsing a site's database](/tasks/browsing-a-sites-database), [Password-protect a bench](/tasks/password-protect-a-bench#credentials)