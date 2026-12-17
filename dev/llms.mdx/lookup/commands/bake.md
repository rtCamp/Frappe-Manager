# fmx bake (/lookup/commands/bake)

## Usage [#usage]

```console
$ fmx bake BENCH [OPTIONS]
```

Build a bench's apps (or --apps/--config) into an app image for fmx switch or fmx create --runtime image

Baking only builds. The image is always loaded into the local daemon and pushed when asked, but an image-runtime bench keeps serving its current tag until fmx switch deploys the new one. A mount bench cannot switch to a bake at all, since runtime is fixed at create time, so its image is for seeding a new bench with fmx create --runtime image. Each bake also builds the matching &lt;repo>-nginx:&lt;tag> assets image, and a push sends both.

Two modes:

- With a bench name: bakes that bench's apps.
- With --apps or --config and no bench name: builds with no bench, compose project or site.

## Examples [#examples]

### Bake an image from an existing bench [#bake-an-image-from-an-existing-bench]

```bash
fmx bake mybench
```

### Bake into a specific image repository [#bake-into-a-specific-image-repository]

```bash
fmx bake mybench --app-image local/mybench
```

### Bake an exact image reference [#bake-an-exact-image-reference]

A reference that already carries a version is built verbatim; drop it to get a generated :&lt;timestamp>-&lt;sha> instead.

```bash
fmx bake mybench --app-image ghcr.io/acme/mysite:v42 --push
```

### Name the companion assets image too [#name-the-companion-assets-image-too]

Omitted, the companion is &lt;app repository>-nginx carrying the app image's tag. Either way the pair is recorded onto the app image.

```bash
fmx bake mybench --app-image ghcr.io/acme/mysite:v42 \
    --nginx-image ghcr.io/acme/mysite-assets:v42
```

### Pin the base image the build starts FROM [#pin-the-base-image-the-build-starts-from]

--base-image is what the runtime Dockerfile builds FROM, while --app-image is what the bake produces.

```bash
fmx bake mybench --base-image ghcr.io/acme/frappe-custom:v15
```

### Bake exactly what is on disk right now [#bake-exactly-what-is-on-disk-right-now]

```bash
fmx bake mybench --source workspace
```

### Standalone bake, no bench involved [#standalone-bake-no-bench-involved]

```bash
fmx bake --apps erpnext:version-16 --app-image ghcr.io/acme/mysite --push
```

### Standalone bake from a config file [#standalone-bake-from-a-config-file]

The config supplies the image, [[apps]] and [build]; nothing else on disk is needed.

```bash
fmx bake --config ci/build.toml
```

## Arguments [#arguments]

<ArgList>
<Arg name="BENCH">
Bench to bake. Omit for a standalone bake driven by --apps/--config.
</Arg>
</ArgList>

## Options [#options]

<OptionList>
<Option flag="--app-image" placeholder="REPO[:TAG]">
App image to build. A reference carrying a version (ghcr.io/acme/mysite:v42) is built as-is; a bare repository (ghcr.io/acme/mysite) gets a generated :&lt;timestamp>-&lt;sha> tag. Defaults to the bench's configured image.
</Option>

<Option flag="--nginx-image" placeholder="REPO[:TAG]">
Companion assets image to build beside the app image. Defaults to &lt;app repository>-nginx carrying the app image's tag. Whichever is used is recorded onto the app image, so nothing downstream has to work it out from the name.
</Option>

<Option flag="--base-image" placeholder="REPO[:TAG]">
Image the runtime Dockerfile builds FROM. Defaults to \[build].base_image, else fmx's published frappe image for this fmx version.
</Option>

<Option flag="--push/--no-push">
Push the baked image to the registry after building. Defaults to \[build].push, which is off unless set. A bake that does not push still loads the image into the local daemon.
</Option>

<Option flag="--config" placeholder="PATH">
TOML overlay, either a file path or inline TOML. With a bench it is merged into bench_config.toml and stays there; standalone it supplies the whole config. Repeatable; later --config wins.
</Option>

<Option flag="-a, --apps" placeholder="APP:REF...">
Standalone bake only: apps to bake, e.g. erpnext:version-16. Repeatable.
</Option>

<Option flag="--python" placeholder="PYVER">
Standalone bake only: Python version to bake.
</Option>

<Option flag="--node" placeholder="NODEVER">
Standalone bake only: Node version to bake.
</Option>

<Option flag="-t, --github-token" placeholder="TEXT">
Standalone bake only: GitHub token for private app repos (or use GITHUB_TOKEN env var).
</Option>

<Option flag="--source" placeholder="[provision|workspace]">
Where app code comes from: 'provision' (default) clones and installs fresh, 'workspace' snapshots the bench's current on-disk workspace (bench mode only).
</Option>

<Option flag="--include" placeholder="SRC[:DEST]">
Host path to copy into the image; dest defaults to the src basename. Overwrites whatever the app source put there. Repeatable.
</Option>

<Option flag="--json" default="false">
Emit this command's result as JSON on clean stdout.
</Option>

<Option flag="--fields" placeholder="FIELD...">
Keys to keep in the --json result, comma-separated or repeated, e.g. --fields name,status. Ignored without --json.
</Option>
</OptionList>

## See also [#see-also]

- [Deployment](/lookup/configuration/deploy)