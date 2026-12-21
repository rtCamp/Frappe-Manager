# Migrations (/lookup/migrations)

This page is the reference for how migrations work. Depending on what you came for:

| What you came for | Where |
|---|---|
| I want to upgrade | [Upgrading fmx with benches already running](/tasks/upgrade-fmx) |
| A migration failed partway | [Recovering from a failed migration](/tasks/recover-a-failed-migration) |
| A command refuses, or says something is behind | [Migration refuses to run](/troubleshoot#migration-refuses-to-run) |
| I have an error message and want the fix | [When something is broken](/troubleshoot) |
| What did each version change | [Migration history](/lookup/migration-history) |
| What does `fmx migrate` take | [fmx migrate](/lookup/commands/migrate), [fmx services migrate](/lookup/commands/services#fmx-services-migrate) |
| Where are the backups | [Backups](/lookup/backups) |
| Why is it built this way | [Upgrades and migrations](/understand/upgrades-and-migrations) |

Two tiers, each version-tracked independently.

## The two tiers [#the-two-tiers]

| Tier | Covers | Migrated by |
|---|---|---|
| Global services & configuration | shared services (`mariadb`, `nginx-proxy`) and `~/frappe/fm_config.toml` | `fmx services migrate` |
| Benches | each bench's `bench_config.toml`, compose files, generated nginx/supervisor config | `fmx migrate BENCH` or `fmx migrate all` |

Both are version-aware: fmx records the version each is migrated to and runs only the migrations newer than that. Catalogue of what each shipped migration changed: [Migration history](/lookup/migration-history).

<Callout type="warn" title="fmx migrate refuses while services are behind">
Never migrates the global services as a side effect, because the services tier performs host-wide cutovers (v1.0.0 renames the addresses benches dial, and moves every bench to `~/frappe/benches`):

```
⛔ fmx's global services & configuration are behind (v0.19.0 < v1.0.0). Run 'fmx services migrate' first.
```
</Callout>

## Every bench command requires a migrated bench [#migration-gate]

| Gate | Behavior |
|---|---|
| Top-level callback, before any subcommand | if global config or the named bench is behind, warns and asks: **Update now** (runs inline, unattended, `--on-failure=rollback`) or **Update later** (exits 1) |
| `check_bench_migration_required`, carried by every command touching a live bench | no prompt: prints `Run: fmx migrate <bench>`, exits 1. Catches benches the callback couldn't resolve from `sys.argv` |

| Skips the callback gate entirely | `list`, `compose`, `self update-images`, `migrate`, `services migrate`, `bake`, `switch`, `prune`, `services prune`, `services ports` |
| Skips the bench half only | `stop`, `delete`, `maintenance` (of these, only `stop`/`delete` carry no in-command check either: the two you can always run against a bench you cannot migrate; `maintenance` still refuses, without the inline offer) |

The two prune commands skip the gate deliberately: why, at [Upgrades and migrations](/understand/upgrades-and-migrations#why-commands-refuse-on-a-behind-bench). `services ports` decides what creating the services will do on a host that may have none yet, so gating it on an unreachable migration would be a dead end.

`fmx services migrate` takes the host lock exclusively: it refuses to start while anything else is running, and every other command is refused while it runs. `fmx migrate` takes that same lock the way an ordinary command does, so it neither blocks the rest of the host nor is blocked by it; only the bench(es) it targets are locked exclusively. Exact refusal messages: [Process locks](/lookup/locks#host).

<Callout type="info" title="Non-interactive runs">
A pending migration under `--non-interactive` fails the command, naming `fmx migrate`. `fmx migrate`/`fmx services migrate` themselves refuse under `--non-interactive` without `--yes`, naming it instead. `--dry-run` is the one form of either that never prompts and always exits 0.
</Callout>

## Version tracking [#version-tracking]

| Scope | File | Key |
|---|---|---|
| Global services & configuration | `~/frappe/fm_config.toml` | `[schema].version` (older `[migration_state]` / `migrated_to` / `system_migrated_to` spellings still read, rewritten on next migration) |
| Per bench | `~/frappe/benches/<bench>/bench_config.toml` | `[schema].version`, `[schema].last_migration_date` (older `[migration_state]` table name and `migrated_to` key still read, rewritten on next migration) |

### Unknown versions refuse [#unknown-version]

| Fact | Detail |
|---|---|
| A missing `[schema]` or unparseable `version` | reads as *unknown* (`0.0.0`) |
| Observation commands | still work |
| Migrating it | refused, naming the file: fmx will not guess, since guessing wrong means replaying migrations against an already-current state |
| Fix | write the real version back by hand (e.g. a bench restored from a partial backup) and re-run |

### Minimum supported version [#minimum-supported-version]

Migrations only reach back to **v0.19.0**. From anything older:

```
Cannot migrate from v0.18.0. Minimum supported version is v0.19.0.
Migration path: v0.18.0 → v0.19.0 → v1.0.0
```

## Running migrations [#running-migrations]

| Command | Does | `--dry-run` |
|---|---|---|
| `fmx services migrate` | migrates shared services + fmx's own config; drains every running bench first (`--no-drain` opts out), maintenance page during the run (`--no-maintenance` opts out); already-current says so, exits 0 | prints the plan card with the step checklist rendered static (every row `·`), then `Dry run: nothing migrated`; already-current prints `✓ Global services & configuration already at vX.Y.Z`; exits 0 either way, never prompts; scriptable "is a migration pending?" probe: check the printed line, not the exit code |
| `fmx migrate BENCH` / `fmx migrate all` | refused while services are behind. Drains the running target, maintenance page for the run (page drops once the bench answers, or stays with a notice if the run stops with the bench down). `--no-drain`/`--no-maintenance` opt out; `--yes` answers the confirmation; `--exclude-bench` (with `all`) leaves named benches alone; `--rerun` re-applies the current release's steps to an already-current target | same probe, per bench, keeping the numbered steps list; an already-current bench prints `BENCH: nothing to migrate (vX.Y.Z)` instead of a plan |

```
migration plan   v0.20.0 → v1.0.0.dev0 · 36 steps · may take a while

scope
  services   fmx configuration, shared services (mariadb, nginx-proxy)

will change
  ssl        fmx's own config file
  config     fmx's own config file
  database   the shared database engine
  proxy      bring the proxy's access-log format up to date
  compose    the shared services compose, containers, networks and volume
  benches    the benches root directory, recorded deploy-dump paths in bench_config.toml, and acme.sh's saved
             Le_Webroot

ssl
  move the global Cloudflare credential into the labelled DNS provider table      fmx's own config file

config
  rename [migration_state] to [schema] in fmx's own config file                   fmx's own config file

database
  engine     10.6 -> 11.8
  backup     258.9 MB
  kept at    /home/frappe/frappe/backups/migrations/09-Dec-26--09-38-05/1.0.0/mariadb-datadir
  if it fails  restore that backup and check the database answers (a fast copy, not an extraction)
  disk       20.9 GB free on /home/frappe/frappe/backups's disk -- 512.0 MB to take the backup now, 864.0 MB still
             free when a rollback runs

compose
  rename the shared services to their engine names (mariadb, nginx-proxy)         the shared services compose,
                                                                                   containers, networks and volume

benches
  move every bench into ~/frappe/benches, the folder that replaces ~/frappe/sites the benches root directory,
                                                                                   recorded deploy-dump paths in
                                                                                   bench_config.toml, and acme.sh's
                                                                                   saved Le_Webroot
  retag and rewrite this bench's compose onto the renamed services, recreating    this bench's compose and running
  its containers                                                                  containers

downtime
  database   every targeted bench -- down while 'back up the shared database, then move its engine to the pinned
             tag' runs
  compose    every targeted bench -- down while 'rename the shared services to their engine names (mariadb,
             nginx-proxy)' runs
  benches    every targeted bench -- down while 'move every bench into ~/frappe/benches, the folder that replaces
             ~/frappe/sites' runs
  benches    every targeted bench -- down while 'retag and rewrite this bench's compose onto the renamed services,
             recreating its containers' runs

if it fails
  on failure  revert everything that ran
              a different outcome is --on-failure's choice, not fixed

docs
  manual     https://opensource.rtcamp.com/Frappe-Manager/reference/migrations/

steps
  1.  move the global Cloudflare credential into the labelled DNS provider table
  2.  rename [migration_state] to [schema] in fmx's own config file
  3.  back up the shared database, then move its engine to the pinned tag (one-way: the datadir is upgraded in
      place; the route back is the pre-upgrade backup)
  4.  bring the proxy's access-log format up to date
  5.  give the proxy the webroot mount and forwarded-proto default new installs get
  6.  convert each domain's shared vhost.d file into ProxyDropins fragments
  7.  rename the shared services to their engine names (mariadb, nginx-proxy)
  8.  move every bench into ~/frappe/benches, the folder that replaces ~/frappe/sites
  9.  retag and rewrite every bench onto the renamed services, starting ones that were running
  10. add the postgres service to the services compose, switched off
  …
  32. rename [migration_state] to [schema] in bench_config.toml
  33. bump the admin-tools Adminer image to 5 with the login plugin
  34. retag and rewrite this bench's compose onto the renamed services, recreating its containers
  35. re-publish a bench's nginx site map for a site just recorded but not yet routed
  36. reconcile a bench's compose-file services against containers docker already created, after this migration's
      own rewrites

Dry run: nothing migrated
```

Captured from a real `fmx services migrate --dry-run`, trimmed: steps 11-31 cut from the numbered list, and the repeated redraws of the pending checklist (the dry run executes nothing, so every redraw of it rendered identically) collapsed to one. `scope` is the only part narrowed to this run: a step only needs its own `does`/`changes` text to print in `will change`/`steps`, not a check that this run will actually reach it, so a services-only run still lists the v1.0.0 release's per-bench rows even though those run as part of the same services-tier migration (`migration_manager/migration_base.py:297`, `commands/migrate.py:230`).

Without `--dry-run`, the same card ends in a prompt instead of that last line:

```
Do you want to proceed?
  yes - Start migration
  no - Abort and revert to previous fmx version (default)
```

Answering `no` prints the `uv tool install frappe-manager==<previous>` command to get back to the CLI you came from.

Full flag list: [`fmx migrate`](/lookup/commands/migrate), [`fmx services migrate`](/lookup/commands/services#fmx-services-migrate).

## What a run looks like [#live-checklist]

Both commands render their steps as a live checklist. The running row is a spinner; every other state freezes to a plain line the moment it happens, so the scrollback keeps every row, in order, whether the run finished, failed midway, or never reached a step:

| Glyph | State | Meaning |
|---|---|---|
| spinner | running | executing now |
| `✔` | done | ran and completed |
| `−` | skipped | the step checked and found no work; always carries its reason, in the generic case `(nothing to do)` |
| `✖` | failed | raised; the failure output continues below the list, and a Ctrl+C freezes the running row the same way |
| `·` | pending | not reached yet; a run that ends early freezes its unreached rows as `·` so the list stays complete |

The skip glyph is U+2212 MINUS SIGN, deliberately not the done checkmark: a no-op rendered as `✔` would claim work that never happened. Whether a step has work is re-derived from disk at the moment it is called, never read from the printed plan, so a step an earlier step already satisfied resolves to `−` even though the plan listed it. Warnings and effect lines print above the moving region and stay in the scrollback.

`fmx services migrate` shows one flat row per planned step, every row visible.

`fmx migrate` shows one row per targeted bench, in the order asked for, labelled `BENCH   vFROM -> vTO`. The bench being migrated expands to its per-release step rows (five in v1.0.0); each freezes above the bench's own line as it completes, and the bench line freezes last as the summary. A parked or busy bench freezes immediately as a one-line `−` with its reason: `busy: held by another command`, or the parked reason's first clause (`parked mid-switch to <image>`). A failed bench freezes `✖` on its running step and its bench line, with the steps it never reached as `·` rows. Past five benches still waiting, the pending tail collapses to one row whose count tracks completion live:

```
 ·  ...and N more benches
```

Four pending rows stay visible above it, so the hidden count is never 1. (`output_manager/rich_output.py`; the glyphs: `output_manager/base.py`.)

The same rows, outcome by outcome, land in the `--json` closing document and on the `--events json` stream: [Driving fmx from a script or an agent](/lookup/scripting).

## A parked bench is skipped, not migrated [#parked-mid-switch]

`fmx migrate all` drops a bench parked mid-`fmx switch` (`[deployments.in_progress]`) from the run instead of migrating it: the generic bench-tier rename step would recreate its containers straight off whatever is on disk, and a parked bench's compose already names the switch's target image while its containers may still be on the switch's FROM image. The summary table marks it instead of migrating it, naming the three ways out:

```
🅿️  mybench.localhost   v1.0.0 (skipped: parked mid-switch to myapp:v3 (started 2025-01-01T00:00:00). Finish it (fmx switch mybench.localhost myapp:v3), go back (fmx switch mybench.localhost --previous), or accept it as-is (fmx switch mybench.localhost --dismiss) before migrating it.)
```

Every other targeted bench still migrates; the run exits 1 because this one was left behind. During the run itself the bench's [checklist row](#live-checklist) freezes at once as `−` with the reason's first clause. The same three options, and what each restores, are at [Recovering a parked switch](/tasks/roll-back-a-release#recovering-a-parked-switch).

## Backups [#backups]

Every migration backs up what it is about to touch, per bench and per version, before that version's steps run; never deleted as a side effect. Layout, restoring by hand, troubleshooting: [fmx's own backups](/lookup/backups#before-a-migration). Version-specific extra artifacts: [Migration history](/lookup/migration-history#version-backups).

### Skipping backups [#skip-backups]

Skips are by KIND: config-file backups are near-free and restore a broken migration's file state; per-site database dumps are slow and large, and the route back when a migration damaged data.

```bash
fmx migrate all --skip-db-backup       # keep the cheap config backups, skip the dumps
fmx migrate all --skip-config-backup   # the reverse
fmx migrate all --skip-backup          # skip both kinds
```

`fmx services migrate` takes the same three flags; there `--skip-db-backup` covers both the pre-upgrade datadir copy and v1.0.0's whole-engine dump.

<Callout type="error" title="No backups means no rollback">
Use these only when taking a backup is genuinely impossible, when backup creation itself is what's failing, or on disposable benches. Prefer `--skip-db-backup` over `--skip-backup`.
</Callout>

<Callout type="info" title="Undeterminable database name">
If fmx cannot work out a bench's database name from `site_config.json`, `bench_config.toml`, or the global service info, it asks whether to continue without a database backup. `--skip-backup`/`--skip-db-backup` answers that in advance.
</Callout>

<Callout type="warn" title="Image-runtime bench: a database dump needs the workspace mount">
A per-site database dump during a migration reaches the host only through the workspace mount; a `--runtime image` bench has none, so the dump fails per site instead of silently skipping it:

```
mybench.localhost: the database dump for mybench.localhost did not reach the host at
~/frappe/benches/mybench.localhost/workspace/frappe-bench/logs/db-mybench.localhost-<date>.sql.
The export ran, so this is a mount problem, not a database one: the frappe container is
not sharing frappe-bench/logs.
```

(`migration_manager/migration_base.py:750-754`.) `--skip-db-backup` is the only way past it on that runtime.
</Callout>

## Failure handling: `--on-failure` [#on-failure]

When a bench's migration raises, fmx restores that bench's backups for the failing version and undoes its bench-level changes before deciding what to do next.

| Value | One bench | `all` |
|---|---|---|
| `prompt` (default) | asks: roll back to pre-migration state, or skip rollback for manual fixing + `fmx migrate <bench>` retry | asks: **archive** the failed benches and keep successful ones migrated, or **revert every bench** |
| `rollback` | rolls back without asking, exits non-zero | reverts every bench, not just the failed one; prints the previous-CLI reinstall command |
| `archive` | not supported: prints a notice and falls through to `prompt`'s single-bench question | each failed bench rolls back to its last successful version and moves to `~/frappe/archived/<bench>/`; successes stay migrated |

```bash
fmx migrate all --yes --on-failure=archive
```

`fmx services migrate --on-failure` defaults to `rollback` and adds `halt` (leave the wreckage exactly as the failure left it, report where the backups are) in place of `archive`; `prompt` asks between the two. There is no `archive` for the host-wide tier.

<Callout type="idea" title="rollback is the automation default">
It is what the inline migration gate uses: the safe default for unattended runs of a single production bench.
</Callout>

## How migrations are selected [#internals]

1. Migration classes come from `migration_manager/migrations/`, filtered by `from_version < migration.version <= current_version`, sorted by version. `from_version` is the lower of the services ledger and the lowest version among targeted benches, so one run catches a bench several releases behind already-current services.
2. For each selected version, ascending: if services are behind, back up then apply that version's service changes; then for each targeted bench in sequence, back up then apply that version's bench changes (skipped if already at or above the version, unless `--rerun`).

Benches are never migrated in parallel. Once a bench has failed, later versions skip it rather than compounding the damage.

**See also:** [Migration history](/lookup/migration-history), [Process locks](/lookup/locks), [fmx's own backups](/lookup/backups), [`fmx migrate`](/lookup/commands/migrate), [Upgrading fmx with benches already running](/tasks/upgrade-fmx)