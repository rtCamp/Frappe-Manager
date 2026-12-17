# fmx switch (/lookup/commands/switch)

## Usage [#usage]

```console
$ fmx switch BENCH IMAGE [OPTIONS]
```

Switch a bench to an already-built image, or roll back

A switch is not just an image change. By default it takes a database backup, raises a maintenance page for the schema-changing steps, and runs bench migrate against the new image, so plan for the site to be briefly unavailable. Each of those is a \[switch] config key and can be turned off there.

The maintenance window has three shapes, set by \[switch].maintenance or overridden for this run with --maintenance: 'drain' (default) pages before the drain and swap; 'migrate' drains while the site still serves, then pages before the backup; 'never' never pages, asserting the migration is additive, which fmx cannot check.

Jobs are drained first: fmx waits for in-flight RQ jobs and lifts the suspend once the switch finishes. --no-drain suspends new jobs immediately instead and interrupts whatever is already running -- before migrate when this switch migrates (SIGINT, force-stop after \[workers].kill_timeout), otherwise when the containers are replaced in the swap; \[workers].drain = false keeps today's no-suspend-at-all behaviour.

## Examples [#examples]

### Switch to an image you baked [#switch-to-an-image-you-baked]

fmx bake prints the image; fmx info lists the ones this bench has already run.

```bash
fmx switch mybench local/mybench:20260721-abc123
```

### Switch to an image from a registry [#switch-to-an-image-from-a-registry]

Pulled with your ambient docker login when it is not already local.

```bash
fmx switch mybench ghcr.io/acme/mybench:v15.2.1
```

### Switch without draining [#switch-without-draining]

Interrupted; RQ marks the job failed (or retries it) within about 10 minutes.

```bash
fmx switch mybench local/mybench:20260721-abc123 --no-drain
```

### Switch with a shorter maintenance window [#switch-with-a-shorter-maintenance-window]

Drains while the site still serves, then pages only right before the backup.

```bash
fmx switch mybench local/mybench:20260721-abc123 --maintenance migrate
```

### Roll back the last deploy [#roll-back-the-last-deploy]

```bash
fmx switch mybench --previous
```

### Roll back code and database together [#roll-back-code-and-database-together]

For when the migration is the problem: the dump taken before it goes back with the older code.

```bash
fmx switch mybench --previous --restore-db
```

### Roll back code and database unattended [#roll-back-code-and-database-unattended]

Without --yes fmx asks you to type the schema name, and refuses when there is no terminal to ask on.

```bash
fmx switch mybench --previous --restore-db --yes
```

### Finish a parked switch that must migrate with older code [#finish-a-parked-switch-that-must-migrate-with-older-code]

fmx warns and asks first either way; this answers that question up front for an unattended run.

```bash
fmx switch mybench --previous --migrate --allow-backward-migrate
```

### Roll back more than one release [#roll-back-more-than-one-release]

--previous only knows the last image, so name an older one explicitly and keep migrate off.

```bash
fmx switch mybench local/mybench:20260718-9f21e0 --no-migrate
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH" required>
Bench to act on.
</Arg>

<Arg name="IMAGE">
Image to switch to: an image reference, which is a repository plus a version, such as ghcr.io/acme/mybench:v15.2.1. Omit when using --previous.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--nginx-image" placeholder="REPO[:TAG]">
The companion assets image for this deploy. Recorded beside the app image, never worked out from its name. Omitted, fmx reads the 'fm.nginx.image' label the bake stamped on the app image.
</Option>

<Option flag="--previous" default="false">
Roll back to the previously deployed image, with migrate disabled.
</Option>

<Option flag="--migrate/--no-migrate">
Force or skip bench migrate for this run, overriding the bench config.
</Option>

<Option flag="--drain/--no-drain" default="true">
Wait for in-flight RQ jobs before migrating or swapping, and abort the switch if they outlast \[workers].drain_timeout; --no-drain suspends new jobs immediately and interrupts the ones already running instead -- before migrate when this switch migrates, otherwise when the swap replaces the containers.
</Option>

<Option flag="--pull" default="false">
Fetch the image even when a copy of that name is already on this host. A republished tag (CI rebuilding ':prod' over itself) keeps its name, so without this the switch deploys the bytes already here and reports success.
</Option>

<Option flag="--maintenance" placeholder="[drain|migrate|never]">
Override \[switch].maintenance for this run only. 'drain' pages before the drain and swap (today's order); 'migrate' drains while the site still serves, then pages before backup; 'never' never pages, asserting the migration is additive -- fmx cannot check that and says so.
</Option>

<Option flag="--allow-backward-migrate" default="false">
Accept a migrate that reverts the schema and deletes doctypes the target image does not define, past fmx's warning. A decision about what happens, so it is its own flag, never --yes.
</Option>

<Option flag="--restore-db" default="false">
Also restore the DB dump taken during the deploy you are undoing. This REPLACES the current database: the dump drops and recreates every table, so everything written since that deploy is lost. fmx asks you to confirm before importing.
</Option>

<Option flag="-y, --yes" default="false">
Accept the --restore-db overwrite without being asked. The only way to restore a dump unattended, and the only thing this flag skips.
</Option>

<Option flag="--keep" placeholder="N">
After a successful deploy, prune old releases keeping the newest N (minimum 1; see fmx prune).
</Option>

<Option flag="--rolling/--no-rolling">
Force or disable the rolling web swap; the default is automatic whenever the overlap is safe. Forcing it is only safe when both versions run against the same database schema. A rolling swap drains the old replica before removing it and minimises the request-drop window, it does not close it (about one request per swap under continuous load) -- for zero loss, use --no-rolling with a maintenance window.
</Option>

<Option flag="--dismiss" default="false">
Accept a parked (unfinished) switch as final: clears the mark, drops the maintenance page, and resumes job processing. Decides what happens rather than confirming it, so it is its own flag, not --yes; takes no image and no --previous.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## See also [#see-also]

- [Deployment](/lookup/configuration/deploy)
- [Rollback](/tasks/roll-back-a-release)