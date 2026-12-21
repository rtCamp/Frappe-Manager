# Rolling back a release (/tasks/roll-back-a-release)

```bash
# code rollback; migrate disabled automatically
fmx switch mybench --previous
# code AND database back together
fmx switch mybench --previous --restore-db
```

Need to go further back than one release?

```bash
fmx switch mybench local/mybench:<older-tag> --no-migrate
```

Rollbacks run the exact same [switch pipeline](/understand/deploy-pipeline#the-two-phases) as forward deploys, pointed backwards: the same snapshots and health gate apply.

## How to tell it worked [#what-to-check-after]

```bash
fmx info mybench
```

- The **deploys** section should show the release you rolled back to as current, with the history intact.
- Hit the site and confirm it serves normally.

## Before you run it [#before-you-start]

- `fmx info` lists the images this bench has run. An older image only works if it's still on the daemon: `fmx prune` protects the current and previous images, the seed and base images, and whatever the kept history rows reference, but removes the rest (see [Pruning old releases](/tasks/prune-old-releases)).
- `--previous` is exclusive with an explicit `IMAGE`: pass one or the other.
- On a **parked** bench, `--previous` targets the image the switch started from, not the last completed deploy, and is refused unless combined with `--restore-db`; see [Recovering a parked switch](#recovering-a-parked-switch) below.
- A rollback goes back to the **bytes** that were running, not to whatever a tag means now. Each deploy records the digest of the image it deployed, and a rollback targets `repo@sha256:...` when the daemon still has it. This matters when a release tag moves: CI rebuilding `:prod` over itself leaves the name pointing at something else, and a rollback on the name alone could hand back the very image you are rolling away from.
- When the recorded digest is **gone from this host**, the rollback refuses rather than falling back to the tag, and names two ways forward: the digest, if the registry still has it, or the tag, if you know what it now points at. Both are a single `fmx switch ... --pull`. A bench whose deploys predate this carries no digest and rolls back on the tag exactly as it always did.

## What the flags do [#what-the-flags-do]

- **`--previous`** disables migrate for the run: old code must never migrate a newer schema. Override with an explicit `--migrate`.
    - Its nginx companion comes from the deployment's own record (`current.nginx_image`), not the image's `fm.nginx.image` label, so rolling back to a pre-label image still finds the right companion.
- **`--restore-db`** restores the DB dump recorded on the **current** (bad) deploy's own record, and imports it before the swap. A restore is schema-grade, so it runs under the maintenance window like a migrate does.
    - It asks you to type the schema name before importing; `--yes` is the only unattended path, and a run with no terminal to ask on refuses outright rather than guessing.
    - Declining it aborts the deploy: an old dump landing on top of everything written since is exactly the mistake confirmation exists to catch.
    - It fails up front, before anything is touched, when the current deploy has no recorded dump. Dumps live under `<bench>/backups/deploy-*/` (see [fmx's own backups](/lookup/backups)).
    - On a parked bench the dump comes from the stuck switch's own history, not fmx's own insurance backup of the current (broken) database: if `--restore-db` was asked for at any point in that switch's life, finishing or going back restores that exact requested dump, recorded the moment it was attempted. If `--restore-db` was never asked for at all, an ordinary migrate killed mid-way, it falls back to that insurance backup instead, the switch's own pre-migrate snapshot, which is exactly the good state `--previous` wants to pair with the older code. Either way it fails up front, before anything is touched, when no backup was recorded at all.
    - A park from before fmx could tell these two cases apart has no way to tell which one it is, and refuses rather than guess, naming where to restore from by hand: "mybench's unfinished switch asked to restore an older database, but it was paused by an older fmx that didn't record which backup. Resuming would restore the wrong one, so fmx won't. Restore the backup you want from mybench/backups/deploy-*/ by hand, or cancel the switch: fmx switch mybench --dismiss"
- After a rollback, `[deployments].previous.app_image` points at the image you just left. Running `fmx switch --previous` again re-deploys it: rollback of a rollback is a redo, deliberately.

<Callout type="warn" title="Migrating backward can delete data">
Passing `--migrate` on a rollback (`--previous --migrate`, or an explicit older `IMAGE --migrate`) runs this image's OLDER code against a schema a NEWER image already migrated. Frappe has no direction check, so the migrate syncs the schema from the older image's own definitions, reverting type and index changes and deleting doctypes it doesn't know about.

fmx warns and asks before running it. `--allow-backward-migrate` answers that question up front for an unattended run; `--yes` does **not** (it only ever answers `--restore-db`); a run with no terminal to ask on refuses, naming `--allow-backward-migrate` as the fix.
</Callout>

## Recovering a parked switch [#recovering-a-parked-switch]

A failure or a Ctrl-C after any site's migrate has started leaves the bench **parked**: the maintenance page stays up, RQ workers stay suspended, and the stuck switch (target image, the image it started from, each site's migrate status, the backup directory) is recorded to disk. `fmx info mybench` shows `parked` on the headline plus an unfinished-switch section with the target image, phase and backup location. See [What "parked" means](/understand/rollback-and-parking#why-a-mid-migrate-failure-cant-just-be-undone) for the concept.

Three ways out:

- **Finish it.** `fmx switch mybench <image>` with the same image continues the stuck switch; add `--restore-db` to import the park's own pre-migrate dumps before re-running.
    - Finishing also drops the maintenance page and scheduler pause the park itself was holding, restoring whatever was there before the original switch: a `maintenance_mode`/`pause_scheduler` you had set yourself before switching is left as you set it.
    - Resuming with a `--nginx-image` different from the one the park recorded warns, naming both, then proceeds with the new one: "mybench's unfinished switch recorded nginx image OLD-IMAGE; resuming with NEW-IMAGE instead."
    - Resuming with `--no-migrate` while the park is still partway through `bench migrate` warns that whichever sites it never reached stay half-migrated, naming them: "mybench's paused switch was partway through shop.localhost; with --no-migrate, shop.localhost stays half-migrated". A custom `[switch].migrate_command`, which runs once for the whole bench rather than per site, warns the same way without naming a site: "mybench's paused switch was partway through its migrate command; with --no-migrate, it stays half-migrated."
- **Go back.** `fmx switch mybench --previous --restore-db` returns to the image the switch started from and restores that switch's own dumps.
- **Accept it.** `fmx switch mybench --dismiss` clears the record, drops the maintenance page it raised and resumes the jobs it suspended, leaving the new image live as is. An `fmx jobs pause` hold of your own stays paused until `fmx jobs resume`. It needs the bench running: on a stopped bench it refuses, naming `fmx start mybench` first.

While parked, a switch to a **different** image refuses, and `--previous` without `--restore-db` refuses too: old code must not run against a schema it may not match.

<Callout type="info" title="Parked is not the same as leftovers">
A parked bench is one of two things fmx reports but never fixes for you; the other is **leftovers**, background jobs paused, a `maintenance_mode` flag left on, the scheduler's `pause_scheduler` left on, drifted containers or mismatched Pythons, all left behind by a kill -9 or crash. A parked bench skips the leftovers check and shows the park warning instead, since the paused jobs, the maintenance flag and the scheduler pause are deliberate there. See [What "parked" means](/understand/rollback-and-parking#why-a-mid-migrate-failure-cant-just-be-undone).
</Callout>

## Go deeper [#go-deeper]

<Cards>
<Card title="Deploying an image" href="/tasks/deploy-an-image">
The forward half of the same pipeline, and the full end-state table.
</Card>

<Card title="Pruning old releases" href="/tasks/prune-old-releases">
Keep the images a rollback needs, and trim the rest.
</Card>

<Card title="How the switch pipeline works" href="/understand/deploy-pipeline#the-two-phases">
The mechanics a rollback reuses, pointed backwards.
</Card>

<Card title="What a maintenance window costs" href="/understand/deploy-pipeline#why-theres-a-maintenance-window-at-all">
Why a restore has to run behind the page, and what each window option changes.
</Card>
</Cards>