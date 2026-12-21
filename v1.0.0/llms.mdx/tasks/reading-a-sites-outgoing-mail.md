# Reading a site's outgoing mail (/tasks/reading-a-sites-outgoing-mail)

```bash
fmx tools enable mybench
```

Then open `http://mybench.localhost/mailpit/` to see every message a site on the bench has sent.

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx tools status mybench
```

![The Mailpit inbox, holding one message a site sent](/assets/admin-tools-mailpit.png)

Reports whether the Mailpit/Adminer containers are configured and enabled, plus a routed or not-routed row for every site. `fmx tools enable mybench --json` reports the Mailpit URL as data.

## Before you start [#before-you-start]

- Mailpit is path-routed under the bench URL alongside Adminer, so enabling it also enables Adminer; see [Browsing a site's database](/tasks/browsing-a-sites-database) for Adminer specifics, and for limiting the tools to some sites, password-protecting them, and the per-bench/per-site enable scoping, which all apply the same way to Mailpit.
- Not password-protected by default, same as Adminer; Mailpit only holds mail, not a database, but if that matters for your bench, protect it with `fmx auth enable mybench --tools`.

## Routing a site's mail to Mailpit by default [#routing-a-sites-mail-to-mailpit-by-default]

Frappe only uses Mailpit as a fallback for a site with no default outgoing Email Account configured; it leaves a site that already has one alone. To set that fallback:

```bash
fmx tools enable mybench --mailpit-as-default-mail-server
```

This writes three keys, `mail_server`, `mail_port`, `disable_mail_smtp_authentication`, in a scope that depends on the address:

| Address | Writes into | Scope |
| --- | --- | --- |
| `mybench` | `common_site_config.json` | Every site the bench holds, including ones created later. |
| `mybench/SITE` | that site's own `site_config.json` | That site only; wins over the bench-wide fallback. |
| `mybench/all` | refused | Use the bare `BENCH` address instead. |

```bash
fmx tools enable mybench/site1.localhost --mailpit-as-default-mail-server
```

It's only applied on `fmx tools enable`, so pass the flag on that call whether or not the tools are already on.

```bash
fmx tools disable mybench
```

Disabling takes those three keys back out, from the common config and from every site's own `site_config.json`, but only where they still hold fmx's values: a `mail_server` you've since pointed at a real relay is left alone.

## Reaching Mailpit's SMTP port directly [#reaching-mailpits-smtp-port-directly]

For a manual SMTP connection from inside the Docker network: host `fm__<benchname>__mailpit`, port 1025, where `<benchname>` is the full bench name with dots replaced by underscores. Bench `mybench` (full name `mybench.localhost`) gives host `fm__mybench_localhost__mailpit`.

## If something goes wrong [#if-something-goes-wrong]

- **Old messages are gone**: Mailpit keeps up to 5,000 messages; older ones are deleted automatically once the limit is reached.
- **A site's mail still isn't showing up**: Frappe only falls back to Mailpit when the site has no default outgoing Email Account configured; one that already has a mail server set is left alone even with `--mailpit-as-default-mail-server` passed.