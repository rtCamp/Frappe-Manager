# Deployment

fmx runs a bench in one of two **runtimes**:

| Runtime | What runs | For |
|---|---|---|
| `mount` | your editable workspace, bind-mounted into containers | development |
| `image` | an immutable, pre-built app image (code + venv + assets baked in) | production |

This page covers the image lifecycle: **bake** an image, **deploy** it, **roll back**, keep the release history **pruned**, and how fmx moves traffic without dropping requests.

## Your first deploy

**Bake** and **switch** normally address two different benches. `fmx bake` builds an image, standalone (no bench at all) or from a bench's own apps; `fmx switch` deploys an already-built image onto a bench already running in the **image runtime**. The first image has to exist before that bench can, so the first deploy is three commands, not two.

Before anything else: `[build].source` defaults to `provision`, which clones each app **fresh from its own origin URL at its current branch**, the same as a brand new `fmx create` would. It does not read your workspace. Uncommitted changes and unpushed commits are not in the image unless you bake with `--source workspace`. See [How a bake works](bake.md) for the full story.

1. **Bake the first image.** No bench needed yet:

    ```bash
    fmx bake --apps erpnext:version-16 --app-image local/mybench
    ```

    A bake produces a **pair**: the app image (`local/mybench:<timestamp>-<git sha>`, holding code, venv and assets) and its nginx counterpart `local/mybench-nginx:<same tag>`, carrying the built bundles the bench's nginx serves.

    Only the app image needs naming; fmx derives the second name and stamps the pairing as an `fm.nginx.image` label on the app image, so the two travel, deploy and prune together.

    A half-failed pair (nginx build or push failed after the app image already built) is caught by `fmx switch` at fetch time, before anything on a bench changes; see [Transports and platforms](transports.md#transports-getting-the-image-to-where-it-runs) for the recovery.

    Already have a mount bench with the code you want baked? `fmx bake mybench` builds from it instead, but `fmx switch mybench ...` will refuse that bench's own image: runtime is fixed at create time. The mount bench stays your dev bench; the image it bakes deploys onto a separate image bench, below.

2. **Create the image bench from it:**

    ```bash
    fmx create prodbench --runtime image --app-image local/mybench:<tag>
    ```

    `--app-image` is the exact tag bake just printed (see [Runtimes](../concepts/runtimes.md) for what the flag pins). The bench starts already running that image; nothing to switch yet.

3. **Every release after that is bake then switch**, and they still address different benches: bake from a standalone app list or your mount bench, switch the image bench onto the result:

    ```bash
    fmx bake --apps erpnext:version-16 --app-image local/mybench:v2
    fmx switch prodbench local/mybench:v2
    ```

    `--app-image` names the app image the bake produces. Give it a full ref and that's the ref you switch to. Give it a bare repo and the bake generates `<repo>:<timestamp>-<git sha>` and prints it for you to pass along. `--base-image REF` is the other direction: the image this one is built *from*.

    The switch then runs the full pipeline, and you'll see its steps in order: fetch, a pre-flight boot check, the compose re-pin, the migrate decision, the worker drain, the DB dump, the migrate, the swap, a health gate, and finalize.

    A failure before any site's schema has moved unwinds cleanly and the old stack never stopped serving; once a site starts migrating, a failure instead parks the bench (see [Key properties](pipeline.md#the-maintenance-window) below).

4. **Verify it:**

    ```bash
    fmx info prodbench
    ```

    The **deploys** section lists every release, newest first, with its migrate status and whether a DB dump was taken.

That's the whole loop. The rest of this page gives you the lifecycle at a glance.

The pages linked at the bottom cover [how a bake works](bake.md), [how a switch works underneath](pipeline.md), [switch hooks](hooks.md), [releases, history and pruning](releases.md), [rolling back](rollback.md), [image transports and architectures](transports.md), and [every config key](../reference/configuration.md#deploy-tables).

!!! tip "Baking outside the bench"
    The first image doesn't have to come from `fmx bake` on this host: CI can build and push one (`fmx bake --apps ... --app-image ... --push`), and `fmx create --app-image` points the new bench straight at it.

    `--app-image` names the release the bench starts on rather than pinning it there. The repo half becomes the bench's `image` key, and the full reference becomes `[deployments].current.app_image`, which every later `fmx switch` rewrites.

## The lifecycle at a glance

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 50}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart LR
    W[bench workspace<br/>or app repos] -->|bake| I["immutable image"]
    I -->|switch IMAGE| R([the running release])
    R -->|switch --previous| P[previous release]
    R -->|"prune, or --keep N"| H["trimmed history,<br/>dumps and images"]
```

- `fmx bake [<bench>] [--app-image REF] [--nginx-image REF] [--base-image REF]`: build the image pair only, deploying nothing (prints both images). An image-runtime bench refuses to be baked from; see [How a bake works](bake.md).
    - `--app-image` is the app image produced; `--base-image` is what it's built from, the command-line form of [`[build].base_image`](../reference/configuration.md#deploy-tables).

## Go deeper

<div class="grid cards" markdown>

-   :lucide-workflow:{ .lg .middle } &nbsp; **[How a switch works](pipeline.md)**

    ---

    The switch pipeline step by step, the maintenance window options, and the rolling swap that keeps requests flowing.

-   :lucide-webhook:{ .lg .middle } &nbsp; **[Switch hooks](hooks.md)**

    ---

    Run your own scripts before and after migrate, before and after the swap, and once at the very end.

-   :lucide-history:{ .lg .middle } &nbsp; **[Releases, history and pruning](releases.md)**

    ---

    What `fmx info` records after every switch, and how `fmx prune` trims it back down.

-   :lucide-flame:{ .lg .middle } &nbsp; **[How a bake works](bake.md)**

    ---

    The bake flowchart, every way a bake can end, and the facts the walkthrough above leans on.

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
