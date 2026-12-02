# The bake and deploy cycle

Every release to an image-runtime bench is two steps. **`fmx bake`** builds an image **pair**: an app image (code, venv and assets) and a matching nginx companion that serves its static assets, named together by a label so they always travel, deploy and prune together. **`fmx switch`** deploys that pair onto a running bench: it migrates the database and swaps the containers, with the old stack staying up until the new one has proven healthy.

Bake never touches a running bench. Switch never builds anything. This page is a one-screen map of both pipelines and every way each one can end; for the mechanics behind any step see [Deployment](index.md), [Rollback](rollback.md), [Transports and platforms](transports.md) and [every `[build]`/`[switch]` key](../reference/configuration.md#deploy-tables).

## Bake

```mermaid
flowchart TD
    START(["fmx bake [BENCH]"]) --> MODE{bench named?}
    MODE -->|yes| APPS["apps: the bench's cloned repos,\nor --source workspace snapshot"]
    MODE -->|no: standalone| APPS2["apps: --apps / --config"]
    APPS --> PROV[provision or snapshot into a temp tree]
    APPS2 --> PROV
    PROV --> APPIMG["buildx: app image\nlabeled fm.nginx.image=companion"]
    APPIMG -->|build fails| FAIL1[nothing tagged]
    APPIMG -->|Built image ok| NGINX["buildx: nginx companion\nfrom the same assets"]
    NGINX -->|build fails| HALFFAIL["half-failed pair:\napp image tagged, companion missing"]
    NGINX -->|Built image ok| PUSH{"--push?"}
    PUSH -->|no| DONE["Baked image: TAG"]
    PUSH -->|yes| PUSHSTEP[push app image, then companion]
    PUSHSTEP -->|push fails| HALFPUB["half-published pair:\nboth local, registry has only the app image"]
    PUSHSTEP -->|ok| DONE
```

### How a bake can end

| End state | What happens | Exit | What to do |
|---|---|---|---|
| Refused before building | Bench busy, bench not found, an image-runtime bench with no workspace to bake from, a digest/untagged flag, no apps given | 1 or 2 | fix the named input, re-run |
| Provisioning or build failure | Cloning, installing, or the app image's own `buildx` run failed | 1 | nothing is tagged; fix the app/branch/Dockerfile and re-run |
| Half-failed pair | The app image built and tagged fine, but the nginx companion build failed; the app image's label still names a companion that was never built | 1 | re-run the exact same bake (the same `--app-image` ref rebuilds both halves), or bake again then `fmx switch BENCH IMAGE --nginx-image EXISTING` |
| Push failure | Either image failed to push; both still exist on the local daemon, the registry may now hold only the app image | 1 | fix the registry login, push by hand, or re-run `fmx bake --push` |
| Success | Pair loaded locally (and pushed, if asked); the bench itself is untouched | 0 | `fmx switch BENCH TAG`, or `fmx create --runtime image --app-image TAG` for a new bench |

## Switch

```mermaid
flowchart TD
    START(["fmx switch BENCH IMAGE"]) --> GATES{"pre-flight gates:\nbench lock, image runtime,\nredis identity, stopped+migrating,\nparked-bench rules"}
    GATES -->|refused| REFUSED[refused: nothing touched]
    GATES -->|ok| FETCH["fetch image pair\n(refuses a half-failed pair here)"]
    FETCH --> PREBOOT[pre-flight boot check]
    PREBOOT --> SNAP[snapshot compose]
    SNAP --> PIN[re-render + pin to the new image]
    PIN --> MAINT["maintenance ON, if migrating\n(drain: here; migrate: after the job wait;\nnever: no page)"]
    MAINT -->|never confirms| UNWOUND["unwound:\ncompose, maintenance, workers restored"]
    MAINT --> DRAIN[drain RQ workers]
    DRAIN -->|timeout, unreachable, or image too old to drain| UNWOUND
    DRAIN --> BACKUP["DB dump per backup_db"]
    BACKUP -->|dump missing and migrating| UNWOUND
    BACKUP --> REFRESH["refresh apps.txt from the new image"]
    REFRESH --> MIGQ{migrate?}
    MIGQ -->|off| SWAP{swap}
    MIGQ -->|on, ok| SWAP
    MIGQ -->|on, fails| PARKED[PARKED]
    SWAP -->|rolling eligible| ROLL[rolling web swap]
    SWAP -->|else| REC[recreate swap]
    ROLL --> GATE2{health gate}
    REC --> GATE2
    GATE2 -->|healthy| FIN["finalize:\ninstall apps, hooks,\nmaintenance OFF, record"]
    GATE2 -->|schema moved| PARKED
    GATE2 -->|not migrated, rollback available| RB[rolled back]
    GATE2 -->|not migrated, no rollback| HALT[halted]
    FIN -->|nginx fails to start| NGINXDOWN[deployed, nginx down]
    FIN -->|hook fails| HOOKFAIL[deployed, hook failed]
    FIN -->|ok| DEPLOYED[deployed]
    PARKED -->|finish / go back / dismiss| EXIT["see the table below"]
```

### How a switch can end

| End state | What happens | Exit | Recovery |
|---|---|---|---|
| Refused | A pre-flight check stops it before anything changes: bench busy, not an image bench, a redis cache/queue pointed at the same server, a stopped bench asked to migrate, a parked bench blocking a different target, and more | 1 (2 for a usage error) | fix the named cause, re-run |
| Unwound | Something failed after compose was re-pinned and maintenance/draining started, but before any site's schema moved: a drain timeout, an unreachable queue, or a target image too old to carry fmx's own drain logic at all (unlike `restart`/`stop`/`update`, which warn and continue undrained, a switch aborts here too, since nothing would keep jobs off a schema about to change) | 1 | compose, the maintenance page and the workers are all put back; the old stack never stopped serving. Fix the cause, re-run the same switch, or re-run with `--no-drain` to interrupt in-flight jobs instead of waiting on them |
| Parked | A site's migrate had already started when the failure (or Ctrl-C) hit: maintenance page stays up, workers stay suspended, `[deployments.in_progress]` is written to disk | 1 (130 on Ctrl-C) | three ways out: **finish** - `fmx switch BENCH IMAGE`, add `--restore-db` to import the park's own dumps (not a completed deploy's); **go back** - `fmx switch BENCH --previous --restore-db`, which also restores the park's own backup; **dismiss** - `fmx switch BENCH --dismiss` accepts the new image as final, but needs the bench running (refuses with "start it first" on a stopped one) |
| Rolled back | The health gate (or a migrate) failed on a deploy that never left the schema stuck, so fmx re-pins the old image itself and health-gates that before resuming workers | 1 | inspect the failed image with `fmx logs`, retry when ready |
| Halted | The health gate failed with nothing to roll back to (`[switch].rollback_image = false`, or no previous image) | 1 | `fmx logs` to check the new containers; `fmx jobs resume BENCH` if jobs are still suspended; switch back to a known-good image by hand |
| Deployed, nginx down | The new image is live and recorded, but nginx didn't come back up after the swap | 1 | `fmx start BENCH` (if that reports a name conflict, `docker rm -f fm__BENCH__nginx` first) |
| Deployed, hook failed | The new image is live and recorded (`DEPLOY_OUTCOME=succeeded`), but `after_restart` or `after_switch` exited non-zero, recorded as `hook_failed` | 1 | fix the hook; the deploy itself needs nothing redone |
| Deployed | New image live, recorded as current, previous rotated | 0 | - |

## Before you switch

- **Bench running, if you're migrating.** A stopped bench refuses a migrating switch outright; start it first, or pass `--no-migrate` if the release genuinely needs no schema step.
- **What happens to in-flight jobs.** By default fmx waits for them, same as a plain `fmx restart`. `--no-drain` suspends new jobs immediately instead and interrupts whatever is already running: before migrate when this switch migrates (SIGUSR1, then force-stop after `[workers].kill_timeout`), otherwise when the swap replaces the containers; `[workers].drain = false` keeps today's no-suspend-at-all behaviour.
- **When the maintenance page goes up.** `[switch].maintenance` decides it for a migrating switch, and `fmx switch --maintenance` overrides it for one run. `drain` (the default) puts the page up before waiting for jobs, so nothing is written after the backup. `migrate` keeps the site serving while jobs finish and puts the page up just before the backup, so queued jobs may run against the new schema. `never` shows no page and swaps rolling: writes landing after the backup are not in it, so use it only for a migration that only adds things, which fmx cannot check.
- **Backups on.** `[switch].backup_db` (default `true`) takes a DB dump before anything schema-level runs. It's the one thing standing between a bad migrate and a lost deploy, so turning it off needs a real reason, such as a provider snapshot taken in its place (see [Snapshots around a deploy](../guides/external-database.md#snapshots-around-a-deploy)).
- **Rollback settings.** `[switch].rollback_image` and `rollback_db` decide what a failed health gate does: re-pin the old image (and, if `rollback_db`, restore its DB too), or leave the bench halted for you to fix by hand. Know which one you're running with before you need it.
- **What `--previous` does.** It disables migrate for the run (old code must never migrate a newer schema), targets `[deployments].previous` normally or the park's own `from_image` on a parked bench, and is exclusive with naming an image.
- **`--allow-backward-migrate`.** Needed for any unattended run that could migrate an older image's code against a schema a newer one already migrated; fmx otherwise warns and asks, or refuses outright with no terminal to ask on. See [the backward-migrate warning](rollback.md).

**See also:** [Deployment](index.md) for the full pipeline and its key properties, [Rollback](rollback.md) for getting back to a previous release, [Transports and platforms](transports.md) for getting the pair to where it runs, and [every config key](../reference/configuration.md#deploy-tables).
