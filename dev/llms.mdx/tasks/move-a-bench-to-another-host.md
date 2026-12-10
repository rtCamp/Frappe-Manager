# Moving a bench to another host (/tasks/move-a-bench-to-another-host)

Move a bench by backing it up, copying the dump across, and restoring it on the new host:

<Steps>
<Step>
### Dump everything on the old host [#1-dump-everything]

```bash
fmx shell shop -c "bench --site erp.localhost backup --with-files"
```

Then copy the backup directory to the new host with `scp`, `rsync`, or your backup agent. See [Backing up and restoring site data](/tasks/back-up-and-restore-site-data) for where the dump lands.
</Step>

<Step>
### Create a matching bench on the new host [#2-create-a-matching-bench]

```bash
fmx create shop/erp.localhost ...   # same flags: apps, environment, runtime
```

`fmx list` or `fmx info` on the old host names the apps and environment to match; a production bench needs `-e prod` on the new host too.
</Step>

<Step>
### Restore the dump [#3-restore-the-dump]

Copy the dump's `site_config_backup.json` encryption_key into the new site's `site_config.json` first, then restore: see [Backing up and restoring site data](/tasks/back-up-and-restore-site-data#site-data-bench-restore) for both steps.
</Step>

<Step>
### Point DNS and reissue certificates [#4-point-dns-and-reissue]

```bash
fmx ssl add shop/example.com
```

A certificate's private key never leaves the host it was issued on, so none carries over: point DNS at the new host, then issue fresh ones. See [Pointing a domain at a bench](/tasks/point-a-domain-at-a-bench) and [Issuing a certificate](/tasks/issue-https-certificate).
</Step>
</Steps>

Check the move worked the same way as any fresh deploy:

```bash
fmx info shop
curl -I https://example.com
```

<Callout type="info" title="Moving only the database">
Moving just the database server, with the bench staying where it is, is a narrower job: see [Repointing a site at a different database server](/tasks/attach-an-external-database#repointing-a-site-at-a-different-database-server).
</Callout>