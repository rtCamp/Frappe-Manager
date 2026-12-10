# Pruning old releases (/tasks/prune-old-releases)

```bash
# plan only, never prompts
fmx prune mybench --only releases --dry-run

# prints the plan, then asks (default: no) before deleting; --yes skips the question
fmx prune mybench --only releases --keep 3
```

Or fold it into the deploy that creates the newest release:

```bash
# prune inline after a successful switch, prompt-free: the flag is the consent
fmx switch mybench local/mybench:<tag> --keep 7
```

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx info mybench
```

The **deploys** section's history now holds only the kept releases; everything `--dry-run` listed for deletion is gone from disk (images, and any DB dump directory no kept row still references).

## Before you run it [#before-you-start]

- `fmx prune` with no `--only` runs four categories in one pass: releases, backup sessions, log rotation, and leaked `docker compose run` containers (a killed CLI leaks these; compose's own `--rm` is client-side and never gets a turn). `--only releases` narrows it to just the release history this page covers.
- `--keep` (or [`[switch].keep_releases`](/lookup/configuration/deploy)) has a floor of 1: the current release is never pruned, and `--keep 0` is refused outright (exit 2) rather than silently raised to 1.
- `fmx prune` holds the bench's exclusive lock, and runs even on a bench that is behind on `fmx migrate`: why, at [Upgrades and migrations](/understand/upgrades-and-migrations#why-commands-refuse-on-a-behind-bench).

## What actually gets deleted [#what-gets-pruned]

Pruning splits two concerns, and both are protective by default:

- **History rows** are audit lines: `--keep` decides how many of the newest survive.
- **Artifacts are refcounted**: a DB dump directory is deleted only when no kept row references it any more; an image (and its paired `-nginx` assets image) is removed only when neither a kept row, the protected set (current, previous, seed, base images), nor **another bench on the host** references it. An unreadable neighbouring `bench_config.toml` stops all image removal for the run rather than guess which images are safe.

So `--keep 1` can still leave more than one image on disk if the previous or base image is still protected; see the [`[deployments]` key reference](/lookup/configuration/state) for the exact fields each history row and the current/previous records carry.

<Callout type="info" title="Plan first, always">
`fmx prune` prints every path it would touch, then one confirmation covers all of it: default No, a bare Enter aborts. `--yes` skips the question; `--dry-run` stops after the plan and never prompts. The inline `--keep N` on `fmx switch` skips that prompt entirely, since passing the flag on a switch you already chose to run is the consent.
</Callout>

## Go deeper [#go-deeper]

<Cards>
<Card title="Rolling back a release" href="/tasks/roll-back-a-release">
Make sure the image a rollback needs survives pruning.
</Card>

<Card title="Every `[deployments]` key" href="/lookup/configuration/state">
The exact fields a history row, and the current/previous records, carry.
</Card>

<Card title="fmx prune command reference" href="/lookup/commands/prune">
Every flag, including the other three prune categories.
</Card>
</Cards>