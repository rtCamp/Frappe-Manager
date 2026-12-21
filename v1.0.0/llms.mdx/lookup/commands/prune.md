# fmx prune (/lookup/commands/prune)

## Usage [#usage]

```console
$ fmx prune BENCH [OPTIONS]
```

Reclaim this bench's disk: old deploy releases, old backup sessions, oversized logs

Plan-first: the full plan (every path that would be touched) is printed, then one confirmation covers it; a bare Enter aborts, --yes skips the question, --dry-run stops after the plan. Runs all three categories by default; narrow with --only. Retention comes from the \[prune] table (bench overriding host) and \[switch].keep_releases; flags override for one run. Log rotation copies to &lt;name>.log.&lt;timestamp>.gz and truncates the live file in place, because the writing processes hold it open. Nothing in fmx cleans up on its own: this command (and fmx services prune for the host tier) is the only trigger.

## Examples [#examples]

### See what a prune would remove, without removing it [#see-what-a-prune-would-remove-without-removing-it]

```bash
fmx prune mybench --dry-run
```

### Everything: old releases, old backup sessions, oversized logs [#everything-old-releases-old-backup-sessions-oversized-logs]

Shows the full plan (every path) first, then asks. A bare Enter aborts; type y to proceed, or pass --yes.

```bash
fmx prune mybench
```

### Only rotate the logs [#only-rotate-the-logs]

```bash
fmx prune mybench --only logs
```

### Keep only the last 3 releases [#keep-only-the-last-3-releases]

```bash
fmx prune mybench --only releases --keep-releases 3
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH" required>
Bench to act on.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--only" placeholder="[releases|backups|logs|containers]">
Run only this category (repeatable): releases, backups, logs, containers. Default: all four.
</Option>

<Option flag="--keep, --keep-releases" placeholder="N">
Releases to keep instead of \[switch].keep_releases. Minimum 1: the current release is never pruned.
</Option>

<Option flag="--keep-backups" placeholder="N">
Backup sessions to keep per location instead of \[prune].keep_backup_sessions.
</Option>

<Option flag="--keep-logs" placeholder="N">
Rotated archives to keep per log file instead of \[prune].keep_log_archives.
</Option>

<Option flag="--rotate-over" placeholder="SIZE">
Rotate log files larger than this instead of \[prune].rotate_logs_over.
</Option>

<Option flag="-y, --yes" default="false">
Prune without asking for confirmation.
</Option>

<Option flag="--dry-run" default="false">
Print the plan and exit without deleting anything; never prompts.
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