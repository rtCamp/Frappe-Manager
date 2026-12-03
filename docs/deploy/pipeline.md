# How a switch works

This page covers the mechanics behind every `fmx switch`: the pipeline it runs, the maintenance window it may raise, and the rolling swap that moves traffic; start at [Deployment](index.md) if you haven't run your first deploy yet.

## The switch pipeline

Forward deploys and rollbacks are the *same pipeline* pointed at different images:

**Before anything is swapped**, the switch gets the image onto the daemon, pins the compose files to it, and takes the backup. Everything here is reversible: an abort puts the bench back as it was.

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart LR
    F([fetch image pair]) --> PRE["boot check<br/>snapshot, re-pin"]
    PRE --> MAINT["maintenance page<br/>if this run migrates"]
    MAINT --> DRAIN[drain workers] --> BK["DB dump"]
```

**Then the schema and the traffic move**, and from the first site's migrate onwards a failure parks the bench rather than unwinding it:

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart LR
    MIG{migrate?} -->|fails| PARKED(["parked"])
    MIG -->|ok, or skipped| SWAP["swap<br/>rolling or recreate"]
    SWAP --> GATE{health gate}
    GATE -->|healthy| FIN(["deployed"])
    GATE -->|schema moved| PARKED
    GATE -->|nothing migrated| RB(["rolled back"])
```

## The maintenance window

The page does two jobs: it stops writes landing after the backup, which a restore would silently discard, and it stops the queue filling with work old code asked for, which would then run against the new schema. It only matters when the switch has a schema step at all (migrate or `--restore-db`); a `--no-migrate` run with no `--restore-db` never raises it, whatever `[switch].maintenance` says.

`[switch].maintenance` picks where that window sits, and `fmx switch --maintenance drain|migrate|never` overrides it for one run:

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 22, "rankSpacing": 40}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart TB
    subgraph D["maintenance = drain (default)"]
        direction LR
        D1[page UP] --> D2[drain] --> D3[dump] --> D4[migrate] --> D5[swap] --> D6[page DOWN]
    end
    subgraph M["maintenance = migrate"]
        direction LR
        M1["drain<br/>site still serving"] --> M2[page UP] --> M3[dump] --> M4[migrate] --> M5[swap] --> M6[page DOWN]
    end
    subgraph N["maintenance = never"]
        direction LR
        N1[drain] --> N2[dump] --> N3[migrate] --> N4["rolling swap<br/>no page at any point"]
    end
    D ~~~ M ~~~ N
```

`drain` is today's behaviour and what a non-additive migration should use.

`migrate` suits a bench where the drain is the long part: the site keeps serving through it, and only pages right before the backup.

`never` is you asserting the migration is additive, which is also what makes the deploy eligible for the [rolling web swap](#the-rolling-web-swap) with no page at all; fmx cannot check that assertion and says so once, naming it cannot check the migration only adds things.

`--no-drain` under `migrate` still suspends and interrupts jobs first, while the site serves, then raises the page.

With the default (`drain`) and no `--maintenance` flag, a switch prints nothing extra about the window. Anything else prints one line before the pipeline's own steps, naming the value and where it came from:

```
  Maintenance window: migrate (from [switch].maintenance)
```
```
  Maintenance window: never (this run only); fmx cannot check that this migration only adds things
