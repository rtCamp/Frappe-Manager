# Recovering from a failed migration (/tasks/recover-a-failed-migration)

A migration that fails does not leave you guessing. fmx records how far it got, keeps the backups it took, and holds a maintenance page over any bench it could not confirm is serving. Work through these in order.

## 1. See what you have and what is still serving [#check-what-is-still-serving]

```bash
fmx list
```

Start here, because every command below takes a bench name and this is what tells you them. It also shows which benches are up, and which are sitting behind a maintenance page.

A bench whose maintenance page is still up was deliberately left that way: fmx does not lower it over a bench it could not confirm. Do not clear it yet. `fmx maintenance disable BENCH` only removes the page, not whatever stopped the bench, and a cleared page over a broken bench serves errors to real visitors.

## 2. Find out where it stopped [#find-out-where-it-stopped]

```bash
fmx migrate all --dry-run        # or a single bench by name
fmx services migrate --dry-run   # the services tier
```

These change nothing and print what is still pending. A bench that shows no pending steps finished; a bench that lists them stopped partway.

Read the run's own last words too. fmx names the bench and the step it stopped on, and `~/frappe/logs/fm.log` holds the full run, including the traceback the terminal dropped.

## 3. Look at why it stopped [#look-at-why-it-stopped]

Most failures are environmental rather than a bug in the migration: a stopped engine, a full disk, an image that could not be fetched, a container that will not come up. These are the tools, roughly in the order they are useful:

```bash
fmx logs <bench>                      # the bench's web server log
fmx logs <bench> --service frappe     # one container's log
fmx compose <bench> ps                # what is actually running, raw docker compose
fmx shell <bench>                     # get inside and look around
fmx info <bench>                      # what fmx believes about this bench
```

fmx's own log of the run is at `~/frappe/logs/fm.log`, and it holds more than the terminal showed, including the traceback.

**Turning that output into a decision.** [When something is broken](/troubleshoot) indexes fmx's actual messages: it takes the line you are looking at and gives the cause and the fix. Search it for the exact wording before guessing, including the refusals that stop a migration before it starts.

`fmx shell` needs the container running, not the site working, so it still gets you in when the site is down. If the container itself will not start, `fmx compose <bench> ps` and `fmx logs <bench> --service <name>` are what tell you why.

### Rebuilding the environment [#rebuilding-the-environment]

If the bench's containers or supervisor config are the problem rather than its data:

```bash
fmx restart <bench> --recreate                   # recreate the containers
fmx update <bench> --reconfigure-supervisor      # rewrite supervisor config
fmx update <bench> --reconfigure-workers         # rewrite the worker set
```

These rebuild configuration and containers, and do not touch the database, so they are safe to try before you consider a rollback.

## 4. Retry [#retry]

Fix what section 3 told you, then run the same command again.

A retry re-runs the whole migration for that version, from its first step. It does not pick up where it died. Versions already recorded as done in the bench's `[schema].version` are skipped, so a host part-way up a chain does not redo the versions it finished, but the one that failed starts over. The steps are written to tolerate that.

```bash
fmx migrate <bench>
```

### When the ledger is wrong: `--rerun` [#rerun]

An ordinary retry does nothing for a bench whose `[schema].version` already names the target, because fmx sees nothing left to do. `--rerun` applies that version's steps anyway:

```bash
fmx migrate <bench> --rerun
```

Reach for it only when you know the recorded version is ahead of reality: a config restored from an older backup after the migration ran, a bench whose files were replaced by hand, or a step whose effect you have confirmed is missing. `fmx migrate <bench> --dry-run` showing nothing pending on a bench you know is not right is the signal.

It re-runs the whole version, not one step, on a bench fmx otherwise considers done. If the bench is genuinely fine, you do not need this.

## 5. Roll back [#roll-back]

**`--on-failure` is decided before a run, not after it.** It says what fmx should do the moment a bench fails during *that* run. It cannot undo a run that has already finished, so there is no "roll back the thing that failed yesterday" flag.

| Value | What it does |
|---|---|
| `prompt` | Asks you, per bench, at the moment of failure. The default |
| `rollback` | Restores the bench from the backup taken before the run |
| `archive` | Sets failed benches aside and keeps the rest migrated |

If you were at the terminal, `prompt` already offered you the rollback and you chose. If you chose to leave it, or the run was unattended with `prompt` and nobody answered, the backup is still on disk and you restore it yourself.

