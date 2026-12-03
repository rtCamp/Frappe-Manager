# Running fmx in CI

fmx has no special host requirements: it runs anywhere Docker and your SSH keys exist, including a CI runner. For GitHub Actions there's an action in this repository that wraps the two commands below; the raw shape is worth reading first, because the action is only those commands with the arguments filled in.

The shape is the same two commands, split across two machines. Bake and push on the runner, then run the switch on the server that owns the bench:

```bash
# on the runner: no bench needed, just the app list and a ref you chose
fmx bake --apps frappe --apps erpnext:version-16 --app-image ghcr.io/acme/mybench:$GIT_SHA --push

# on the server that owns the bench
ssh prod "fmx switch mybench ghcr.io/acme/mybench:$GIT_SHA"
```

Because you picked the ref up front, the two halves need nothing from each other but that string: no output parsing, no handoff file.

`fmx bake --push --json` reports the pushed digest it just produced, under `digest` in its JSON result. A pipeline wanting to pin the switch to that exact digest rather than the tag can read it from there instead of trusting the tag to stay put.

The bench-less bake (`--apps` or `--config` with no bench name) builds and pushes without any bench, compose project or site on the runner, so the runner needs Docker and a registry login and nothing else.

The switch half has to run where the bench lives: it rewrites that bench's `bench_config.toml` and `docker-compose.yml`, drains its workers, dumps its database into the bench's `backups/` directory and moves its traffic. All of that is local filesystem and local daemon work, which is why the target runs fmx itself over plain SSH.

## The GitHub Action

`rtCamp/Frappe-Manager` ships an `action.yml` that runs exactly those two halves. `phase` picks which: `bake`, `switch`, or `both`.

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

`image` is the repository, and `tag` is separate, defaulting to the short commit sha. The action composes them, so it always knows the exact ref and never reads it back out of fmx's output. The ref it shipped is available afterwards as the `image` output.

It installs fmx on the runner from a **git ref**, not PyPI, because the released version predates the current bake and switch surface. `fmx-version` takes any branch, tag or sha, and the `FM_VERSION` environment variable overrides it without editing the workflow.

On the **switch target** it installs nothing. fmx has to be there already, and the action finds it rather than assuming a PATH: `ssh host "fmx ..."` runs a non-interactive shell, which reads neither `.bashrc` nor `.profile`, so an fmx installed by `uv tool install` into `~/.local/bin` is invisible to a bare `fmx`.

The action checks PATH, then `~/.local/bin`, `/usr/local/bin` and `/usr/bin`, trying `fmx` before the retired `fm` name at each location, then runs `--version` on what it found, because a half-finished install still leaves the shim behind.

`fmx-remote-path` names it explicitly when it lives somewhere else.

That check runs **before the bake**, deliberately. A bake is minutes of build plus a registry push, and finding out afterwards that the switch can't start wastes all of it and leaves a pushed image nothing is going to deploy.

Overlays reach the bake two ways, and they compose in this order: `config-files` (paths in your checked-out repo, one per line, later files winning) then `config` (a single path, or the TOML itself inline). Paths are relative to the workspace, so the job needs `actions/checkout` first, and a missing file is reported rather than silently skipped.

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

### Secrets in a committed config

Every overlay the action passes is run through `FM_ACTION_*` environment expansion first, so a config file can live in the repo while its secrets live in the environment:

```toml
# ci/prod.toml, committed
[build]
base_image = "ghcr.io/acme/frappe-private:${FM_ACTION_BASE_TAG}"
```

```yaml
- uses: rtCamp/Frappe-Manager@main
  env:
    FM_ACTION_BASE_TAG: ${{ vars.BASE_TAG }}
  with:
    image: ghcr.io/acme/mybench
    config-files: ci/prod.toml
```

Three rules, each deliberate:

- Only names starting with `FM_ACTION_` are substituted, so a `$HOME` or `$PATH` inside a config value stays exactly as written.
- A referenced `FM_ACTION_*` variable that isn't set is an **error**, not an empty string and not the literal text: a typo that survives as a literal password fails much later and much more confusingly.
- Only the variable **names** are logged, never the values.

Shell default syntax like `${FM_ACTION_TOKEN:-fallback}` is refused rather than passed through, since silently forwarding it would look like it worked. The expanded result is written to a mode-600 file and fmx is given the path, so the secret never appears in a command line where other processes could read it.

This is a CI-layer feature, not a config-file feature: fmx itself doesn't expand these. Doing it at load time would write the plaintext straight back out, because `export_to_toml` builds from the model, and normal operation rewrites `bench_config.toml` from dozens of call sites.

Set `platform` when the runner and the server differ in architecture, since nothing detects the target for you. Set `ssh-known-hosts` to pin the host key; left empty, the action falls back to `ssh-keyscan`, which trusts whatever answers on the first connection.

See also: [Transports and platforms](transports.md) for getting the image to a non-CI target and cross-architecture bakes.
