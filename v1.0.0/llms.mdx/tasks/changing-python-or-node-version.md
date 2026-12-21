# Changing a bench's Python or Node version (/tasks/changing-python-or-node-version)

```bash
fmx update shop --python 3.12
```

```bash
fmx update shop --node 20
```

Either command prints the plan and asks for confirmation before touching the bench. Pass `--yes` (or `-y`) to skip the prompt in a script or CI job, or `--dry-run` to print the plan and exit without changing anything:

```bash
fmx update shop --python 3.12 --yes
fmx update shop --python 3.12 --dry-run
```

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx info shop
```

The `runtime` section lists `python` and `node`. To see what the bench's venv was actually built with, rather than the bench's current default:

```bash
fmx shell shop -c "python --version"
fmx shell shop -c "/workspace/frappe-bench/env/bin/python --version"
fmx shell shop -c "node --version"
```

The first command reports the uv default interpreter; the second reports the one the venv was built with. They can differ after `--no-recreate-python-env` (below).

## Before you start [#before-you-start]

- Needs an editable workspace, the default `mount` runtime. On an `image` bench the toolchain is baked into the image: rebuild and ship it with `fmx bake` then `fmx switch` instead. Runtime is fixed at create time.
- `fmx create` checks the version you ask for against Frappe's declared requirement, and refuses an incompatible pair rather than building a broken bench. If you only need the version pinned from the start, do it there instead of updating afterward:

```bash
fmx create shop/erp.localhost --python 3.11 --node 20
```

A constraint string works too, but fmx does not resolve a range: it pulls one version number out of it. For Python it takes the first `major.minor`; for Node, the first run of digits. `--python ">=3.11,<3.14"` installs 3.11, not 3.13; `--node ">=20"` installs 20. Pass the plain version you want unless the floor really is what you meant.

## Changing both, or changing just the venv [#changing-both-or-just-the-venv]

Changing `--python` or `--node` drains RQ workers first (suspends them, waits for in-flight jobs, then cycles web and worker). Python specifically goes through these steps:

1. fmx reads the venv's interpreter (`env/bin/python`). If it already satisfies the request, fmx prints `already satisfies ... skipping installation` and stops; this happens whether or not you passed `--recreate-python-env`.
2. Otherwise fmx picks a fitting interpreter already under `.uv/python`, or installs one with `uv python install`, and repoints `.uv/python-default` at it.
3. With `--recreate-python-env` (the default), `env/` is renamed to `env.bak-<timestamp>` and a fresh venv is built on that interpreter.
4. Apps are reinstalled only when step 3 actually rebuilt the venv.

`--no-recreate-python-env` stops after step 2: the interpreter becomes the bench default, but `env/` and its apps are left as they were.

```bash
fmx update shop --python 3.14 --no-recreate-python-env
```

Node is simpler: fmx reads `node --version` in the container, and if that major already satisfies the request it skips the install; otherwise `fnm install <major>` runs and `fnm default <major>` makes it the bench default. Only the major version is ever used: `>=20`, `20.11.0` and `20.x` all mean `20`. Either way this restarts web and worker at the end, after the drain.

### Rebuilding a broken venv [#rebuilding-a-broken-venv]

No version change needed; `--recreate-python-env` on its own rebuilds `env/` at the bench's recorded Python/Node and reinstalls every app, the repair verb for a corrupted or half-installed venv:

```bash
fmx update shop --recreate-python-env
```

<Callout type="warn">
This reinstalls every app from scratch and takes a few minutes depending on how many are installed. Do not interrupt it.
</Callout>

### Skipping the compatibility check [#skipping-the-compatibility-check]

Both `fmx create` and `fmx update` check that the version you ask for satisfies Frappe's declared requirement, and fail with a hint for a compatible version if it does not.

```bash
fmx update shop --python 3.10 --skip-version-check
```

<Callout type="error">
Using an incompatible Python or Node version can break your bench. Reach for this only for something like testing a new Frappe branch that has not yet updated its declared requirements.
</Callout>

## If something goes wrong [#if-something-goes-wrong]

- **`fmx info` shows a version the bench isn't actually running**: after `--no-recreate-python-env`, `fmx info` and a bare `python` inside the bench both resolve through `.uv/python-default`, which step 2 already moved, while `env/` keeps the old interpreter. Read `env/bin/python` directly (see [How to tell it worked](#how-to-tell-it-worked)) to see what the bench actually uses.
- **Step 3 fails or is interrupted (Ctrl-C)**: fmx puts `env/` back together with `.uv/python-default` and fnm's default alias, so `fmx info`, the running processes, and `bench_config.toml` all agree on one version afterward.
- **A kill lands between restarting the web process and restarting the workers**: the two can end up running different interpreters. fmx reports this as a leftover ("BENCH's processes run different Python versions (web ..., workers ...)") until you run `fmx restart BENCH`.
- **A drain times out**: nothing is changed, the workers resume, and the command exits non-zero. Raise `[workers].drain_timeout` (300 seconds by default), re-run in a quieter window, or pass `--no-drain` to skip the wait and interrupt in-flight jobs instead.

## How this works [#how-this-works]

Inside each bench container, fmx uses two version managers: **uv** for Python interpreters and the bench virtual environment, **fnm** for Node. For anything you did not pin yourself, fmx reads the requirement off the cloned `frappe` app (`requires-python` in `pyproject.toml`, `engines.node` in `package.json`); only `frappe` is consulted, and if the interpreter and Node already in the container satisfy it, fmx keeps them. A standard Frappe or ERPNext bench needs nothing from you.

Every Python dependency install runs `uv pip install` against the bench venv (`/workspace/frappe-bench/env/bin/python`), retried once on failure. There is no pip path and no `use_uv` key in `bench_config.toml`.