# Running scripts around a deploy (/tasks/run-scripts-around-a-deploy)

```toml
[switch.hooks.host]
before_migrate = "notify.sh 'migrating $SITE_NAME'"
after_switch = '''
case "$DEPLOY_OUTCOME" in
  succeeded) notify.sh "$SITE_NAME now on $DEPLOY_IMAGE" ;;
  halted)    page-oncall.sh "$SITE_NAME HALTED on $FAILED_IMAGE" ;;
esac
'''
```

The next `fmx switch` on this bench runs `notify.sh` right before `bench migrate`, and runs the `case` block once the switch has finished, whatever the outcome.

## How to tell it worked [#how-to-tell-it-worked]

Run a switch and watch for your script's own side effect (the notification sent, the file written). A non-zero exit from a gating hook shows up as the deploy aborting or parking with that script's own stderr in the switch output. `after_migrate`'s `MIGRATE_LOG_FILE`(`_HOST`) names the migrate step's own log on disk if you need the raw output instead.

## Before you write one [#before-you-start]

- `[switch.hooks]` runs **inside the bench container**; `[switch.hooks.host]` runs **on the host** that owns the bench. Both tables take the same field names. All hooks are optional and unset by default.
- Every hook gets `SITE_NAME`, `BENCH_PATH` and `DEPLOY_IMAGE` (the image being deployed), plus whatever its own row below adds.

## Phase hooks [#phase-hooks]

Phase hooks bracket a step and run only if that step runs:

| Hook | Fires | Env it adds |
|---|---|---|
| `before_migrate` | before `bench migrate`; a non-zero exit **aborts the deploy** before any change | none |
| `after_migrate` | after `bench migrate`, on success **and** failure | `MIGRATE_STATUS` (`migrated`/`failed`), `MIGRATE_LOG_FILE`(`_HOST`) |
| `before_restart` | before the container swap; a non-zero exit **aborts the deploy** (parks it if a site has already migrated) | none |
| `after_restart` | after the swap, during finalize; a non-zero exit still lets the deploy **commit** (`DEPLOY_OUTCOME=succeeded`, recorded with `hook_failed`), but the `switch` command itself exits 1 | none |

## The terminal hook [#the-terminal-hook]

`after_switch` fires **once at the very end, always** (success and every failure), carrying how the deploy ended in `DEPLOY_OUTCOME`:

| `DEPLOY_OUTCOME` | What happened | Extra env |
|---|---|---|
| `succeeded` | new image live and recorded | none |
| `rolled_back` | reverted to the previous image | `ROLLBACK_REASON` (`migrate_failed`/`health_check_failed`), `FAILED_IMAGE`, `ROLLBACK_TO_IMAGE` |
| `halted` | parked, or a non-migrating deploy whose health gate failed with nothing to roll back to; maintenance ON only if this run raised it | `FAILED_IMAGE` |
| `aborted` | failed before anything changed; the old stack never stopped serving | `FAILED_IMAGE` |

`after_switch` is also where an **external database** fmx doesn't own gets reconciled after a rollback: fmx restores only its own logical dumps, so a managed-DB snapshot restore belongs here. See [Attaching an external database](/tasks/attach-an-external-database#snapshots-around-a-deploy).

## If it goes wrong [#if-it-goes-wrong]

- A non-zero `before_migrate` stops the deploy before anything changes, so re-running after fixing the hook is exactly like a first try.
- A non-zero `before_restart` on a site that already migrated **parks** the bench instead of aborting cleanly; see [Recovering a parked switch](/tasks/roll-back-a-release#recovering-a-parked-switch).
- A non-zero `after_restart` does not undo anything: the deploy is already live, only the switch command's own exit code and the recorded `hook_failed` tell you the hook misbehaved. Fix the hook; the deploy itself needs nothing redone.

These four points bracket the two things a switch can get wrong, the schema change and the code swap, with `after_switch` reporting the outcome last. See [How the switch pipeline works](/understand/deploy-pipeline#the-two-phases) for where each phase sits in the full sequence.

## Go deeper [#go-deeper]

<Cards>
<Card title="Deploying an image" href="/tasks/deploy-an-image">
The job these hooks attach to.
</Card>

<Card title="Rolling back a release" href="/tasks/roll-back-a-release">
What `ROLLBACK_REASON` and `halted` mean in practice.
</Card>

<Card title="Every [switch.hooks] key" href="/lookup/configuration/deploy">
Full config reference.
</Card>
</Cards>