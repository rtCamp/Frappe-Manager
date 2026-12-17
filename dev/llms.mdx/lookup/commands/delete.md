# fmx delete (/lookup/commands/delete)

## Usage [#usage]

```console
$ fmx delete BENCH(/SITE) [OPTIONS]
```

Delete a whole bench, or one site out of one

BENCH deletes the bench: every site in it, its containers and volumes, its whole directory, and its TLS certificates. A bench serving more than one site also needs --all-sites and asks for its name typed back, because one word would otherwise destroy several separately named sites.

BENCH/SITE deletes just that site: its schema, its certificate, its proxy entries and its files. The bench and its other sites keep running.

The database is decided separately. fmx can drop a site's schema and user from the database server it manages, but a schema on a server fmx does not own is always left in place, --delete-fm-managed-db or not. A schema fmx cannot account for, one whose name is unreadable or whose drop failed, stops the deletion with the bench directory intact, because that directory holds the only record of the schema.

## Examples [#examples]

### Delete a bench and its database [#delete-a-bench-and-its-database]

```bash
fmx delete mybench --delete-fm-managed-db
```

### Delete one site out of a bench [#delete-one-site-out-of-a-bench]

Only that site is removed. The bench and its other sites keep running, so no --all-sites is needed: the address already names exactly one site.

```bash
fmx delete mybench/shop.example.com
```

### Delete a bench that serves several sites [#delete-a-bench-that-serves-several-sites]

fmx lists every site it is about to destroy, then asks for the bench name typed back.

```bash
fmx delete mybench --all-sites
```

### Delete the bench but keep the database [#delete-the-bench-but-keep-the-database]

The bench is gone; the schema stays on its server.

```bash
fmx delete mybench --no-delete-fm-managed-db
```

### Delete unattended [#delete-unattended]

```bash
fmx delete mybench --yes --delete-fm-managed-db
```

### Delete a multi-site bench unattended [#delete-a-multi-site-bench-unattended]

--yes skips the confirmation; --all-sites is still required, so no script deletes more than it named.

```bash
fmx delete mybench --all-sites --yes --delete-fm-managed-db
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--all-sites" default="false">
Required to delete a bench that serves more than one site, and it means every one of them. A single-site bench does not need it, and a bench/site address refuses it because that address already names exactly one site.
</Option>

<Option flag="-y, --yes" default="false">
Delete without the removal confirmation, including the typed-name confirmation a multi-site bench asks for. The database question is asked anyway, and --all-sites is still required.
</Option>

<Option flag="--delete-fm-managed-db/--no-delete-fm-managed-db">
Drop the schema and user from the database server fmx manages, or keep them. A schema on a server fmx does not own is never dropped, with or without this flag. fmx asks when neither is passed.
</Option>

<Option flag="--delete-backups" default="false">
Also delete the removed site's recorded database dumps. Off by default: a dump is the last copy of something, and once its history row is gone fmx can no longer offer to prune it, so the paths are printed instead.
</Option>

<Option flag="--delete-baked-images" default="false">
Also remove the app images this bench was built onto with 'fmx bake', and their paired nginx images. Off by default, and it decides what happens rather than confirming it, so --yes never answers it: an image is a build artifact that outlives the bench, and another bench switched onto the same one keeps it. A baked image is several gigabytes, and once the bench is gone no fmx command can find it again.
</Option>

<Option flag="--dry-run" default="false">
Print the deletion plan and exit without deleting anything; never prompts.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>