**Find your backup first.** The directories are named `DD-Mon-YY--HH-MM-SS`, which sorts by day-of-month rather than chronologically, so read the dates rather than taking the last line:

```bash
BENCH=mybench
ls -lt ~/frappe/benches/$BENCH/backups/migrations/
```

**Pass `--encryption-key`.** Without it Frappe mints a new one and every secret already encrypted for that site, including stored credentials, becomes permanently unreadable. The key is in the site's `site_config.json` in the same backup:

```bash
BACKUP=~/frappe/benches/$BENCH/backups/migrations/<the-one-you-picked>/1.0.0

fmx stop $BENCH
cp "$BACKUP/bench_config.toml" ~/frappe/benches/$BENCH/
fmx start $BENCH
fmx update $BENCH/<site> --db-file "$BACKUP"/db-<site>.sql.gz --encryption-key <key>
```

Name the site explicitly rather than globbing: a bench serving several sites has a dump per site, and a glob would hand `--db-file` more than one.

**The config you just restored is pre-migration, so fmx now considers this bench behind.** `fmx update` is not exempt from the migration gate, so it will offer to migrate before it restores. Decline that, finish the restore, and decide about migrating afterwards.

Full detail on what each backup holds: [Restoring a migration backup by hand](/lookup/backups#restoring-a-migration-backup-by-hand).

The 1.0.0 database rollback restores the previous engine as well, so a rollback cannot leave a host without a database.

## 6. Set it aside and keep the others [#set-it-aside]

On a host with several benches, one failure should not hold up the rest:

```bash
fmx migrate all --on-failure=archive
```

Archived benches move to `~/frappe/archived`. They are out of the way, not deleted.

To skip a known-bad bench entirely:

```bash
fmx migrate all --exclude-bench <bench>
```

## 7. When the recovery itself fails [#when-the-rollback-fails]

A rollback can fail too, and fmx tells two cases apart because they need different things from you:

```
Rollback incomplete: X could not be restored
Rollback failed: nothing could be restored (X)
```

`X` names the actual thing, the shared database engine or a bench that never came back up, not a generic error. Anything fmx already restored stays restored, so the first message means a partial recovery you finish by hand rather than a host back at square one.

**If the backup itself is the problem.** A dump that is truncated, unreadable or missing is reported as what it is rather than as a failed restore. The migration verifies what it wrote before relying on it, so this is usually caught at backup time and stops the run before anything is touched. If you hit it during a manual restore, [When migration backups misbehave](/lookup/backups#when-migration-backups-misbehave) covers each case.

**If the shared engine is the problem.** A rollback restores the previous database engine, so the host is never left with no database at all. If the engine is down after a failed services migration:

```bash
fmx services start
fmx services info
```

Start it before touching any bench, because a bench cannot migrate or roll back while the engine it talks to is down. If the datadir is parked mid-rollback, fmx refuses to start the engine over it rather than creating an empty one beside your data, and the message names the path it parked.

**If a bench will not come back up at all**, archive it and deal with it separately, rather than leaving a half-migrated bench in the way of the others:

```bash
fmx migrate all --on-failure=archive
```

The backups are still on disk. A migration keeps its newest three sessions and prunes them only after a run succeeds, so a failed run never removes its own safety net:

| What | Where |
|---|---|
| Services-tier backups, taken by `fmx services migrate` | `~/frappe/backups` |
| Bench backups, taken by `fmx migrate`, the ones section 5 restores from | `~/frappe/benches/<bench>/backups/migrations/` |
| Archived benches | `~/frappe/archived` |

## 8. Lower the maintenance page last [#lower-the-maintenance-page]

Once the bench serves again:

```bash
fmx maintenance disable <bench>
```

Do this after the bench is actually working, not before. That is the whole reason fmx leaves it up.

## If you interrupted it yourself [#if-you-interrupted-it]

Ctrl-C is caught rather than killing the run outright. fmx prints `Interrupted mid-migration (Ctrl+C)`, finishes the step it is on where it safely can, and then applies the same `--on-failure` handling. Everything above applies unchanged.

## See also [#see-also]

- [Migrations](/lookup/migrations), for how the tiers, the ledger and the version gate work
- [Backups](/lookup/backups), for what each backup holds and how to restore one by hand
- [When something is broken](/troubleshoot), which indexes fmx's messages by what they say
- [Upgrading fmx with benches already running](/tasks/upgrade-fmx), for the upgrade itself