```

Key properties:

- **Aborts are safe before any site migrates.** Any failure before a site's schema has moved, including one *in* the swap (the swap paths restore their own compose), restores the compose snapshot, clears the maintenance page it raised, and resumes the RQ workers it suspended.
    - A `maintenance_mode`/`pause_scheduler` you set yourself before the switch, or an `fmx jobs pause` hold, is left exactly as you set it.
    - The old stack never stopped serving, a later plain `compose up` can't jump images, and the bench is never left silently processing no background jobs.
- **Sites are reconciled against disk before anything is touched.** A `sites/<name>/` directory on disk but missing from `bench_config.toml` is warned about and left unmigrated, since fm never owns it; a site recorded in `bench_config.toml` but missing from disk refuses the whole switch outright, naming `fmx delete BENCH/SITE` to finish what an interrupted removal left behind.
- **A stopped bench refuses to migrate.** `fmx switch` checks before touching anything: a bench that is not running and a run that would migrate are refused outright, naming `fmx start BENCH` as the fix, since a schema step needs the bench it's changing to be serving.
- **A failed migrate parks the bench.** Migrate runs once per SITE, in order, so a failure, a Ctrl-C, or `[switch].migrate_timeout` killing a wedged run can park the bench with some sites migrated and others not.
    - `[switch].migrate_timeout` (default 300s, `0` disables it) is enforced per site; past it a migrate is killed and treated as a failure.
    - A custom `[switch].migrate_command` runs ONCE for the whole bench instead of per site, so a park under it carries no per-site breakdown.
    - See [If a switch is parked](rollback.md#if-a-switch-is-parked) for exactly what gets recorded and the three ways out.
- **The DB dump is exact.** It's taken after the workers have drained, and, when a schema step put it up, with requests already on the maintenance page, so restoring it loses nothing that happened before the migrate.
- **Drain and dump aren't migrate-only.** By default workers are drained and the DB dump is taken on every deploy, even with `--no-migrate`.
    - If in-flight jobs don't finish within `[workers].drain_timeout`, the deploy aborts before backup, migrate and swap (workers resumed, old stack still serving), so the dump is never taken while a worker is mid-write.
    - Raise the timeout, re-run with `--no-drain` to suspend immediately and interrupt whatever is running instead of waiting (before migrate when this switch migrates, otherwise when the swap replaces the containers), or set `[workers].drain = false` to skip the suspend entirely and let in-flight jobs die at the swap.
    - The drain is tuned in the [`[workers]` table](../reference/configuration.md#workers), and `backup_db` (including its `"auto"` mode) in the [`[switch]` table](../reference/configuration.md#deploy-tables).
    - An image too old to carry fmx's own drain logic cannot be drained at all; unlike `restart`/`stop`/`update`, which warn and continue undrained, a switch aborts here too, before backup or migrate, since nothing would be keeping jobs off a schema about to change.
- **The maintenance page is instant and verified.** Raising or clearing it reloads the bench's own web process right away, a graceful HUP to gunicorn in prod, a plain supervisor restart of the dev server, instead of waiting out Frappe's 60s per-worker config cache.
    - It then polls the site until it answers 503 (the maintenance response, regardless of the page's language or wording) or, once cleared, a normal response, before the step returns; a site that never confirms aborts the switch before anything schema-level runs.
    - On Frappe 16, which serves GETs through `maintenance_mode` by default, raising the page also forces Frappe's own `allow_reads_during_maintenance` to `0` for the window and restores whatever it held before (or removes it, if it was never set) once the page comes down.
    - A `maintenance_mode` an operator switched on themselves, outside this switch, is left alone.
- **The health gate has a fixed boot budget.** `[switch].startup_timeout` (default 300s) is the whole startup budget the new container gets to answer healthy, not a per-request timeout; once it runs out the gate treats the container as failed.
- **Auto-rollback starts workers only once the rolled-back image is healthy.** When the health gate fails a deploy that never migrated, fm re-pins the previous image and waits for ITS OWN health check before resuming workers.
    - If that check also fails, the bench is left with maintenance ON and the worker containers DOWN: job processing stays suspended rather than running against containers nobody has confirmed are serving, with the error naming `fmx logs` to check them and the `set-config` command that clears maintenance once they look healthy.
- **A halt with nothing to roll back to says only what actually happened.** When rollback is unavailable (`[switch].rollback_image = false`) or there's no previous image, a failed health gate on a deploy that never migrated halts outright instead of attempting a rollback.
    - The error names `fmx logs` to check the new containers, `fmx jobs resume BENCH` if background jobs are still suspended (nothing on this path resumes them), and, when a previous image exists, the manual command to switch back to it by hand.
    - It claims maintenance is ON only when this run actually raised it: a `--no-migrate` run halts with the site merely unreachable, not serving a maintenance page it never put up.
- **Leftovers are reported, never repaired.** Every bench-changing command checks once for signs of a kill -9 or crash that didn't clean up after itself, and warns about whatever it finds without touching any of it; see [Rollback](rollback.md#if-a-switch-is-parked) for the full list and how a parked bench differs from one.
- **Finalize does more than swap traffic.** It installs apps the image carries that a site is missing (`[switch].install_apps`, default on), and merges `[switch].common_site_config`/`site_config` keys into `common_site_config.json` and every site's `site_config.json`, so config changes shipped with this release land before the next request.
- **A failed nginx start doesn't undo the switch.** If nginx won't come up after the swap, the switch still exits 1, naming the site as not being served; the deploy itself is already committed though: the new image is live, `DEPLOY_OUTCOME` is `succeeded`, it just never prints "Deployed".
    - Recover with `fmx start BENCH` (if that reports a container name conflict, something else is squatting on `fm__BENCH__nginx`; remove it first with `docker rm -f fm__BENCH__nginx`).

## The rolling web swap

When the version overlap is safe, fmx runs old and new web replicas side by side and drains the old before removing it. That minimises dropped requests, about one per swap under continuous load, instead of the recreate blip:

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 46}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart LR
    A(["old stack serving"]) --> B["new replicas up<br/>frappe, then nginx"]
    B --> C["both versions serve<br/>skew possible"]
    C --> D["old replicas stopped<br/>a reload after each"]
    D --> E(["survivors renamed"])
```

Both reloads matter: app-nginx resolves its upstreams once at config load, so a replica removed without a reload leaves a dead address behind.

A socketio or schedule container that fails to come up on the new image during the rolling swap fails the switch, naming the service, rather than reporting success with it missing: it unwinds back to the previous image (or halts, if rollback is unavailable), or parks if a site had already migrated, the same recovery a failed health check uses.

