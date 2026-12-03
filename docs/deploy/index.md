# Deployment

fmx runs a bench in one of two **runtimes**:

| Runtime | What runs | For |
|---|---|---|
| `mount` | your editable workspace, bind-mounted into containers | development |
| `image` | an immutable, pre-built app image (code + venv + assets baked in) | production |

This page covers the image lifecycle: **bake** an image, **deploy** it, **roll back**, keep the release history **pruned**, and how fmx moves traffic without dropping requests.

## Your first deploy

`fmx bake`, `fmx switch`, and `fmx prune` operate on a bench in the **image runtime**, and all three run on the host that owns the bench. This walkthrough assumes you already have one: create it with `fmx create prodbench --runtime image --app-image REPO:TAG` (see [Runtimes](../concepts/runtimes.md) for what that flag pins). After that, every release is a bake and a switch.

1. **Bake the first image:**

    ```bash
    fmx bake mybench
    ```

    A bake produces a **pair**: the app image (`local/mybench:<timestamp>-<git sha>` by default, holding code, venv and assets) and its nginx counterpart `local/mybench-nginx:<same tag>`, the same tag with `-nginx` added to the repo, carrying the built bundles the bench's nginx serves. Only the app image needs naming on the command line; fmx derives the second name and stamps the pairing as an `fm.nginx.image` label on the app image, so the two travel, deploy and prune together.

    If the nginx build (or its push) fails after the app image already built, the pair is half: the app image carries a label naming a companion that was never built. `fmx switch` catches this at fetch time, before anything on the bench changes, by failing to find or pull the companion the label names; re-run the same bake to rebuild both halves under the same ref, or switch with `--nginx-image` naming one that does exist.

2. **Switch onto it.** The deploy pipeline migrates your existing site onto the image, and site data and the database carry over:

    ```bash
    fmx switch mybench local/mybench:<tag>
    ```

