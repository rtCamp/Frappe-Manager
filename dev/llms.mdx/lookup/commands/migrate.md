# fmx migrate (/lookup/commands/migrate)

## Usage [#usage]

```console
$ fmx migrate BENCH|all [OPTIONS]
```

Bring benches up to the current version. Benches only: fmx's own global services & configuration are migrated by fmx services migrate, never implicitly by this command, and this command refuses to run while they are behind.

Most bench commands refuse to run against a bench that is behind, so migrate first: the exceptions are stop and delete, which must keep working on a bench you cannot migrate, and the image commands bake, switch and prune.

Every running target bench is drained first (in-flight RQ jobs waited for, same as fmx restart) and gets fmx's own maintenance page while the run is in progress; the page comes down once the bench answers again, or stays up with a notice if the run stops with the bench down. --no-drain and --no-maintenance opt out of each.

## Examples [#examples]

### Migrate one bench [#migrate-one-bench]

```bash
fmx migrate mybench
```

### Migrate every bench [#migrate-every-bench]

'all' goes where a bench name goes: it is an address meaning every bench fmx manages, not a flag.

```bash
fmx migrate all
```

### Migrate every bench unattended [#migrate-every-bench-unattended]

The combination for CI and large fleets: no prompts, and one bad bench does not undo the others.

```bash
fmx migrate all --yes --on-failure=archive
```

### See the plan without migrating [#see-the-plan-without-migrating]

```bash
fmx migrate all --dry-run
```

### Leave some benches behind [#leave-some-benches-behind]

```bash
fmx migrate all --exclude-bench mybench1,mybench2
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH|all">
Bench to act on, or 'all' for every bench fmx manages. Omit to pick from the benches you have.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--skip-backup" default="false">
Skip every pre-migration backup (DANGEROUS; use only when the backups themselves fail).
</Option>

<Option flag="--skip-config-backup" default="false">
Skip the config-file backups (bench config, compose files, site configs).
</Option>

<Option flag="--skip-db-backup" default="false">
Skip the per-site database dumps (DANGEROUS; the dumps are the rollback path for a failed migration).
</Option>

<Option flag="--exclude-bench" placeholder="BENCH">
Bench to leave alone (repeatable; commas also accepted). Only with the 'all' address.
</Option>

<Option flag="-y, --yes" default="false">
Migrate without asking for confirmation.
</Option>

<Option flag="--dry-run" default="false">
Print the migration plan and exit without migrating; never prompts.
</Option>

<Option flag="--rerun" default="false">
Re-run the migration steps on a bench that is already up to date.
</Option>

<Option flag="--on-failure" placeholder="[prompt|archive|rollback]">
What to do when a bench fails: prompt (ask, the default), archive (set failed benches aside and keep the rest migrated), rollback (revert every bench). A single-bench run always rolls back.
</Option>

<Option flag="--drain/--no-drain" default="true">
Suspend RQ workers and wait for in-flight jobs on every running bench before migrating, and abort if they outlast \[workers].drain_timeout; --no-drain interrupts them instead.
</Option>

<Option flag="--maintenance/--no-maintenance" default="true">
Raise fmx's own maintenance page for every running bench before migrating, and drop it once the bench answers again; --no-maintenance leaves visitors seeing whatever the bench serves mid-migration.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## See also [#see-also]

- [Migrations](/lookup/migrations)