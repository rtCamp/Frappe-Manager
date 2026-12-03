# How a bake works

**`fmx bake`** builds an image **pair**: an app image (code, venv and built assets) and a matching nginx companion that serves its static assets, named together by a label so they always travel, deploy and prune together.

Bake never touches a running bench. It either builds standalone, from `--apps`/`--config` with no bench involved, or from a bench's own apps: a mount bench's cloned repos, or a standalone app list.

An image-runtime bench refuses to be baked from at all, since it has no editable workspace and its apps live inside the image it already runs. Build a new image standalone or from a mount bench instead, then deploy it with [`fmx switch`](pipeline.md).

See [How a switch works](pipeline.md) for what deploys this image, [Switch hooks](hooks.md), [Rollback](rollback.md) and [Transports and platforms](transports.md) for getting the pair to where it runs, and [every `[build]` key](../reference/configuration.md#deploy-tables) and [`commands/bake`](../commands/bake.md) for the full flag reference.

```mermaid
%%{init: {"flowchart": {"htmlLabels": true, "useMaxWidth": false, "wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}, "themeVariables": {"fontSize": "15px"}}}%%
flowchart TB
    START(["fmx bake"]) --> MODE{apps from?}
    MODE -->|bench named| APPS["its cloned repos<br/>or --source workspace"]
    MODE -->|standalone| APPS2["--apps / --config"]
    APPS --> PROV[provision a temp tree]
    APPS2 --> PROV
    PROV --> APPIMG["buildx: app image"]
    APPIMG --> NGINX["buildx: nginx companion"]
    NGINX --> PUSH{--push?}
    PUSH -->|no| DONE(["pair on this daemon"])
    PUSH -->|yes| DONE2(["pair pushed"])
```

Every step above can fail, and each failure leaves a different thing behind: the table below is the full set.

## How a bake can end

| End state | What happens | Exit | What to do |
|---|---|---|---|
| Refused before building | Bench busy, bench not found, an image-runtime bench with no workspace to bake from, a digest/untagged flag, no apps given | 1 or 2 | fix the named input, re-run |
| Provisioning or build failure | Cloning, installing, or the app image's own `buildx` run failed | 1 | nothing is tagged; fix the app, branch or Dockerfile and re-run |
| Half-failed pair | The app image built and tagged fine, but the nginx companion build failed; the app image's label still names a companion that was never built | 1 | re-run the exact same bake (the same `--app-image` ref rebuilds both halves), or bake again then `fmx switch BENCH IMAGE --nginx-image EXISTING` (see [Transports and platforms](transports.md) for the full half-failed story) |
| Push failure | Either image failed to push; both still exist on the local daemon, the registry may now hold only the app image | 1 | fix the registry login, push by hand, or re-run `fmx bake --push` |
| Success | Pair loaded locally (and pushed, if asked); the bench itself is untouched | 0 | `fmx switch BENCH TAG`, or `fmx create --runtime image --app-image TAG` for a new bench |

## Where the code comes from

`[build].source` defaults to `provision`, which does not read your workspace at all: for each app it reads the cloned repo's origin URL and current branch and clones **that** fresh into the build, the same as a brand new `fmx create` would.

Uncommitted changes and unpushed commits in the workspace are not in the image unless you pass `--source workspace`, which snapshots the bench's on-disk code, venv and built assets as they are right now.

If an app's origin URL cannot be read, bake warns and falls back to baking it by name instead, which can resolve to a different repository than the one checked out on disk. Push your branch and check the warning before trusting a provision bake of local work.

## Baking from a mount bench, deploying to an image bench

`fmx bake mybench` on a mount-runtime bench works, but `fmx switch mybench ...` refuses that bench's own image: runtime is fixed at create time. The mount bench is where you develop; the image it bakes deploys onto a **separate** image-runtime bench:

```bash
fmx bake devbench --app-image local/mybench:v2
fmx switch prodbench local/mybench:v2
```

Bake warns about this before spending build time and prints the exact `fmx create NAME --runtime image --app-image TAG` command again once the tag exists, for seeding a brand new image bench from it.

## Extra host paths: `--include`

`--include src` or `--include src:dest` copies a host path into the image after the app source has populated it, with `dest` relative to the bench root (default: the source's basename). It overwrites whatever the app source already put there, so use it for files the clone or snapshot would not otherwise carry. Repeatable, and persisted as `[build].include`.

## Private repos: `--github-token`

A standalone bake (no bench name) that needs a private app repo takes `--github-token`, or reads `GITHUB_TOKEN` from the environment. A bench-mode bake reads whatever credentials the bench's own clones already use.

## Overriding the toolchain: `--python` / `--node`

Standalone bake only: `--python` and `--node` pick the Python and Node versions baked into the image, persisted as `[build].python_version` and `[build].node_version`. Omitted, bake reads the requirement from the apps being baked.

## Where bake's temp files go

A bake writes the whole provisioned app tree, several gigabytes for a real app, into a temporary directory, plus a second copy of the assets for the nginx image. That lands under fmx's own data directory by default, not `/tmp`.

On many hosts `/tmp` is a RAM-backed tmpfs sized to a fraction of RAM, and overflows with a misleading disk-quota error even when the disk has plenty of room elsewhere. Set `TMPDIR` yourself to point bake at scratch space of your own instead.

## `--config` overlays: persisted or not

A bench-mode bake's `--config` overlay is merged into that bench's `bench_config.toml` and stays there for every bake after. A standalone bake's `--config` supplies the whole transient config for that one run only; there is no bench to persist it into.

## The image repository must be bare

The bench's (or standalone config's) top-level `image` key names where bake's generated tag goes, and it must be a bare repository with no `:tag` or `@digest` of its own: bake always appends its own `<timestamp>-<sha>`, so a pinned value would silently produce `repo:tag:<timestamp>-<sha>`. Pass a full reference to `--app-image` instead if you need one built exactly as typed.
