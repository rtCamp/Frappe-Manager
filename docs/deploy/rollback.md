# Rollback

The deploy went bad. Here's the way back:

```bash
fmx switch mybench --previous                 # code rollback; migrate disabled automatically
fmx switch mybench --previous --restore-db    # code AND database back together
```

Need to go further back than one release?

```bash
fmx switch mybench local/mybench:<older-tag> --no-migrate   # further than one release
```

`fmx info` lists the images this bench has run. An older image only works if it's still on the daemon: `fmx prune` protects the current and previous images, the seed and base images, and whatever the kept history rows reference, and removes the rest.

Rollbacks run the same [switch pipeline](pipeline.md#the-switch-pipeline) as forward deploys, pointed backwards. The same snapshots and health gate apply; migrate is off by default, so the usual abort-before-migrate safety covers a rollback too. Pass `--migrate` to let a rollback migrate, and the same [parking](#if-a-switch-is-parked) rule applies if that migrate fails.

If that migrate would run this image's OLDER code against a schema a NEWER image already migrated, whether reached via `--previous --migrate` or an explicit older `IMAGE --migrate`, fmx warns and asks before running it.

Frappe has no direction check, so the migrate would sync the schema from the older image's own definitions, reverting type and index changes, and delete doctypes it doesn't know about.

`--allow-backward-migrate` answers that question up front for an unattended run; `--yes` does not, since it only ever answers `--restore-db`; and a run with no terminal to ask on refuses, naming `--allow-backward-migrate` as the fix.

## What the flags do

- **`--previous`** disables migrate for the run: old code must never migrate a newer schema. Override with an explicit `--migrate`. It's exclusive with an explicit IMAGE: pass one or the other.
    - On a parked bench it targets the image the switch started from, not the last completed deploy, and is refused unless combined with `--restore-db`; see [If a switch is parked](#if-a-switch-is-parked).
    - Its nginx companion comes from the deployment's own record (`current.nginx_image`), not the image's `fm.nginx.image` label, so rolling back to a pre-label image still finds the right companion.
- **`--restore-db`** restores the DB dump recorded on the **current** (bad) deploy's own record, and imports it before the swap. A restore is schema-grade, so it runs under the maintenance window like a migrate does.
    - It asks you to type the schema name before importing; `--yes` is the only unattended path, and a run with no terminal to ask on refuses outright rather than guessing.
    - Declining it aborts the deploy: an old dump landing on top of everything written since is exactly the mistake confirmation exists to catch.
    - Rows written after the bad deploy went live are discarded, which is why it's never implicit. It fails up front, before anything is touched, when the current deploy has no recorded dump. Dumps live under `<bench>/backups/deploy-*/`.
    - On a parked bench the dump instead comes from the stuck switch's own record (`[deployments.in_progress].backup_dir`), not a completed deploy's (true whether this run finishes the park with the same image or goes back with `--previous`); it fails up front the same way when none was recorded.
- **`[switch].rollback_db`** is a different restore: fmx's own insurance, not something you pass on the command line. On a failed migrate or health gate it restores every touched site's own pre-migrate dump as part of the automatic rollback.
    - Declining its confirmation (or no terminal to confirm on) warns and carries on **without** the import, rather than stranding the bench the way declining your own `--restore-db` does; the image only rolls back once every touched site was actually restored.
    - It requires `backup_db` to also be on: fmx refuses that combination at config load, since there would be no dump to restore.
- After a rollback, `[deployments].previous.app_image` points at the image you just left. Running `fmx switch --previous` again re-deploys it: rollback of a rollback is a redo, deliberately. On a parked bench nothing has completed yet, so this doesn't apply; `--previous` there goes back to the image the switch started from and clears the park instead.

## If a switch is parked

A failure or a Ctrl-C after any site's migrate has started leaves the bench **parked**: the maintenance page stays up, RQ workers stay suspended (jobs wait in redis), and `[deployments.in_progress]` keeps the target image, the image it started from (`from_image`), the phase, each site's migrate status, and the backup directory.

Three ways out:

- **Finish it.** `fmx switch mybench <image>` with the same image continues the stuck switch; add `--restore-db` to import the park's own pre-migrate dumps before re-running.
    - Finishing also drops the maintenance page and scheduler pause the park itself was holding, restoring whatever `[deployments.in_progress]` recorded was there before the original switch: a `maintenance_mode`/`pause_scheduler` you had set yourself before switching is left as you set it.
- **Go back.** `fmx switch mybench --previous --restore-db` returns to the image the switch started from and restores that switch's own dumps.
- **Accept it.** `fmx switch mybench --dismiss` clears the record, drops the maintenance page it raised and resumes the jobs it suspended, leaving the new image live as is; an `fmx jobs pause` hold of your own stays paused until `fmx jobs resume`. It needs the bench running: on a stopped bench it refuses, naming `fmx start mybench` first.

While parked, a switch to a different image refuses, and `--previous` without `--restore-db` refuses too (old code must not run against a schema it may not match). `fmx info mybench` shows `parked` on the headline plus an **unfinished switch** section with the target image, phase and backup location.

A parked bench is one of two things fmx reports but never fixes for you; the other is **leftovers**: background jobs paused, a `maintenance_mode` flag left on, the scheduler's `pause_scheduler` left on, containers drifted from their compose file, or web/worker processes running different Pythons, all after a kill -9 or crash.

Leftovers are checked by every bench-changing command and shown in `fmx info`'s leftovers section and on `fmx list` (see [Key properties](pipeline.md#the-maintenance-window)).

A parked bench skips that check and shows the warning above instead, since the paused jobs, the maintenance flag and the scheduler pause here are deliberate.


## What to check after

```bash
fmx info mybench
```

- The **deploys** section should show the release you rolled back to as current, with the history intact.
- Hit the site and confirm it serves normally.
