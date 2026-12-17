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
### Create the bench on the new host and restore into it [#2-create-and-restore]

```bash
fmx create shop/erp.localhost --db-file ~/erp-dump.sql.gz --encryption-key - ...   # same flags: apps, environment, runtime
```

`--db-file` restores the dump and runs `bench migrate` as part of the create; `fmx list` or `fmx info` on the old host names the apps and environment to match, and a production bench needs `-e prod` on the new host too. A failed restore keeps the bench with its empty site and prints the exact `fmx update shop/erp.localhost --db-file ...` to retry; see [Restoring a dump](/tasks/back-up-and-restore-site-data#site-data-bench-restore) for what the warnings mean.
</Step>

<Step>
### Point DNS and reissue certificates [#3-point-dns-and-reissue]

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