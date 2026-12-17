# fmx update (/lookup/commands/update)

## Usage [#usage]

```console
$ fmx update BENCH(/SITE) [OPTIONS]
```

Change a bench's runtime, networking and site settings, showing the plan before it applies

The settings it owns: environment, developer mode, restart policy, Python and Node version, upload limit, database CA, and the redis endpoints.

Not bench update: app code ships with fmx bake then fmx switch. Apps are managed with fmx apps add, alias domains with fmx domain, admin tools with fmx tools, APM with fmx telemetry.

Most options change the whole bench. --db-ca is the one Site Option below, and a plain fmx update BENCH applies it to the bench's primary site; name the site with fmx update BENCH/SITE when the bench serves more than one. --upload-limit follows the same address: fmx update BENCH sets the bench-wide default, which a site that has set its own survives, and fmx update BENCH/SITE sets only that site's limit, naming the sites a bench-wide change left alone.

The whole update is decided before any of it is applied, so an invalid flag changes nothing and a value that already matches is reported instead of reapplied. The plan is printed and confirmed before anything is touched; --yes skips the question and --dry-run prints the plan and exits without touching the bench. An update with nothing to do never asks. --reconfigure-supervisor, --reconfigure-common-site-config, --reconfigure-workers and --sync-dev-packages rewrite config or the workers compose and bounce only what each one touched; 'fmx start' only starts what is stopped and never rewrites or recreates anything.

--db-file is its own thing: it loads a dump over BENCH/SITE's schema and runs bench migrate instead, mixes with no other flag here, --dry-run prints what it would do without touching the site, and --yes answers the typed-schema-name confirmation that otherwise asks before an existing site's data is overwritten.

## Examples [#examples]

### Switch to the production environment [#switch-to-the-production-environment]

```bash
fmx update mybench -e prod
```

### Turn on developer mode [#turn-on-developer-mode]

```bash
fmx update mybench --developer-mode enable
```

### Bump the Python version [#bump-the-python-version]

```bash
fmx update mybench --python 3.11
```

### Raise the upload size limit [#raise-the-upload-size-limit]

Sets the bench-wide default. A site that has set its own limit keeps it; the command names any it left alone.

```bash
fmx update mybench --upload-limit 500M
```

### Raise the upload size limit for one site [#raise-the-upload-size-limit-for-one-site]

Only that site's limit changes; the bench default and its other sites are untouched.

```bash
fmx update mybench/shop.example.com --upload-limit 500M
```

### Rebuild a broken venv at the recorded versions [#rebuild-a-broken-venv-at-the-recorded-versions]

No version change: recreates the venv on the bench's recorded Python/Node and reinstalls all apps. The repair verb for a corrupted or half-installed env/.

```bash
fmx update mybench --recreate-python-env
```

### Pick up worker config changes [#pick-up-worker-config-changes]

```bash
fmx update mybench --reconfigure-workers
```

### Sync dev packages after an environment change [#sync-dev-packages-after-an-environment-change]

```bash
fmx update mybench --sync-dev-packages
```

### Retry a failed restore [#retry-a-failed-restore]

The exact command a failed fmx create --db-file names; --db-file is a host path and --yes skips the typed-schema-name confirmation that otherwise asks before an existing site's data is overwritten.

