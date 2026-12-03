# Switch hooks

Switch hooks run your own scripts at fixed points in the pipeline described in [Deployment](index.md). Hooks live under `[switch.hooks]` (run inside the bench container) and `[switch.hooks.host]` (run on the host that owns the bench), each with the same field names; all are optional and unset by default.

There are two kinds. **Phase hooks** bracket a step and run only if that step runs:

| Hook | Fires | Env it adds |
|---|---|---|
| `before_migrate` | before `bench migrate`; a non-zero exit **aborts the deploy** before any change | none |
| `after_migrate` | after `bench migrate`, on success **and** failure | `MIGRATE_STATUS` (`migrated`/`failed`), `MIGRATE_LOG_FILE`(`_HOST`) |
| `before_restart` | before the container swap; a non-zero exit **aborts the deploy** (parks it if a site has already migrated) | none |
| `after_restart` | after the swap, during finalize; a non-zero exit still lets the deploy **commit** (`DEPLOY_OUTCOME=succeeded`, recorded with `hook_failed`), but the `switch` command itself exits 1 | none |

`after_migrate`'s `MIGRATE_LOG_FILE`/`_HOST` point at the migrate step's own log, persisted to `<bench>/logs/deploy-migrate-<timestamp>.log` on the host even when the migrate failed, which is the one thing a failure hook usually wants to ship.

**The terminal hook** `after_switch` fires **once at the very end, always** (on success and on every failure), carrying how the deploy ended in `DEPLOY_OUTCOME`:

| `DEPLOY_OUTCOME` | What happened | Extra env |
|---|---|---|
| `succeeded` | new image live and recorded | none |
| `rolled_back` | reverted to the previous image | `ROLLBACK_REASON` (`migrate_failed`/`health_check_failed`), `FAILED_IMAGE`, `ROLLBACK_TO_IMAGE` |
| `halted` | parked: any failure or Ctrl-C after a site started migrating (new web tier kept if the swap had happened, maintenance on, jobs waiting in redis; see [If a switch is parked](rollback.md#if-a-switch-is-parked)).<br><br>Or: a deploy that did not migrate, where a health gate failed with nothing to roll back to; maintenance ON only if this run raised it. | `FAILED_IMAGE` |
| `aborted` | failed before anything changed; the old stack never stopped serving | `FAILED_IMAGE` |

Every hook also gets `SITE_NAME`, `BENCH_PATH` and `DEPLOY_IMAGE` (the image being deployed).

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

## Go deeper

<div class="grid cards" markdown>

-   :lucide-workflow:{ .lg .middle } &nbsp; **[How a switch works](pipeline.md)**

    ---

    The switch pipeline step by step, the maintenance window options, and the rolling swap that keeps requests flowing.

-   :lucide-history:{ .lg .middle } &nbsp; **[Releases, history and pruning](releases.md)**

    ---

    What `fmx info` records after every switch, and how `fmx prune` trims it back down.

-   :lucide-ship:{ .lg .middle } &nbsp; **[Deployment](index.md)**

    ---

    Back to the overview: runtimes, your first deploy, and the lifecycle at a glance.

</div>