The stop then reload then remove order exists because app-nginx resolves its `upstream frappe` once at config load: killing a replica without a reload would leave a dead IP that black-holes connections.

"Stop" here is `docker stop -t 8`: the old replica's own entrypoint traps that signal into a graceful `nginx -s quit; wait` (finish in-flight requests, then exit), with Docker sending SIGKILL if it is still up once the 8s grace runs out.

The swap still hard-fails if the replica is somehow still running once `docker stop` returns, since nothing downstream is safe to run against a replica that may still be serving.

Once it is genuinely stopped, a slow front-proxy drop past its own internal wait only warns in the log: the proxy's retry already routes to the new replica, so the swap finishes regardless.

**When is rolling eligible?** (`--rolling`/`--no-rolling` overrides the rules)

| Situation | Swap |
|---|---|
| no migrate and no DB restore | rolling |
| migrate/restore under ANY `[switch].maintenance` value (`drain`/`migrate` cover it under the page, `never` asserts additive) | rolling |
| `--no-rolling` | recreate |

In every case rolling also needs the old web tier running to swap alongside; when nothing is serving, fmx falls back to the recreate swap even if `--rolling` was passed (with a warning).

Honest caveat: rolling minimises downtime, it doesn't close it. A request can still land on an address the swap just removed, before the shared proxy's own config reload catches up: about one request per swap under continuous load.

Nor is it zero-**skew**: during the overlap a request may see old assets with new code, or vice versa. Eligibility guarantees both versions are DB-compatible, so the skew can't 500. For zero request loss, use `--no-rolling` with a maintenance window.

The same engine powers `fmx restart --rolling`: a minimal-downtime web-tier recreate on the *current* image (fresh containers, no release change), with the same request-drop caveat above. It needs an image bench; on a mount bench, web restarts already go through supervisor, which is faster.

It also refuses when the compose file is pinned to a different image than the one recorded in `[deployments].current`, since that means a deploy or switch was left mid-flight: finish it with `fmx switch`, or force past it with `fmx restart --recreate`.

## How a switch can end

| End state | What happens | Exit | Recovery |
|---|---|---|---|
| Refused | A pre-flight check stops it before anything changes: bench busy, not an image bench, a redis cache/queue pointed at the same server, a stopped bench asked to migrate, a parked bench blocking a different target, and more | 1 (2 for a usage error) | fix the named cause, re-run |
| Unwound | Something failed after compose was re-pinned and maintenance/draining started, but before any site's schema moved: a drain timeout, an unreachable queue, or a target image too old to carry fmx's own drain logic at all | 1 | compose, the maintenance page and the workers are all put back; the old stack never stopped serving. Fix the cause, re-run the same switch, or re-run with `--no-drain` to interrupt in-flight jobs instead of waiting on them |
| Parked | A site's migrate had already started when the failure (or Ctrl-C) hit: maintenance page stays up, workers stay suspended, `[deployments.in_progress]` is written to disk | 1 (130 on Ctrl-C) | see [If a switch is parked](rollback.md#if-a-switch-is-parked) for the three ways out |
| Rolled back | The health gate (or a migrate) failed on a deploy that never left the schema stuck, so fmx re-pins the old image itself and health-gates that before resuming workers | 1 | inspect the failed image with `fmx logs`, retry when ready |
| Halted | The health gate failed with nothing to roll back to (`[switch].rollback_image = false`, or no previous image) | 1 | `fmx logs` to check the new containers; `fmx jobs resume BENCH` if jobs are still suspended; switch back to a known-good image by hand |
| Deployed, nginx down | The new image is live and recorded, but nginx didn't come back up after the swap | 1 | `fmx start BENCH` (if that reports a name conflict, `docker rm -f fm__BENCH__nginx` first) |
| Deployed, hook failed | The new image is live and recorded (`DEPLOY_OUTCOME=succeeded`), but `after_restart` or `after_switch` exited non-zero, recorded as `hook_failed` | 1 | fix the hook; the deploy itself needs nothing redone |
| Deployed | New image live, recorded as current, previous rotated | 0 | - |

## Go deeper

<div class="grid cards" markdown>

-   :lucide-flame:{ .lg .middle } &nbsp; **[How a bake works](bake.md)**

    ---

    The bake flowchart, every way a bake can end, and where the images this page deploys come from.

-   :lucide-webhook:{ .lg .middle } &nbsp; **[Switch hooks](hooks.md)**

    ---

    Run your own scripts before and after migrate, before and after the swap, and once at the very end.

-   :lucide-history:{ .lg .middle } &nbsp; **[Releases, history and pruning](releases.md)**

    ---

    What `fmx info` records after every switch, and how `fmx prune` trims it back down.

-   :lucide-ship:{ .lg .middle } &nbsp; **[Deployment](index.md)**

    ---

    Back to the overview: runtimes, your first deploy, and the lifecycle at a glance.

</div>
