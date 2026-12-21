# What 'parked' means, and rolling back (/understand/rollback-and-parking)

A rollback runs the same [switch pipeline](/understand/deploy-pipeline) as a forward deploy, just pointed at an older image. Everything that makes a forward deploy safe, the pre-swap snapshot, the health gate, the maintenance window, applies to a rollback too; migrate is simply off by default for one, because old code migrating a newer schema is its own hazard (below).

## Why a mid-migrate failure can't just be undone [#why-a-mid-migrate-failure-cant-just-be-undone]

Everything before a site's schema actually changes is reversible: the switch can restore the compose snapshot, drop whatever maintenance page it raised, and resume whatever it suspended, and the old stack never stopped serving in the meantime.

Once a site's migrate has actually started, that stops being true. There's no code left that both matches the data as it now stands *and* is the code that was running a moment ago. A failure or an interrupt at that point leaves the bench **parked**: the maintenance page stays up, workers stay suspended, and exactly what was in progress, which image, which sites already migrated, where the pre-migrate backup lives, is recorded rather than guessed at. A parked bench isn't broken; it's a switch that stopped partway and is waiting to be told how to finish, which is different from a crash leaving stray state behind with nothing tracking it.

## Why rolling back old code onto a migrated schema is dangerous [#why-rolling-back-old-code-onto-a-migrated-schema-is-dangerous]

Frappe's migrate has no concept of direction: it always syncs the schema to match whatever the running code declares. Rolling back the code without rolling back the schema doesn't skip the migrate safely, it runs the *older* code's definitions against a schema a *newer* release already changed, which reverts type and index changes the newer code made and can delete doctypes the older code has never heard of. That's why a rollback that would do this needs an explicit answer up front, rather than fmx proceeding on the assumption that older code must be the safe direction. By default, a rollback skips migrating at all, so this risk only appears when it's deliberately asked to migrate.

## Why a rollback image needs to still exist to use it [#why-a-rollback-image-needs-to-still-exist-to-use-it]

Rolling back to an image only works if that image's bytes are still on the host. fmx's pruning keeps enough images to make the common rollback-one-release case always available, but a rollback older than that is only possible if nothing has removed the image in the meantime: an image is a fact about the host's disk, not a permanent record fmx can reconstruct on demand.

## Why a parked switch keeps two separate backups [#why-a-parked-switch-keeps-two-separate-backups]

Parking takes a fresh insurance backup of the database exactly as it stands right now, so that going back or dismissing the park never loses whatever was written since the switch started. That backup has nothing to do with `--restore-db`: when a switch is asked to restore an *older* dump, it records that dump's own location separately, the moment the restore is attempted. Conflating the two would resume a `--restore-db` by reading fmx's own insurance copy of the current, broken database, which "restores" the bench onto itself and silently drops the older dump the operator actually asked for. A park recorded before fmx kept the two apart has no way to tell which directory was which, so resuming its `--restore-db` refuses outright rather than guess: see [Recovering a parked switch](/tasks/roll-back-a-release#recovering-a-parked-switch).

## See also [#see-also]

<Cards>
<Card title="How a switch works" href="/understand/deploy-pipeline">
The pipeline this page's failures happen inside.
</Card>

<Card title="Roll back a release" href="/tasks/roll-back-a-release#recovering-a-parked-switch">
The commands: rolling back code, code and database together, or finishing/dismissing a parked switch.
</Card>
</Cards>