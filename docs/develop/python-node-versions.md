# Python and Node versions

Every Frappe bench needs a specific Python version for its virtual environment and a specific Node version for asset compilation. Frappe Manager handles both automatically, but you can pin exact versions if you need to.

## How it works

Inside each bench container, fmx uses two version managers:

- **uv**: Python interpreters and the bench virtual environment
- **fnm**: Node

For anything you did not pin yourself, fmx reads the requirement off the cloned `frappe` app: `requires-python` in `pyproject.toml` and `engines.node` in `package.json`.

Only the `frappe` app is consulted. If the interpreter and Node already in the container satisfy that requirement, fmx keeps them; otherwise it installs a matching version.

A standard Frappe or ERPNext bench needs nothing from you.

## Setting versions at create time

If you want a specific version, pass `--python` and/or `--node` when creating:

```bash
fmx create mybench --python 3.11
fmx create mybench --node 20
fmx create mybench --python 3.11 --node 20
```

A constraint string is accepted too, but fmx does not resolve the range: it pulls one version number out of the string and installs exactly that. For Python it takes the first `major.minor` it finds; for Node, the first run of digits.

```bash
fmx create mybench --python ">=3.11,<3.14"   # installs 3.11, not 3.13
fmx create mybench --node ">=20"             # installs 20
```

So a range gets you its lower bound. Pass the plain version you want (`--python 3.13`, `--node 22`) unless the floor is genuinely what you meant.

`fmx create` checks the version you ask for against Frappe's declared requirement, the same check `fmx update` runs, and refuses an incompatible pair rather than building a broken bench. `--skip-version-check` bypasses it at create time too:

```bash
fmx create mybench --python 3.10 --skip-version-check
```

## Changing versions on an existing bench

Use `fmx update` to change Python or Node on a running bench:

```bash
fmx update mybench --python 3.12
fmx update mybench --node 20
```

`fmx update` always prints the plan before it touches the bench and asks for confirmation. Pass `--yes` (or `-y`) to skip the prompt in a script or CI job, or `--dry-run` to print the plan and exit without changing anything:

```bash
fmx update mybench --python 3.12 --yes
fmx update mybench --python 3.12 --dry-run
```

Changing `--python` or `--node` drains RQ workers first: it suspends them and waits for in-flight jobs to finish, then aborts the update if the wait outlasts `[workers].drain_timeout`. `--no-drain` skips the wait and interrupts in-flight jobs instead. See [App management](app-management.md#updating-or-switching-an-apps-version) for the full drain and timeout rule.

!!! note "Mount benches only"
    Changing Python/Node needs an editable workspace (the default `mount` runtime). On an `image` bench the toolchain is baked into the image; rebuild and ship it with `fmx bake` then `fmx switch` (see the [Deployment guide](../deploy/index.md)).

    Runtime is fixed at create time; if you need an editable copy of what an image bench runs, create a new bench with `fmx create NAME --apps-from REPO:TAG`.

**What happens when you update Python:**

1. fmx reads the venv's interpreter (`env/bin/python`). If it already satisfies the requested requirement, fmx prints `already satisfies ... skipping installation` and does nothing further to Python. That skip applies whether or not you passed `--recreate-python-env`.
2. Otherwise fmx picks an interpreter already under `.uv/python` that fits, or runs `uv python install`, and repoints the `.uv/python-default` symlink at it.
3. With `--recreate-python-env` (the default), `env/` is renamed to `env.bak-<timestamp>` and a fresh venv is built on that interpreter.
4. Apps are reinstalled only when step 3 actually rebuilt the venv.

If step 3 fails or is interrupted (Ctrl-C), fmx puts `env/` back together with `.uv/python-default` and fnm's default alias, so `fmx info`, the running processes and `bench_config.toml` all agree on one version afterwards rather than three different answers.

A kill that lands between restarting the web process and restarting the workers can still leave the two running different interpreters; fmx reports that as a leftover ("BENCH's processes run different Python versions (web ..., workers ...)") until you run `fmx restart BENCH`.

`--no-recreate-python-env` stops after step 2: the interpreter is installed and becomes the bench default, but `env/` keeps whatever it was built with, and no apps are reinstalled.

```bash
fmx update mybench --python 3.14 --no-recreate-python-env
```

**Rebuilding a broken venv** needs no version change. `--recreate-python-env` on its own rebuilds `env/` at the bench's recorded Python/Node and reinstalls all apps: the repair verb for a corrupted or half-installed venv.

```bash
fmx update mybench --recreate-python-env
```

!!! warning "`fmx info` reports the default interpreter, not the venv's"
    `fmx info` and a bare `python` inside the bench both resolve through `.uv/python-default`, which step 2 has already moved. After `--no-recreate-python-env` they show the new version while the bench still runs the old one out of `env/`. Read `env/bin/python` directly to see what the bench actually uses.

**What happens when you update Node:**

1. fmx reads `node --version` in the container. If that major already satisfies the request, fmx skips the install.
2. Otherwise `fnm install <major>` runs in the container. Only the major version is ever used: `>=20`, `20.11.0` and `20.x` all mean `20`.
3. `fnm default <major>` makes it the bench default.

Either way, this restarts the web and worker services at the end, after the drain described above.

!!! warning
    A venv rebuild reinstalls every app from scratch and takes a few minutes depending on how many are installed. Do not interrupt it.

## Skipping the compatibility check

Both `fmx create` and `fmx update` check that the version you ask for satisfies Frappe's declared requirement. If it does not, the command fails with an error and a hint for a compatible version.

To bypass the check, not recommended:

```bash
fmx update mybench --python 3.10 --skip-version-check
```

!!! danger
    Using an incompatible Python or Node version can break your bench. Only use `--skip-version-check` if you know what you are doing; for example, testing a new Frappe branch that has not yet updated its declared requirements.

## Checking current versions

```bash
fmx info mybench
```

The `runtime` section lists `python` and `node`. On a `mount` bench they are read from the `.uv/python-default` and fnm default symlinks; on an `image` bench, from the `fm.python.version` and `fm.node.version` labels baked onto the image.

From the shell:

```bash
fmx shell mybench -c "python --version"
fmx shell mybench -c "/workspace/frappe-bench/env/bin/python --version"
fmx shell mybench -c "node --version"
```

The first reports the uv default interpreter; the second reports the one the bench's venv was built with. They differ after `--no-recreate-python-env`.

## Package management with uv

Every Python dependency install runs `uv pip install` against the bench venv (`/workspace/frappe-bench/env/bin/python`), and a failed install is retried once with the same command. There is no pip path and no `use_uv` key in `bench_config.toml`.

!!! info "See also"
    [App management](app-management.md): installing an app, updating one, or switching its branch is a separate command, `fmx apps add`. `fmx update` does not touch apps.
