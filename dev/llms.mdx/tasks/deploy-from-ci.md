# Running a deploy from CI (/tasks/deploy-from-ci)

```bash
# on the runner: no bench needed, just the app list and a ref you chose
fmx bake --apps frappe --apps erpnext:version-16 \
  --app-image ghcr.io/acme/mybench:$GIT_SHA --push

# on the server that owns the bench
ssh prod "fmx switch mybench ghcr.io/acme/mybench:$GIT_SHA"
```

Picking the ref up front means the two halves need nothing from each other but that string: no output parsing, no handoff file. fmx has no special host requirements; it runs anywhere Docker and your SSH keys exist, including a CI runner.

## How to tell it worked [#how-to-tell-it-worked]

```bash
ssh prod "fmx info mybench"
```

shows the new tag as current. `fmx bake --push --json` also reports the pushed digest under `digest` in its JSON result, if a later step wants to pin the switch to that exact digest rather than trust the tag to stay put.

## Before you run it [#before-you-start]

- The **runner** needs Docker and a registry login, nothing else: a bench-less bake (`--apps`/`--config` with no bench name) builds and pushes with no bench, compose project or site involved.
- The **switch target** needs `fmx` already installed; it rewrites that bench's `bench_config.toml` and `docker-compose.yml`, drains its workers and dumps its database, all local filesystem and local daemon work, which is why it runs over plain SSH on the box that owns the bench.
- `ssh host "fmx ..."` runs a non-interactive shell that reads neither `.bashrc` nor `.profile`, so an `fmx` installed by `uv tool install` into `~/.local/bin` is invisible to a bare `fmx` on that connection. Use a full path, or see the action below, which finds it for you.
- **A tag your pipeline rewrites needs `--pull` on the switch.** A switch does not fetch an image whose name is already on the target host, which is what makes a rollback work offline. So a pipeline that pushes `:prod` or `:latest` over itself, rather than a fresh tag per build, deploys the copy already on that host and reports success. Either tag each build with its own ref (the commit sha, which is what the action does by default), or pass `--pull` so the switch fetches the name again.

## Using the GitHub Action [#the-github-action]

`rtCamp/Frappe-Manager` ships an `action.yml` wrapping the two commands above; `phase` picks which half runs: `bake`, `switch`, or `both`.

```yaml
- uses: rtCamp/Frappe-Manager@main
  with:
    phase: both
    image: ghcr.io/acme/mybench
    apps: |
      frappe
      erpnext:version-16
    push: true
    registry-username: ${{ github.actor }}
    registry-password: ${{ secrets.GITHUB_TOKEN }}
    bench: mybench
    ssh-host: prod.example.com
    ssh-user: deploy
    ssh-key: ${{ secrets.DEPLOY_KEY }}
```

`image` is the repository; `tag` is separate and defaults to the short commit sha. The action composes them, so it always knows the exact ref and never reads it back out of fmx's output; the ref it shipped is available afterwards as the `image` output.

It installs `fmx` on the runner from a **git ref**, not PyPI (the released version predates the current bake/switch surface); `fmx-version` takes any branch, tag or sha, and `FMX_VERSION` overrides it without editing the workflow.

On the **switch target** it installs nothing: it checks PATH, then `~/.local/bin`, `/usr/local/bin` and `/usr/bin`, trying `fmx` before the retired `fm` name at each, then runs `--version` on what it found. `fmx-remote-path` names it explicitly when it lives somewhere else. That check runs **before the bake**, deliberately: a bake is minutes of build plus a registry push, and finding out afterwards that the switch can't start wastes all of it.

Set `platform` when the runner and the server differ in architecture (nothing detects the target for you; see [Moving an image to another host](/tasks/move-an-image-to-another-host#platforms-cpu-architectures)). Set `ssh-known-hosts` to pin the host key; left empty, the action falls back to `ssh-keyscan`, which trusts whatever answers on the first connection.

### Config overlays [#config-overlays]

Overlays reach the bake two ways, composing in this order: `config-files` (paths in your checked-out repo, one per line, later files winning), then `config` (a single path, or TOML inline).

```yaml
- uses: rtCamp/Frappe-Manager@main
  with:
    phase: bake
    image: ghcr.io/acme/mybench
    config-files: |
      ci/base.toml
      ci/prod.toml
    config: |
      [build]
      source = "provision"
```

Paths are relative to the workspace, so the job needs `actions/checkout` first; a missing file is reported rather than silently skipped.

### Secrets in a committed config [#secrets-in-a-committed-config]

Every overlay the action passes is run through `FMX_ACTION_*` environment expansion first, so a config file can live in the repo while its secrets live in the environment:

```toml
# ci/prod.toml, committed
[build]
base_image = "ghcr.io/acme/frappe-private:${FMX_ACTION_BASE_TAG}"
```

```yaml
- uses: rtCamp/Frappe-Manager@main
  env:
    FMX_ACTION_BASE_TAG: ${{ vars.BASE_TAG }}
  with:
    image: ghcr.io/acme/mybench
    config-files: ci/prod.toml
```

Three rules, each deliberate:

- Only names starting with `FMX_ACTION_` are substituted, so `$HOME` or `$PATH` inside a config value stays exactly as written.
- A referenced `FMX_ACTION_*` variable that isn't set is an **error**, not an empty string and not the literal text.
- Only the variable **names** are logged, never the values.

Shell default syntax like `${FMX_ACTION_TOKEN:-fallback}` is refused rather than passed through. The expanded result is written to a mode-600 file and fmx is given the path, so the secret never appears in a command line.

## If it goes wrong [#if-it-goes-wrong]

- **The target's fmx can't be found.** The action's pre-flight check fails before the bake runs, so you don't burn build minutes and a registry push on a deploy that can't land. Set `fmx-remote-path`, or install `fmx` on the target first.
- **A `config-files` path doesn't exist.** The action reports it instead of silently skipping it; check the path is relative to the checked-out repo and that `actions/checkout` ran first.
- **An `FMX_ACTION_*` variable is missing.** The action errors rather than substituting an empty string or the literal `${FMX_ACTION_...}` text; a typo would otherwise survive as a literal credential and fail much later and much more confusingly.

## Go deeper [#go-deeper]

<Cards>
<Card title="Building an image" href="/tasks/build-an-image">
Every bake flag the runner half can pass.
</Card>

<Card title="How a bake works" href="/understand/bake-pipeline">
The bake flowchart this runs on the runner, headless.
</Card>

<Card title="Moving an image to another host" href="/tasks/move-an-image-to-another-host">
Registries, airgapped transport, and cross-architecture bakes.
</Card>

<Card title="Deploying an image" href="/tasks/deploy-an-image">
What the switch half actually does on the target.
</Card>
</Cards>