3. **Every release after that is bake then switch:**

    ```bash
    fmx bake mybench --app-image local/mybench:v2
    fmx switch mybench local/mybench:v2
    ```

    `--app-image` names the app image the bake produces. Give it a full ref and that's the ref you switch to. Give it a bare repo, or leave it off and let the bench's `image` repo stand, and the bake generates `local/mybench:<timestamp>-<git sha>` and prints it for you to pass along. `--base-image REF` is the other direction: the image this one is built *from*.

    The switch then runs the full pipeline, and you'll see its steps in order: fetch, a pre-flight boot check, the compose re-pin, the migrate decision, the worker drain, the DB dump, the migrate, the swap, a health gate, and finalize. A failure before any site's schema has moved unwinds cleanly and the old stack never stopped serving; once a site starts migrating, a failure instead parks the bench (see [Key properties](#the-switch-pipeline) below).

4. **Verify it:**

    ```bash
    fmx info mybench
    ```

    The **deploys** section lists every release, newest first, with its migrate status and whether a DB dump was taken.

That's the whole loop. The rest of this page explains what happened underneath; the pages linked at the bottom cover [rolling back](rollback.md), [image transports and architectures](transports.md), and [every config key](../reference/configuration.md#deploy-tables).

!!! tip "Baking outside the bench"
    The first image doesn't have to come from `fmx bake` on this host: CI can build and push one (`fmx bake --apps ... --app-image ... --push`), and `fmx create --app-image` points the new bench straight at it. `--app-image` names the release the bench starts on rather than pinning it there. The repo half becomes the bench's `image` key, and the full reference becomes `[deployments].current.app_image`, which every later `fmx switch` rewrites.

## The lifecycle at a glance

```mermaid
flowchart LR
    W[bench workspace / app repos] -->|fmx bake| I[immutable image\nrepo:timestamp-sha]
    I -->|fmx switch IMAGE| R
    R -->|fmx switch --previous| P[previous release]
    R -->|fmx prune / --keep N| H[trimmed history,\ndumps, images]
```

- `fmx bake <bench> [--app-image REF] [--nginx-image REF] [--base-image REF]`: build the image pair only, deploying nothing (prints both images). `--app-image` is the app image produced; `--base-image` is what it's built from, the command-line form of [`[build].base_image`](../reference/configuration.md#deploy-tables).
- `fmx switch <bench> <image>`: deploy an already-built image (no bake).
- `fmx switch <bench> --previous`: roll back (same pipeline pointed backwards, migrate disabled).
- `fmx prune <bench> --only releases`: plan then remove old releases (the bare command also trims backup sessions and rotates logs). It prints the full plan first, then one confirmation covers it: default No, `--yes` skips it, `--dry-run` stops after the plan. Release pruning is also available inline as prompt-free `--keep N` on `fmx switch`: the flag itself is the consent, since you just chose to run the switch.

Every deploy is recorded in the bench's `bench_config.toml` under `[deployments]`: `current` and `previous` releases (each carrying its app and nginx image, deploy timestamp, migrate status and any DB dumps taken), a `history` row per past release, and the timestamp of the last successful deploy. See [every deploy key](../reference/configuration.md#deployments) for the full shape. `fmx info <bench>` shows the whole history in its **deploys** section.

## The switch pipeline

Forward deploys and rollbacks are the *same pipeline* pointed at different images:

```mermaid
flowchart TD
    F[fetch image\npull or verify local] --> PF[pre-flight boot check\none-shot 'bench version']
    PF --> SNAP[snapshot compose\nevery pre-swap abort restores it]
    SNAP --> PIN[re-render compose + workers\npinned to the new image]
    PIN --> M{migrate?}
    M -->|config true| MAINT["maintenance window (see below):\n'drain' here, 'migrate' after DRAIN,\n'never' skipped"]
    M -->|false / --no-migrate| DRAIN
    MAINT --> DRAIN[drain RQ workers]
    DRAIN --> BK[DB dump per backup_db\npath recorded in history]
    BK -->|migrate on| APPSTXT[refresh apps.txt from the new image]
    APPSTXT --> MIG[bench migrate\none-shot new-image container]
    BK -->|migrate off| SWAP
    MIG -->|ok| SWAP{swap}
    MIG -->|fail| PARKED[bench PARKED: maintenance stays on,\nworkers stay suspended, switch\nrecorded in deployments.in_progress]
    SWAP -->|rolling eligible| ROLL[rolling web swap\nminimises dropped requests]
    SWAP -->|else| REC[recreate swap\nbrief blip]
    ROLL --> GATE{health gate}
    REC --> GATE
    GATE -->|healthy| FIN[finalize: refresh apps.txt from image, resume workers,\ninstall new apps, clear cache, maintenance OFF, record release]
    GATE -->|unhealthy, migrated| PARKED
    GATE -->|unhealthy, not migrated| RB[auto-rollback to previous image\nrollback_image, optional rollback_db]
    PARKED -->|three ways out, see Key properties| EXIT[finish it, go back, or dismiss]
```

## The maintenance window

The page does two jobs: it stops writes landing after the backup, which a restore would silently discard, and it stops the queue filling with work old code asked for, which would then run against the new schema. It only matters when the switch has a schema step at all (migrate or `--restore-db`); a `--no-migrate` run with no `--restore-db` never raises it, whatever `[switch].maintenance` says.

`[switch].maintenance` picks where that window sits, and `fmx switch --maintenance drain|migrate|never` overrides it for one run:

```mermaid
flowchart LR
    subgraph D["maintenance = drain  (default)"]
        direction TB
        D1[page UP] --> D2[drain] --> D3[dump] --> D4[migrate] --> D5[swap] --> D6[page DOWN]
    end
    subgraph M["maintenance = migrate"]
        direction TB
        M1[drain<br/>site still serving] --> M2[page UP] --> M3[dump] --> M4[migrate] --> M5[swap] --> M6[page DOWN]
    end
    subgraph N["maintenance = never"]
        direction TB
        N1[drain] --> N2[dump] --> N3[migrate] --> N4[rolling swap<br/>no page at any point]
    end
```

`drain` is today's behaviour and what a non-additive migration should use. `migrate` suits a bench where the drain is the long part: the site keeps serving through it, and only pages right before the backup. `never` is you asserting the migration is additive, which is also what makes the deploy eligible for the [rolling web swap](#the-rolling-web-swap) with no page at all; fmx cannot check that assertion and says so once, naming it cannot check the migration only adds things. `--no-drain` under `migrate` still suspends and interrupts jobs first, while the site serves, then raises the page.

With the default (`drain`) and no `--maintenance` flag, a switch prints nothing extra about the window. Anything else prints one line before the pipeline's own steps, naming the value and where it came from:

```
  Maintenance window: migrate (from [switch].maintenance)
```
```
  Maintenance window: never (this run only); fmx cannot check that this migration only adds things
```

Key properties:

- **Aborts are safe before any site migrates.** Any failure before a site's schema has moved, including one *in* the swap (the swap paths restore their own compose), restores the compose snapshot, clears the maintenance page it raised, and resumes the RQ workers it suspended: a `maintenance_mode`/`pause_scheduler` you set yourself before the switch, or an `fmx jobs pause` hold, is left exactly as you set it. The old stack never stopped serving, a later plain `compose up` can't jump images, and the bench is never left silently processing no background jobs.
- **A stopped bench refuses to migrate.** `fmx switch` checks before touching anything: a bench that is not running and a run that would migrate are refused outright, naming `fmx start BENCH` as the fix, since a schema step needs the bench it's changing to be serving.
- **A failed migrate parks the bench.** Once any site's `bench migrate` has started, a failure or a Ctrl-C leaves the bench **parked**: the maintenance page stays up, RQ workers stay suspended (jobs wait in redis), and `[deployments.in_progress]` records the target image, the image the switch started from, the phase, and each site's migrate status. Three ways out: re-run the same switch (`fmx switch mybench <image>`), go back (`fmx switch mybench --previous --restore-db`), or accept it (`fmx switch mybench --dismiss`). The one exception is `[switch].rollback_db` restoring every touched site's dump: that still unwinds and clears the park like a pre-migrate abort.
- **The DB dump is exact.** It's taken after the workers have drained, and, when a schema step put it up, with requests already on the maintenance page, so restoring it loses nothing that happened before the migrate.
- **Drain and dump aren't migrate-only.** By default workers are drained and the DB dump is taken on every deploy, even with `--no-migrate`. If in-flight jobs don't finish within `[workers].drain_timeout`, the deploy aborts before backup, migrate and swap (workers resumed, old stack still serving), so the dump is never taken while a worker is mid-write. Raise the timeout, re-run with `--no-drain` to suspend immediately and interrupt whatever is running instead of waiting (before migrate when this switch migrates, otherwise when the swap replaces the containers), or set `[workers].drain = false` to skip the suspend entirely and let in-flight jobs die at the swap. The drain is tuned in the [`[workers]` table](../reference/configuration.md#workers), and `backup_db` (including its `"auto"` mode) in the [`[switch]` table](../reference/configuration.md#deploy-tables). An image too old to carry fmx's own drain logic cannot be drained at all; unlike `restart`/`stop`/`update`, which warn and continue undrained, a switch aborts here too, before backup or migrate, since nothing would be keeping jobs off a schema about to change.
- **The maintenance page is instant and verified.** Raising or clearing it reloads the bench's own web process right away, a graceful HUP to gunicorn in prod, a plain supervisor restart of the dev server, instead of waiting out Frappe's 60s per-worker config cache, then polls the site until it answers 503 (the maintenance response, regardless of the page's language or wording) or, once cleared, a normal response, before the step returns; a site that never confirms aborts the switch before anything schema-level runs. On Frappe 16, which serves GETs through `maintenance_mode` by default, raising the page also forces Frappe's own `allow_reads_during_maintenance` to `0` for the window and restores whatever it held before (or removes it, if it was never set) once the page comes down. A `maintenance_mode` an operator switched on themselves, outside this switch, is left alone.
- **Auto-rollback starts workers only once the rolled-back image is healthy.** When the health gate fails a deploy that never migrated, fm re-pins the previous image and waits for ITS OWN health check before resuming workers. If that check also fails, the bench is left with maintenance ON and the worker containers DOWN, job processing stays suspended rather than running against containers nobody has confirmed are serving, with the error naming `fmx logs` to check them and the `set-config` command that clears maintenance once they look healthy.
- **A halt with nothing to roll back to says only what actually happened.** When rollback is unavailable (`[switch].rollback_image = false`) or there's no previous image, a failed health gate on a deploy that never migrated halts outright instead of attempting a rollback: the error names `fmx logs` to check the new containers, `fmx jobs resume BENCH` if background jobs are still suspended (nothing on this path resumes them), and, when a previous image exists, the manual command to switch back to it by hand. It claims maintenance is ON only when this run actually raised it: a `--no-migrate` run halts with the site merely unreachable, not serving a maintenance page it never put up.
- **Leftovers are reported, never repaired.** Every bench-changing command (`fmx start`, `fmx restart`, `fmx update`, `fmx switch`, ...) checks once for background jobs still paused, a `maintenance_mode` flag left on, Frappe's scheduler (`pause_scheduler`) paused with nothing holding it, containers that no longer match their compose file (a real image or setting change; not the label a rolling web swap's surviving containers keep, which fmx recognizes as current), and web/worker processes running different Pythons (a split `fmx update --python` killed between the two can leave), all signs of a kill -9 or crash that didn't clean up after itself, and warns about whatever it finds without touching any of it. `fmx info` lists them under a **leftovers** section and `fmx list` flags the bench; a parked bench (see [Rollback](rollback.md#if-a-switch-is-parked)) shows its own parked warning in their place, since paused jobs and maintenance are deliberate there.
- **A failed nginx start doesn't undo the switch.** If nginx won't come up after the swap, the switch still exits 1, naming the site as not being served; the deploy itself is already committed though: the new image is live, `DEPLOY_OUTCOME` is `succeeded`, it just never prints "Deployed". Recover with `fmx start BENCH` (if that reports a container name conflict, something else is squatting on `fm__BENCH__nginx`; remove it first with `docker rm -f fm__BENCH__nginx`).

## The rolling web swap

When the version overlap is safe, fmx runs old and new web replicas side by side and drains the old before removing it. That minimises dropped requests, about one per swap under continuous load, instead of the recreate blip:

```mermaid
sequenceDiagram
    participant P as global nginx-proxy
    participant ON as old app-nginx
    participant OF as old frappe
    participant NF as new frappe
    participant NN as new app-nginx

    Note over OF: old stack serving
    NF->>NF: scale frappe to 2 (new replica, new image)
    NF-->>NF: container health gate
    NN->>NN: scale nginx to 2 (resolves BOTH frappe replicas)
    NN-->>NN: container health gate
    Note over P,NN: overlap: both versions serve (skew possible, 500s not)
    ON->>ON: docker stop (entrypoint's own graceful quit; SIGKILL after 8s)
    NN->>NN: nginx -s reload (re-resolve upstreams)
    ON->>ON: remove
    OF->>OF: stop old frappe
    NN->>NN: nginx -s reload (drop dead upstream)
    OF->>OF: remove
    NN->>NN: rename survivors to canonical names
    Note over NF,NN: socketio/schedule/workers follow (out of the HTTP path)
```

A socketio or schedule container that fails to come up on the new image during the rolling swap fails the switch, naming the service, rather than reporting success with it missing: it unwinds back to the previous image (or halts, if rollback is unavailable), or parks if a site had already migrated, the same recovery a failed health check uses.
```

The stop then reload then remove order exists because app-nginx resolves its `upstream frappe` once at config load: killing a replica without a reload would leave a dead IP that black-holes connections. "Stop" here is `docker stop -t 8`: the old replica's own entrypoint traps that signal into a graceful `nginx -s quit; wait` (finish in-flight requests, then exit), with Docker sending SIGKILL if it is still up once the 8s grace runs out -- a separate quit issued before this `docker stop` let the replica exit on its own instead, which Docker's restart policy reads as a crash and immediately revives, serving again until the same grace ran out a second time for nothing -- and the swap still hard-fails if the replica is somehow still running once `docker stop` returns, since nothing downstream is safe to run against a replica that may still be serving. Once it is genuinely stopped, fmx waits up to 60s for the front proxy to drop its address from the rendered config it actually serves from, since the proxy only reacts to the container's `die` event, never to the quit alone -- but that wait is confirmation for the log rather than a gate: a request still routed to the stale address now finds a closed port, and the proxy's own retry already sends it to the new replica, so a timeout past 60s just warns and the swap removes the container and finishes anyway.

**When is rolling eligible?** (`--rolling`/`--no-rolling` overrides the rules)

| Situation | Swap |
|---|---|
| no migrate and no DB restore | rolling |
| migrate/restore under ANY `[switch].maintenance` value (`drain`/`migrate` cover it under the page, `never` asserts additive) | rolling |
| `--no-rolling` | recreate |

In every case rolling also needs the old web tier running to swap alongside; when nothing is serving, fmx falls back to the recreate swap even if `--rolling` was passed (with a warning).

Honest caveat: rolling minimises downtime, it doesn't close it. A request can still land on an address the swap just removed, before the shared proxy's own config reload catches up: about one request per swap under continuous load. Nor is it zero-**skew**: during the overlap a request may see old assets with new code, or vice versa. Eligibility guarantees both versions are DB-compatible, so the skew can't 500. For zero request loss, use `--no-rolling` with a maintenance window.

The same engine powers `fmx restart --rolling`: a minimal-downtime web-tier recreate on the *current* image (fresh containers, no release change), with the same request-drop caveat above. It needs an image bench; on a mount bench, web restarts already go through supervisor, which is faster. It also refuses when the compose file is pinned to a different image than the one recorded in `[deployments].current`, since that means a deploy or switch was left mid-flight: finish it with `fmx switch`, or force past it with `fmx restart --recreate`.

## Switch hooks

Every deploy can run your own scripts at fixed points. Hooks live under `[switch.hooks]` (scripts run inside the bench container) and `[switch.hooks.host]` (run on the host that owns the bench), each with the same field names. All are optional and unset by default.

There are two kinds. **Phase hooks** bracket a step and run only if that step runs:

| Hook | Fires | Env it adds |
|---|---|---|
| `before_migrate` | before `bench migrate`; a non-zero exit **aborts the deploy** before any change | none |
| `after_migrate` | after `bench migrate`, on success **and** failure | `MIGRATE_STATUS` (`migrated`/`failed`), `MIGRATE_LOG_FILE`(`_HOST`) |
| `before_restart` | before the container swap; a non-zero exit **aborts the deploy** (parks it if a site has already migrated) | none |
| `after_restart` | after the swap, during finalize; a non-zero exit still lets the deploy **commit** (`DEPLOY_OUTCOME=succeeded`, recorded with `hook_failed`), but the `switch` command itself exits 1 | none |

**The terminal hook** `after_switch` fires **once at the very end, always** (on success and on every failure), carrying how the deploy ended in `DEPLOY_OUTCOME`:

| `DEPLOY_OUTCOME` | What happened | Extra env |
|---|---|---|
| `succeeded` | new image live and recorded | none |
| `rolled_back` | reverted to the previous image | `ROLLBACK_REASON` (`migrate_failed`/`health_check_failed`), `FAILED_IMAGE`, `ROLLBACK_TO_IMAGE` |
| `halted` | the bench parked: any failure or Ctrl-C after a site started migrating, with the new web tier kept if the swap had happened, maintenance on and jobs waiting in redis (see [If a switch is parked](rollback.md#if-a-switch-is-parked)); or, on a deploy that did not migrate, a health gate that failed with nothing to roll back to, claiming maintenance ON only if this run actually raised it | `FAILED_IMAGE` |
| `aborted` | failed before anything changed; the old stack never stopped serving | `FAILED_IMAGE` |

Every hook also gets `SITE_NAME`, `BENCH_PATH` and `DEPLOY_IMAGE` (the image being deployed). `before_migrate` and `before_restart` are gates: a non-zero exit stops the deploy, parking it if a site has already migrated. `after_migrate`, `after_restart` and `after_switch` run at the tail and never block the deploy's own result, but a failing `after_restart` still makes the `switch` command exit 1 and is recorded as `hook_failed`, where a broken `after_migrate`/`after_switch` is simply warned.

The mental model: `before_/after_migrate` and `before_/after_restart` bracket the two things that can go wrong, the **schema change** and the **code swap**, and `after_switch` fires last, telling you the **outcome**.

```toml
[switch.hooks.host]
before_migrate = "notify.sh 'migrating $SITE_NAME'"   # gate: a non-zero exit stops the deploy
after_switch = '''
case "$DEPLOY_OUTCOME" in
  succeeded) notify.sh "$SITE_NAME now on $DEPLOY_IMAGE" ;;
  halted)    page-oncall.sh "$SITE_NAME HALTED on $FAILED_IMAGE" ;;
esac
'''
```

`after_switch` is also where an **external database** fmx doesn't own gets reconciled after a rollback: fmx restores only its own logical dumps, so a managed-DB snapshot restore belongs here. See [Snapshots around a deploy](../guides/external-database.md#snapshots-around-a-deploy).

## Releases, history, and pruning

```bash
fmx info mybench                                  # deploys section: every release, newest first, with migrate status
fmx prune mybench --dry-run                       # plan only, never prompts
fmx prune mybench --keep 3                        # prints the plan, then asks (default: no) before deleting; --yes skips the question
fmx switch mybench local/mybench:<tag> --keep 7   # prune inline after a successful switch, prompt-free: the flag is the consent
```

Pruning splits two concerns:

- **History rows** are audit lines: the newest N are kept (`--keep`, or [`[switch].keep_releases`](../reference/configuration.md#deploy-tables)).
- **Artifacts are refcounted**: a DB dump directory is deleted only when no kept row references it; an image (and its paired `-nginx` assets image) is removed only when neither a kept row nor the protected set (current, previous, seed, base) references it.
- **`fmx prune` is plan-first**: it prints every path it would touch, then one confirmation covers all of it (default No, a bare Enter aborts; `--yes` skips the question, `--dry-run` stops after the plan and never prompts). The inline `--keep N` on `fmx switch` skips that prompt entirely: passing the flag on a switch you already chose to run is the consent.

Nothing a running or rollback-reachable release needs can be pruned.

## Go deeper

<div class="grid cards" markdown>

-   :lucide-list-checks:{ .lg .middle } &nbsp; **[The bake and deploy cycle](cycle.md)**

    ---

    One screen: both flowcharts, and every way a bake or a switch can end.

-   :lucide-undo-2:{ .lg .middle } &nbsp; **[Rollback](rollback.md)**

    ---

    The 3am page: two commands to get back to the previous release, with or without the database.

-   :lucide-truck:{ .lg .middle } &nbsp; **[Transports and platforms](transports.md)**

    ---

    Getting the image to where it runs: registry pulls, airgapped save/load, CI pipelines, and CPU architectures.

-   :lucide-settings-2:{ .lg .middle } &nbsp; **[Configuration](../reference/configuration.md#deploy-tables)**

    ---

    Every `[build]` and `[switch]` key with its default.

</div>
