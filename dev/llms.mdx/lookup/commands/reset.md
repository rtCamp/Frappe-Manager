# fmx reset (/lookup/commands/reset)

## Usage [#usage]

```console
$ fmx reset BENCH(/SITE) [OPTIONS]
```

Destroy one site: drop its database and reinstall every app, losing all site data.

The address picks the site. fmx reset BENCH resets the bench's own site; fmx reset BENCH/SITE resets exactly SITE and leaves the bench's other sites alone.

Only a site whose database is on the server fmx owns can be reset. A site with its own \[database] entry is refused, because that schema is not fmx's to drop.

## Examples [#examples]

### Reset a site to a fresh install [#reset-a-site-to-a-fresh-install]

```bash
fmx reset mybench
```

### Reset one named site of a bench that serves several [#reset-one-named-site-of-a-bench-that-serves-several]

Only that site is reinstalled. The bench and its other sites keep running and keep their data.

```bash
fmx reset mybench/shop.example.com
```

### Reset and set a new administrator password [#reset-and-set-a-new-administrator-password]

```bash
fmx reset mybench --admin-pass 'new-password'
```

### Reset unattended [#reset-unattended]

Skips the confirmation. Nothing else about the reset changes.

```bash
fmx reset mybench --yes
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="-y, --yes" default="false">
Reset without the confirmation. The site data is gone either way.
</Option>

<Option flag="--admin-pass" placeholder="TEXT">
Administrator password for the reinstalled site. Taken from site_config.json, then common_site_config.json, or prompted for, when omitted.
</Option>
</OptionList>