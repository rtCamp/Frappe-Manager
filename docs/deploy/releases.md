# Releases, history and pruning

This page covers what gets recorded after every switch, and how `fmx prune` trims it back down; see [Deployment](index.md) for the full lifecycle.

Every deploy is recorded in the bench's `bench_config.toml` under `[deployments]`: `current` and `previous` releases (each carrying its app and nginx image, deploy timestamp, migrate status and any DB dumps taken), a `history` row per past release, and the timestamp of the last successful deploy.

The dumps themselves, one directory per release under `backups/deploy-<timestamp>/`, are detailed in [fmx's own backups](../reference/backups.md#before-a-deploy-or-switch).

See [every deploy key](../reference/configuration/state.md#deployments) for the full shape. `fmx info <bench>` shows the whole history in its **deploys** section.

```bash
fmx info mybench                                       # deploys section: every release, newest first, with migrate status
fmx prune mybench --only releases --dry-run            # plan only, never prompts
fmx prune mybench --only releases --keep 3             # prints the plan, then asks (default: no) before deleting; --yes skips the question
fmx switch mybench local/mybench:<tag> --keep 7        # prune inline after a successful switch, prompt-free: the flag is the consent
```

`fmx prune` with no `--only` runs all three categories in one pass: releases, backup sessions and log rotation. `--only releases` narrows it to the one this page covers; see [`commands/prune`](../commands/prune.md) and [the `[prune]` table](../reference/configuration/deploy.md#deploy-tables) for the other two.

Pruning splits two concerns:

- **History rows** are audit lines: the newest N are kept (`--keep`, or [`[switch].keep_releases`](../reference/configuration/deploy.md#deploy-tables)), with a floor of 1: the current release is never pruned, and `--keep 0` is refused (exit 2) rather than silently raised.
- **Artifacts are refcounted**: a DB dump directory is deleted only when no kept row references it; an image (and its paired `-nginx` assets image) is removed only when neither a kept row nor the protected set (current, previous, seed, base) references it.
- **`fmx prune` is plan-first**: it prints every path it would touch, then one confirmation covers all of it (default No, a bare Enter aborts; `--yes` skips the question, `--dry-run` stops after the plan and never prompts). The inline `--keep N` on `fmx switch` skips that prompt entirely: passing the flag on a switch you already chose to run is the consent.

`fmx prune` holds the bench's exclusive lock and runs even on a bench that is behind on `fmx migrate`, deliberately: a full disk is exactly the moment you cannot migrate, so reclaiming space cannot wait for the schema to be caught up.

Nothing a running or rollback-reachable release needs can be pruned.

## Go deeper

<div class="grid cards" markdown>

-   :lucide-workflow:{ .lg .middle } &nbsp; **[How a switch works](pipeline.md)**

    ---

    The switch pipeline step by step, the maintenance window options, and the rolling swap that keeps requests flowing.

-   :lucide-webhook:{ .lg .middle } &nbsp; **[Switch hooks](hooks.md)**

    ---

    Run your own scripts before and after migrate, before and after the swap, and once at the very end.

-   :lucide-ship:{ .lg .middle } &nbsp; **[Deployment](index.md)**

    ---

    Back to the overview: runtimes, your first deploy, and the lifecycle at a glance.

</div>
