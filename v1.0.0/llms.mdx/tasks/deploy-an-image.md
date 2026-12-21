# Deploying an image (/tasks/deploy-an-image)

```bash
fmx switch prodbench local/mybench:v2
```

This moves `prodbench` onto the image pair tagged `v2`: fetches it, migrates the schema if the new code needs it, swaps the running containers, and health-gates the result before calling it deployed.

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx info prodbench
```

The **deploys** section lists every release, newest first, with its migrate status and whether a DB dump was taken. The new tag should be `current`, the one you switched from now `previous`.

## Before you run it [#before-you-start]

- The target must already be an **image-runtime bench**, created with `--runtime image` or an earlier `fmx bake` + `fmx switch`. See [Building an image](/tasks/build-an-image) if you don't have one yet, or [Runtimes: mount vs image](/understand/runtimes) for the distinction.
- The bench must be **running**. A stopped bench refuses to migrate outright, naming `fmx start BENCH` as the fix, since a schema step needs the bench it's changing to be serving.
- `--app-image` names the exact ref: give it a full reference and that's what gets deployed; give it a bare repo and bake generates and prints `<repo>:<timestamp>-<git-sha>` for you to pass along here.
- If the image isn't on this daemon yet, see [Moving an image to another host](/tasks/move-an-image-to-another-host) for registry and airgapped transport.
- **What happens to in-flight jobs.** By default the switch waits for them, same as a plain `fmx restart`. `--no-drain` suspends new jobs immediately instead, unlike every other command's `--no-drain`, which skips the suspend outright, because this suspend has to survive until the migrate runs or the swap replaces the containers; it then interrupts whatever was already running. See [Draining and pausing jobs](/understand/draining-and-pausing-jobs).

## Choosing a maintenance window [#choosing-a-maintenance-window]

`fmx switch --maintenance drain|migrate|never` (or `[switch].maintenance`) only matters when this run has a schema step at all (a migrate or `--restore-db`):

- `drain` (default): drain workers, dump, migrate and swap all behind the maintenance page.
- `migrate`: the site keeps serving through the drain, and only pages right before the backup; good when the drain is the long part.
- `never`: asserts the migration is additive, with no page at all; fmx can't check that assertion and says so once.

With the default and no `--maintenance` flag, a switch prints nothing extra about the window; anything else prints one line naming the value and where it came from. See [What a maintenance window costs](/understand/deploy-pipeline#why-theres-a-maintenance-window-at-all) for why each choice exists and what it changes underneath.

Other flags worth knowing for this job: `--no-migrate` skips the schema step entirely, `--no-rolling` forces a full container recreate instead of a rolling swap, and `--keep N` prunes old releases right after a successful switch with no extra prompt (see [Pruning old releases](/tasks/prune-old-releases)).

## If it goes wrong [#how-a-switch-can-end]

| End state | What happens | Exit | Recovery |
|---|---|---|---|
| Refused | A pre-flight check stops it before anything changes: bench busy, not an image bench, a redis cache/queue pointed at the same server, a stopped bench asked to migrate, a parked bench blocking a different target, and more | 1 (2 for a usage error) | fix the named cause, re-run |
| Unwound | Something failed after compose was re-pinned and maintenance/draining started, but before any site's schema moved: a drain timeout, an unreachable queue, or a target image too old to carry fmx's own drain logic at all | 1 | compose, the maintenance page and the workers are all put back; the old stack never stopped serving. Fix the cause and re-run the same switch, or re-run with `--no-drain` to interrupt in-flight jobs instead of waiting on them |
| Parked | A site's migrate had already started when the failure (or Ctrl-C) hit: maintenance page stays up, workers stay suspended, the stuck switch is recorded to disk | 1 (130 on Ctrl-C) | see [Recovering a parked switch](/tasks/roll-back-a-release#recovering-a-parked-switch) for the three ways out |
| Rolled back | The health gate (or a migrate) failed on a deploy that never left the schema stuck, so fmx re-pins the old image itself and health-gates that before resuming workers | 1 | inspect the failed image with `fmx logs`, retry when ready |
| Halted | The health gate failed with nothing to roll back to (`[switch].rollback_image = false`, or no previous image) | 1 | `fmx logs` to check the new containers; `fmx jobs resume BENCH` if jobs are still suspended; switch back to a known-good image by hand |
| Deployed, nginx down | The new image is live and recorded, but nginx didn't come back up after the swap | 1 | `fmx start BENCH` (if that reports a name conflict, `docker rm -f fm__BENCH__nginx` first) |
| Deployed, hook failed | The new image is live and recorded (`DEPLOY_OUTCOME=succeeded`), but `after_restart` or `after_switch` exited non-zero, recorded as `hook_failed` | 1 | fix the hook (see [Running scripts around a deploy](/tasks/run-scripts-around-a-deploy)); the deploy itself needs nothing redone |
| Deployed | New image live, recorded as current, previous rotated | 0 | - |

A target image too old to carry fmx's own drain logic aborts the switch before backup or migrate, unlike `restart`/`stop`/`update`, which warn and continue undrained: nothing would be keeping jobs off a schema about to change.

## Go deeper [#go-deeper]

<Cards>
<Card title="Building an image" href="/tasks/build-an-image">
Produce the image this job deploys.
</Card>

<Card title="Rolling back a release" href="/tasks/roll-back-a-release">
Two commands back to the previous release, and the three ways out of a parked switch.
</Card>

<Card title="Running scripts around a deploy" href="/tasks/run-scripts-around-a-deploy">
Hook your own scripts into migrate, swap and the final outcome.
</Card>

<Card title="How the switch pipeline works" href="/understand/deploy-pipeline#the-two-phases">
Every step in order, and why aborting is safe only before the first migrate.
</Card>

<Card title="The rolling web swap" href="/understand/deploy-pipeline#the-rolling-web-swap">
How fmx moves traffic with (about) one dropped request instead of a blip.
</Card>
</Cards>