```bash
fmx update mybench/shop.example.com --db-file /home/frappe/dumps/shop-prod.sql.gz --encryption-key -
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH(/SITE)">
Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="-e, --environment" placeholder="[prod|dev]">
Switch the bench between dev and prod serving (FRAPPE_ENV), recreating the frappe container. Admin tools and developer mode are left as they are; use 'fmx tools enable'/'fmx tools disable' or --developer-mode to change those.
</Option>

<Option flag="--developer-mode" placeholder="[enable|disable]">
Toggle frappe developer mode, so DocType edits write to app files.
</Option>

<Option flag="--restart-policy" placeholder="[no|always|on-failure|unless-stopped]">
Update Docker restart policy for all bench services.
</Option>

<Option flag="--python" placeholder="PYVER">
Update the Python version (e.g. '3.11', '>=3.11,&lt;3.14'); recreates the venv and reinstalls apps.
</Option>

<Option flag="--node" placeholder="NODEVER">
Update the Node version (e.g. '20', '>=18') and set it as the bench default.
</Option>

<Option flag="--skip-version-check" default="false">
Accept a Python/Node version that does not satisfy frappe's requirement.
</Option>

<Option flag="--recreate-python-env/--no-recreate-python-env">
Rebuild the venv. Alongside --python it is the default (the new interpreter needs a fresh venv); --no-recreate-python-env installs the new Python and leaves the existing venv in place. On its own, with no version change, it rebuilds the venv at the recorded Python/Node and reinstalls the apps.
</Option>

<Option flag="--drain/--no-drain" default="true">
Suspend RQ workers and wait for in-flight jobs before restarting or recreating them, and abort the update if they outlast \[workers].drain_timeout; --no-drain interrupts them instead.
</Option>

<Option flag="--redis-cache" placeholder="URL">
Point the bench's framework cache at an external redis, e.g. redis://r.example:6379/0. Independent of the queue: the cache can stay on fmx's own container while the queue moves out, or the other way round.
</Option>

<Option flag="--redis-queue" placeholder="URL">
Point the bench's queue and realtime at an external redis, e.g. redis://r.example:6379/1. Independent of the cache.
</Option>

<Option flag="--no-redis-cache" default="false">
Bring the framework cache back to fmx's own per-bench redis container, leaving the queue as it is.
</Option>

<Option flag="--no-redis-queue" default="false">
Bring the queue and realtime back to fmx's own per-bench redis container, leaving the cache as it is.
</Option>

<Option flag="--abandon-queued" default="false">
Switch the redis queue even though jobs are still pending, leaving them on the old server instead of pausing producers and waiting for the backlog to drain. Those jobs are never run.
</Option>

<Option flag="--no-redis" default="false">
Bring BOTH sides back to fmx's own per-bench redis containers.
</Option>

<Option flag="--reconfigure-supervisor" default="false">
Regenerate the supervisord config, then restart the affected processes after a drain.
</Option>

<Option flag="--reconfigure-common-site-config" default="false">
Rewrite common_site_config.json with fmx's defaults, then restart web.
</Option>

<Option flag="--reconfigure-workers" default="false">
Regenerate the workers compose file from the bench config and recreate the workers, after a drain.
</Option>

<Option flag="--include-default-workers" default="true">
Include the default workers when regenerating. Needs --reconfigure-workers.
</Option>

<Option flag="--include-custom-workers" default="true">
Include custom workers when regenerating. Needs --reconfigure-workers.
</Option>

<Option flag="--sync-dev-packages" default="false">
Install dev packages on a dev bench, remove them on a prod one, then restart web/workers.
</Option>

<Option flag="--upload-limit" placeholder="SIZE">
Set the maximum file upload size. BENCH/SITE sets that site's own limit; BENCH alone sets the bench default that sites without one inherit.
</Option>

<Option flag="--db-ca" placeholder="PATH">
Reinstall the external database CA after a rotation: the site PEM, the bench ca-bundle.pem the dumps use, and the recorded path are refreshed together.
</Option>

<Option flag="--db-file" placeholder="PATH">
Load a SQL dump (.sql or .sql.gz) from a HOST path, not one inside the container, over the addressed site's schema and run bench migrate. Without --encryption-key the restore mints a new one, see --encryption-key for the consequence. This is the recovery path 'fmx create --db-file' points at on a failed restore, and it mixes with no other flag on this command.
</Option>

<Option flag="--encryption-key" placeholder="TEXT">
The --db-file dump's own encryption_key, - to read from stdin. Without it Frappe mints a new one and existing encrypted secrets stop being readable.
</Option>

<Option flag="--default-site" default="false">
Make the addressed site this bench's default, the one bench commands use when none is named.
</Option>

<Option flag="--dry-run" default="false">
Print what would change and exit without touching the bench; never prompts.
</Option>

<Option flag="-y, --yes" default="false">
Apply the plan without asking for confirmation.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## See also [#see-also]

- [App management](/tasks/installing-an-app)
- [Python and Node versions](/tasks/changing-python-or-node-version)