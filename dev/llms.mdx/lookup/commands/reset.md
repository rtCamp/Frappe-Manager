# fmx reset (/lookup/commands/reset)

## Usage [#usage]

```console
$ fmx reset BENCH(/SITE) [OPTIONS]
```

Destroy one site: drop its database and reinstall every app, losing all site data

The address picks the site. fmx reset BENCH resets the bench's own site; fmx reset BENCH/SITE resets exactly SITE and leaves the bench's other sites alone.

--db-site loads another site's database over this one rather than reinstalling it empty, and copies that site's encryption_key into this site's site_config.json so the copied rows stay decryptable. The source may be a site of this bench, or BENCH/SITE on another bench of this host; that bench has to be running, because its own frappe container is how its database is reached. Only the database moves -- files, site config and hostname stay this site's -- and addresses stored INSIDE the data still read as the source wrote them, so rewrite those yourself if your data keeps URLs.

Only a site whose database is on the server fmx owns can be reset or seeded. A site with its own \[database] entry is refused, because that schema is not fmx's to drop.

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

### Refill a site from a template site kept beside it [#refill-a-site-from-a-template-site-kept-beside-it]

qa gets a copy of tmpl's database and tmpl's encryption key. Addresses stored inside the data still read tmpl.

```bash
fmx reset mybench/qa.example.com --db-site tmpl.example.com
```

### Refill a site from a site of another bench on this host [#refill-a-site-from-a-site-of-another-bench-on-this-host]

The dump is taken inside the templates bench's own container; that bench has to be running.

```bash
fmx reset mybench/qa.example.com --db-site templates/golden.example.com
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--db-site" placeholder="(BENCH/)SITE">
Load another site's database over this one instead of reinstalling it empty, with that site's encryption key so the copied secrets stay readable. A bare name is a site of this bench; BENCH/SITE may name another bench on this host, which has to be running. Only the database moves: files, site config and hostname stay this site's. --admin-pass has nothing to apply to and is refused with it.
</Option>

<Option flag="--drain/--no-drain" default="true">
With --db-site: wait for in-flight background jobs before replacing the database. --no-drain replaces it while they run, which can corrupt a job mid-write.
</Option>

<Option flag="-y, --yes" default="false">
Reset without the confirmation. The site data is gone either way.
</Option>

<Option flag="--admin-pass" placeholder="TEXT">
Administrator password for the reinstalled site. Taken from site_config.json, then common_site_config.json, or prompted for, when omitted.
</Option>
</OptionList>