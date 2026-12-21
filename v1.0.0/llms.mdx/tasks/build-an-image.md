# Building an image (/tasks/build-an-image)

```bash
fmx bake --apps erpnext:version-16 --app-image local/mybench
```

This builds an image **pair**: the app image (code, venv and built assets, tagged `local/mybench:<timestamp>-<git-sha>`) and its nginx companion (`local/mybench-nginx:<same tag>`, the static assets nginx serves). Only the app image needs naming; bake derives the companion's name and stamps the pairing as an `fm.nginx.image` label on the app image, so the two always travel, deploy and prune together.

Bake never touches a running bench. Build from a bench's own apps instead of a standalone list:

```bash
fmx bake mybench --app-image local/mybench:v2
```

## How to tell it worked [#how-to-tell-it-worked]

Bake prints both tags on success and exits 0. The pair now exists on the local Docker daemon (and on the registry too, if you passed `--push`); nothing on any bench has changed. Deploy it with:

```bash
fmx switch prodbench local/mybench:v2
```

or seed a brand new image-runtime bench straight from it with `fmx create prodbench/shop.example.com --runtime image --app-image local/mybench:v2`. See [Deploying an image](/tasks/deploy-an-image).

## Before you run it [#before-you-start]

- An **image-runtime bench refuses to be baked from**: it has no editable workspace, and its apps live inside the image it already runs. Build standalone (`--apps`/`--config`) or from a mount bench instead.
- A standalone bake needs `--apps`/`--config` with no bench named; a bench-mode bake reads that bench's own cloned apps (or, with `--source workspace`, its on-disk code as it stands right now).
- The bench's (or standalone config's) top-level `image` key must be a **bare repository**, no `:tag` or `@digest`: bake always appends its own `<timestamp>-<sha>`, so a pinned value silently produces `repo:tag:<timestamp>-<sha>`. Pass a full reference to `--app-image` instead if you need one built exactly as typed.

## Where the code comes from [#where-the-code-comes-from]

`[build].source` defaults to `provision`, which does **not** read your workspace: for each app it reads the cloned repo's origin URL and current branch, then clones that fresh into the build, same as a brand new `fmx create` would.

<Callout type="warn" title="Uncommitted work is not in the image">
Uncommitted changes and unpushed commits are left out of a `provision` bake entirely. Pass `--source workspace` to snapshot the bench's on-disk code, venv and built assets as they are right now instead.

If an app's origin URL can't be read, bake warns and falls back to baking it by name, which can resolve to a **different** repository than the one checked out on disk. Push your branch and check the warning before trusting a provision bake of local work.
</Callout>

## Baking from a mount bench, deploying to an image bench [#baking-from-a-mount-bench-deploying-to-an-image-bench]

`fmx bake mybench` works on a mount-runtime bench, but `fmx switch mybench ...` **refuses that bench's own image**: runtime is fixed at create time. The mount bench stays your dev bench; the image it bakes deploys onto a separate image-runtime bench:

```bash
fmx bake devbench --app-image local/mybench:v2
fmx switch prodbench local/mybench:v2
```

Bake warns about this before spending build time, and prints the exact `fmx create NAME --runtime image --app-image TAG` command for seeding a brand new image bench from the result.

## Inputs [#inputs]

`--include src` or `--include src:dest`
:   Copies a host path into the image after the app source has populated it (`dest` relative to the bench root, default: the source's basename). Overwrites whatever the app source already put there. Repeatable; persisted as `[build].include`.

`--github-token`
:   A standalone bake needing a private app repo takes this, or reads `GITHUB_TOKEN` from the environment. A bench-mode bake reads whatever credentials the bench's own clones already use.

`--python` / `--node`
:   Standalone bake only: picks the Python and Node versions baked into the image, persisted as `[build].python_version`/`[build].node_version`. Omitted, bake reads the requirement from the apps being baked.

`--config` overlays
:   A bench-mode bake's `--config` overlay merges into that bench's `bench_config.toml` and stays there for every bake after. A standalone bake's `--config` supplies the whole transient config for that one run only; there's no bench to persist it into.

<Callout type="warn" title="Temp files can overflow a tmpfs /tmp">
A bake writes the whole provisioned app tree (several gigabytes for a real app), plus a second copy of the assets for the nginx image, under fmx's own data directory by default, not `/tmp`. On many hosts `/tmp` is a RAM-backed tmpfs sized to a fraction of RAM, and overflows with a misleading disk-quota error even when the disk has plenty of room elsewhere. Set `TMPDIR` yourself to point bake at scratch space of your own.
</Callout>

## If it goes wrong [#how-a-bake-can-end]

| End state | What happens | Exit | What to do |
|---|---|---|---|
| Refused before building | Bench busy, bench not found, an image-runtime bench with no workspace to bake from, a digest/untagged flag, no apps given | 1 or 2 | fix the named input, re-run |
| Provisioning or build failure | Cloning, installing, or the app image's own `buildx` run failed | 1 | nothing is tagged; fix the app, branch or Dockerfile and re-run |
| Half-failed pair | The app image built and tagged fine, but the nginx companion build failed; the app image's label still names a companion that was never built | 1 | re-run the exact same bake (the same `--app-image` ref rebuilds both halves), or bake again then `fmx switch BENCH IMAGE --nginx-image EXISTING` (see [Moving an image to another host](/tasks/move-an-image-to-another-host) for the full half-failed story) |
| Push failure | Either image failed to push; both still exist on the local daemon, the registry may now hold only the app image | 1 | fix the registry login, push by hand, or re-run `fmx bake --push` |
| Success | Pair loaded locally (and pushed, if asked); the bench itself is untouched | 0 | `fmx switch BENCH TAG`, or `fmx create --runtime image --app-image TAG` for a new bench |

## Go deeper [#go-deeper]

<Cards>
<Card title="Deploying an image" href="/tasks/deploy-an-image">
The other half of the job: putting a baked image onto a running bench.
</Card>

<Card title="How a bake works" href="/understand/bake-pipeline">
The bake flowchart, and why the app/nginx pair travels together under one label.
</Card>

<Card title="Moving an image to another host" href="/tasks/move-an-image-to-another-host">
Registry push/pull, airgapped save/load, and cross-architecture bakes.
</Card>

<Card title="Every [build] key" href="/lookup/configuration/deploy">
The full flag and config reference.
</Card>
</Cards>