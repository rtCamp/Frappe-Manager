# Upgrading fmx with benches already running (/tasks/upgrade-fmx)

```bash
fmx self upgrade
fmx services migrate
fmx migrate all
```

Run them in this order, every time. After all three, the installed CLI, the shared services and every bench record the same schema version, and every fmx command works again.

## What this does to your site [#what-this-does]

**Your benches go down.** Command two stops every bench to rename the shared services and move the database engine, and they come back as command three finishes. The engine move is **one-way**: the datadir is upgraded in place, and the route back is the pre-upgrade backup.

**It needs disk.** fmx backs up the shared database before touching it. See the figures for your own host before you pick a maintenance window:

```bash
fmx services migrate --dry-run
```

That prints the plan: which benches go down and for which steps, how much free space there is, and how much the backup will take. It changes nothing.

**If a step fails, keep [Recovering from a failed migration](/tasks/recover-a-failed-migration) open.** It is the walkthrough, and the first thing it tells you is not to clear the maintenance page.

**Your own scripts may break.** Benches move from `~/frappe/sites` to `~/frappe/benches` with no symlink left behind, `FM_*` environment variables are now `FMX_*`, and `--json` output is wrapped so `jq '.[]'` becomes `jq '.result[]'`.

## How to tell it worked [#how-to-tell-it-worked]

- `fmx --version` shows the version you just installed.
- `fmx services migrate --dry-run` prints `✓ Global services & configuration already at vX.Y.Z` instead of a plan.
- `fmx migrate all --dry-run` prints `BENCH: nothing to migrate (vX.Y.Z)` for each bench and exits 0.

## Before you start [#before-you-start]

- Crossing more than one version (say, skipping a few releases)? Read [Migration history](/lookup/migration-history) first. It lists what each version actually changed, including at least one case where an old install silently lost data (TLS configuration written where nothing read it) until the next migration ran.
- Running a dev build, installed with `--branch` or `--dev`? It is already ahead of the latest release on PyPI, so `fmx self upgrade` reports it up to date and leaves it alone. Re-run the install command instead to move it ([The install script](/lookup/installer)).
- Coming from older than v0.19.0? `fmx migrate` only reaches back that far; it refuses and names the required path (v0.19.0, then v1.0.0).
- `fm_config.toml` already claims v1.0.0.dev0 or later, but the compose file still names the pre-rename `global-db` service? `fmx services migrate` runs anyway, after warning: "The ledger says vX.Y.Z, but the compose file still has 'global-db', not 'mariadb': migrating anyway to cut this install over." The stamp this rescues is one a 1.0 dev build wrote about itself, so an ordinary upgrade from 0.20 never sees that warning. The same check runs under `--dry-run`, so the plan prints instead of `already at vX.Y.Z`.

## While it's running [#while-its-running]

`fmx services migrate` can look stalled on a big install. Two different things are slow, and only one scales with your data:

- Upgrading MariaDB's own system tables (`MARIADB_AUTO_UPGRADE`) does not scale with how much Frappe data you have: it touches about 26 fixed `mysql.*` tables and finishes in roughly 30ms, printing `Skipped` for every table that already matches.
- What actually scales with data is InnoDB recovering the copied datadir on first boot of the new engine. That step reports real, shrinking progress: `docker logs fm_mariadb` shows repeated lines like `To recover: N pages`, with `N` falling as it works through them. If that count is moving, the migration is working, not stuck.

fmx watches that same count. It waits about two and a half minutes for the engine to answer, then keeps extending only while the recovery backlog is still shrinking, up to an hour. A database large enough to need the extra time gets it; one that has genuinely stalled does not.

(Measured on a live upgrade by the migrations team.)

## If something goes wrong [#if-something-goes-wrong]

### A step refuses to run [#a-step-refuses-to-run]

- `fmx migrate` refuses outright while the services tier is behind, naming `fmx services migrate` as the fix. It never migrates the services tier for you.
- Most other bench commands refuse too, against a bench that is behind the installed fmx. The inline prompt offers **Update now** (migrates that one bench unattended, with `--on-failure=rollback`) or **Update later** (exits 1).
- A handful of commands skip that gate and still run against a behind bench: `list`, `compose`, `self update-images`, `migrate`, `services migrate`, `bake`, `switch`, `prune`, `services prune`, `services ports`, plus `stop` and `delete`. `maintenance` skips the inline prompt but still refuses.
- Under `--non-interactive`, a pending migration cannot be answered, so the command just fails naming `fmx migrate`. Migrate explicitly before the rest of a CI job.

### A migration step itself fails [#a-migration-step-itself-fails]

Before deciding what happens next, fmx has already restored that bench's config and compose files to their pre-migration state. That is the whole rollback, not half of one: a bench migration rewrites config, compose and containers and never writes to a site's data, so there is no split where the config goes back and the data stays migrated. The per-site SQL dump taken beside it is a precaution against something else going wrong, never a step fmx skipped; it is written straight to disk and never auto-imported, and you can [restore it by hand](/lookup/backups#restoring-a-migration-backup-by-hand) if you need it.

`--on-failure` picks what happens next:

- `prompt` (default): on one bench, asks whether to roll it back or leave it for a manual fix and a retry with `fmx migrate BENCH`. On `all`, asks whether to archive the failed benches (move them to `~/frappe/archived/`) and keep the rest migrated, or revert everyone.
- `rollback`: rolls back without asking, every time. The safe choice for an unattended run against a single production bench.
- `archive`: only meaningful with `all`; rolls back the failed benches and parks them, keeps the rest migrated.

Nothing is deleted as a side effect of any of this; trimming old backup sessions is the separate `fmx prune` / `fmx services prune` commands. Full flag reference: [Migrations](/lookup/migrations#on-failure).

## What each command actually touches [#what-each-command-actually-touches]

`fmx self upgrade` only replaces the CLI binary. `fmx services migrate` brings the shared MariaDB and nginx-proxy plus `fm_config.toml` up to the new schema, and also moves every bench from `~/frappe/sites` to `~/frappe/benches`. The old folder is gone afterwards, with no symlink left behind: anything that names `~/frappe/sites` directly (a cron entry, a logrotate file, a backup script) needs editing by hand. fmx itself keeps reading the old folder until you run this, so the move happens only when you choose to upgrade. `fmx migrate all` then brings every bench's own config up to match. See [Migrations](/lookup/migrations) for how versions are selected and applied, and [Migration history](/lookup/migration-history) for what shipped in each one.

## See also [#see-also]

- [Recovering from a failed migration](/tasks/recover-a-failed-migration), if one stops partway
- [Migrations](/lookup/migrations), for how the two tiers and the version gate work