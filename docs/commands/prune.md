# `fmx prune`

Reclaim this bench's disk: old deploy releases, old backup sessions, oversized logs.

Plan-first: the full plan (every path that would be touched) is printed, then one confirmation covers it; a bare Enter aborts, --yes skips the question, --dry-run stops after the plan. Runs all three categories by default; narrow with --only. Retention comes from the \[prune] table (bench overriding host) and \[switch].keep_releases; flags override for one run. Log rotation copies to <name>.log.<timestamp>.gz and truncates the live file in place, because the writing processes hold it open. Nothing in fmx cleans up on its own: this command (and fmx services prune for the host tier) is the only trigger.

**Usage**:

```console
$ fmx prune BENCH [OPTIONS]
```

**Arguments**:

* `BENCH`: Bench to act on.  [required]

**Options**:

* `--only [releases|backups|logs|containers]`: Run only this category (repeatable): releases, backups, logs, containers. Default: all four.
* `--keep, --keep-releases INTEGER`: Releases to keep instead of \[switch].keep_releases. Minimum 1: the current release is never pruned.
* `--keep-backups INTEGER`: Backup sessions to keep per location instead of \[prune].keep_backup_sessions.
* `--keep-logs INTEGER`: Rotated archives to keep per log file instead of \[prune].keep_log_archives.
* `--rotate-over TEXT`: Rotate log files larger than this (e.g. '500K', '10M') instead of \[prune].rotate_logs_over.
* `-y, --yes`: Prune without asking for confirmation.  [default: false]
* `--dry-run`: Print the plan and exit without deleting anything; never prompts.  [default: false]
* `--json`: Emit this command's result as JSON on clean stdout.  [default: false]
* `--fields TEXT`: Comma-separated keys to keep in the --json result, e.g. --fields name,status. Ignored without --json.

## Examples

### See what a prune would remove, without removing it

```bash
fmx prune mybench --dry-run
```

### Everything: old releases, old backup sessions, oversized logs

Shows the full plan (every path) first, then asks. A bare Enter aborts; type y to proceed, or pass --yes.

```bash
fmx prune mybench
```

### Only rotate the logs

```bash
fmx prune mybench --only logs
```

### Keep only the last 3 releases

```bash
fmx prune mybench --only releases --keep-releases 3
```

## See also

- [Deployment](../deploy/index.md)
