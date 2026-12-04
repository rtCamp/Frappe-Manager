# `fmx update`

Change a bench's runtime, networking and site settings, showing the plan before it applies.

The settings it owns: environment, developer mode, restart policy, Python and Node version, upload limit, database CA, and the redis endpoints.

Not bench update: app code ships with fmx bake then fmx switch. Apps are managed with fmx apps add, alias domains with fmx domain, admin tools with fmx tools, APM with fmx telemetry.

Most options change the whole bench. --db-ca is the one Site Option below, and a plain fmx update BENCH applies it to the bench's primary site; name the site with fmx update BENCH/SITE when the bench serves more than one. --upload-limit follows the same address: fmx update BENCH sets the bench-wide default, which a site that has set its own survives, and fmx update BENCH/SITE sets only that site's limit, naming the sites a bench-wide change left alone.

The whole update is decided before any of it is applied, so an invalid flag changes nothing and a value that already matches is reported instead of reapplied. The plan is printed and confirmed before anything is touched; --yes skips the question and --dry-run prints the plan and exits without touching the bench. An update with nothing to do never asks. --reconfigure-supervisor, --reconfigure-common-site-config, --reconfigure-workers and --sync-dev-packages rewrite config or the workers compose and bounce only what each one touched; 'fmx start' only starts what is stopped and never rewrites or recreates anything.

**Usage**:

```console
$ fmx update BENCH(/SITE) [OPTIONS]
```

**Arguments**:

* `BENCH(/SITE)`: Bench, or BENCH/SITE to act on one of its sites. Without a site part, the bench's primary site is used.

**Options**:

* `-e, --environment [prod|dev]`: Switch the bench between dev and prod serving (FRAPPE_ENV), recreating the frappe container. Admin tools and developer mode are left as they are; use 'fmx tools enable'/'fmx tools disable' or --developer-mode to change those.
* `--developer-mode [enable|disable]`: Toggle frappe developer mode, so DocType edits write to app files.
* `--restart-policy [no|always|on-failure|unless-stopped]`: Update Docker restart policy for all bench services.
* `--python TEXT`: Update the Python version (e.g. '3.11', '>=3.11,<3.14'); recreates the venv and reinstalls apps.
* `--node TEXT`: Update the Node version (e.g. '20', '>=18') and set it as the bench default.
* `--skip-version-check`: Accept a Python/Node version that does not satisfy frappe's requirement.  [default: false]
* `--recreate-python-env/--no-recreate-python-env`: Rebuild the venv. Alongside --python it is the default (the new interpreter needs a fresh venv); --no-recreate-python-env installs the new Python and leaves the existing venv in place. On its own, with no version change, it rebuilds the venv at the recorded Python/Node and reinstalls the apps.
* `--drain/--no-drain`: Suspend RQ workers and wait for in-flight jobs before restarting or recreating them, and abort the update if they outlast \[workers].drain_timeout; --no-drain interrupts them instead.  [default: true]
* `--redis-cache TEXT`: Point the bench's framework cache at an external redis, e.g. redis://r.example:6379/0. Independent of the queue: the cache can stay on fmx's own container while the queue moves out, or the other way round.
* `--redis-queue TEXT`: Point the bench's queue and realtime at an external redis, e.g. redis://r.example:6379/1. Independent of the cache.
* `--no-redis-cache`: Bring the framework cache back to fmx's own per-bench redis container, leaving the queue as it is.  [default: false]
* `--no-redis-queue`: Bring the queue and realtime back to fmx's own per-bench redis container, leaving the cache as it is.  [default: false]
* `--abandon-queued`: Switch the redis queue even though jobs are still pending, leaving them on the old server instead of pausing producers and waiting for the backlog to drain. Those jobs are never run.  [default: false]
* `--no-redis`: Bring BOTH sides back to fmx's own per-bench redis containers.  [default: false]
* `--reconfigure-supervisor`: Regenerate the supervisord config, then restart the affected processes after a drain.  [default: false]
* `--reconfigure-common-site-config`: Rewrite common_site_config.json with fmx's defaults, then restart web.  [default: false]
* `--reconfigure-workers`: Regenerate the workers compose file from the bench config and recreate the workers, after a drain.  [default: false]
* `--include-default-workers`: Include the default workers when regenerating. Needs --reconfigure-workers.  [default: true]
* `--include-custom-workers`: Include custom workers when regenerating. Needs --reconfigure-workers.  [default: true]
* `--sync-dev-packages`: Install dev packages on a dev bench, remove them on a prod one, then restart web/workers.  [default: false]
* `--upload-limit TEXT`: Set the maximum file upload size, e.g. 100M or 1G. BENCH/SITE sets that site's own limit; BENCH alone sets the bench default that sites without one inherit.
* `--db-ca PATH`: Reinstall the external database CA after a rotation: the site PEM, the bench ca-bundle.pem the dumps use, and the recorded path are refreshed together.
* `--default-site`: Make the addressed site this bench's default, the one bench commands use when none is named.  [default: false]
* `--dry-run`: Print what would change and exit without touching the bench.  [default: false]
* `-y, --yes`: Apply the plan without asking for confirmation.  [default: false]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

## Examples

### Switch to the production environment

```bash
fmx update mybench -e prod
```

### Turn on developer mode

```bash
fmx update mybench --developer-mode enable
```

### Bump the Python version

```bash
fmx update mybench --python 3.11
```

### Raise the upload size limit

Sets the bench-wide default. A site that has set its own limit keeps it; the command names any it left alone.

```bash
fmx update mybench --upload-limit 500M
```

### Raise the upload size limit for one site

Only that site's limit changes; the bench default and its other sites are untouched.

```bash
fmx update mybench/shop.example.com --upload-limit 500M
```

### Rebuild a broken venv at the recorded versions

No version change: recreates the venv on the bench's recorded Python/Node and reinstalls all apps. The repair verb for a corrupted or half-installed env/.

```bash
fmx update mybench --recreate-python-env
```

### Pick up worker config changes

```bash
fmx update mybench --reconfigure-workers
```

### Sync dev packages after an environment change

```bash
fmx update mybench --sync-dev-packages
```

## See also

- [App management](../develop/app-management.md)
- [Python and Node versions](../develop/python-node-versions.md)
