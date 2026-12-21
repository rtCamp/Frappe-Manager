# Installing fmx with uv, pipx, or pip (/tasks/installing-fmx-with-uv-pipx-or-pip)

```bash
uv tool install --python 3.14 frappe-manager
```

```bash
pipx install --python 3.14 frappe-manager
```

```bash
pip install frappe-manager
```

Any of these puts `fmx` on your `PATH`. Use these instead of [the install script](/lookup/installer) when Docker, Git and a Python 3.13/3.14 interpreter are already on the machine; the script's job is setting those up too, when asked (Docker only with `--with-docker`).

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx --version
```

If the command is not found, the tool's bin directory is not on `PATH`: run `uv tool update-shell` (uv) or `pipx ensurepath` (pipx), then open a new shell.

```bash
fmx --install-completion
```

Installs shell completion for every subcommand and flag, including bench names from the benches already on disk; open a new shell afterward. `fmx --show-completion` prints the script instead, if you'd rather add it yourself.

## Before you start [#before-you-start]

- Python 3.13 or 3.14, Docker, and Git already on the machine; fmx checks Git by running `git ls-remote` on the host, and checks the Docker daemon on every command.
- Pick one of uv, pipx, or pip; all three install the same package.

<Callout type="warn">
Installing on an older interpreter does not fail. Every one of these installers resolves the newest fmx release whose `requires-python` that interpreter satisfies, so a 3.12 environment silently gets **fmx 0.18.0** instead of an error, and that build then crashes on import against current dependencies. Pin the interpreter (`--python 3.14`) and you get the current release or a clear resolution error instead.
</Callout>

## Choosing a method [#choosing-a-method]

<Tabs items={["uv","pipx","pip"]}>
<Tab value="uv">
```bash
uv tool install --python 3.14 frappe-manager
```

To try it without installing:

```bash
uvx --python 3.14 --from frappe-manager fmx --help
```

`--from` tells `uvx` which package provides the `fmx` executable. Upgrade later with `uv tool upgrade frappe-manager`.

Both forms take a GitHub URL instead of the PyPI name, which installs the source rather than a release:

```bash
uv tool install --python 3.14 git+https://github.com/rtCamp/Frappe-Manager
uvx --python 3.14 --from git+https://github.com/rtCamp/Frappe-Manager fmx --help
```

Add `@develop` or `@v1.0.0` to the URL to pin a branch or a tag.
</Tab>

<Tab value="pipx">
```bash
pipx install --python 3.14 frappe-manager
```

Unlike uv, pipx does not download interpreters: if 3.14 isn't already on the machine, install it yourself, add `--fetch-python missing`, or pin `--python 3.13`, which fmx also supports. Upgrade later with `pipx upgrade frappe-manager`.
</Tab>

<Tab value="pip">
```bash
pip install frappe-manager
```

Not recommended for a system install, and there's no development-branch path with plain pip; use uv or pipx for that. This uses whichever interpreter owns that `pip`, so it only gets you current fmx if that interpreter is 3.13 or 3.14.
</Tab>
</Tabs>

## Installing a development branch instead [#installing-a-development-branch-instead]

A dev build can break in ways a release will not: use it to test an unreleased feature, to contribute, or to chase a bug that may already be fixed. Replace `develop` below with any branch name.

<Tabs items={["uv","pipx","script"]}>
<Tab value="uv">
```bash
uv tool install --python 3.14 --force \
  --reinstall git+https://github.com/rtcamp/frappe-manager@develop
```

`--force` overwrites an existing install; `--reinstall` refreshes uv's cache, which is what actually picks up later commits pushed to the branch. Drop both on a first install.
</Tab>

<Tab value="pipx">
```bash
pipx install --python 3.14 \
  --force git+https://github.com/rtcamp/frappe-manager@develop
```

`--force` is what re-installs over an existing copy and picks up later commits; drop it on a first install.
</Tab>

<Tab value="script">
```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --branch develop
```

`--branch NAME` installs from that branch and implies `--dev`; `--dev` alone is the same thing pinned to `develop`. Re-running replaces an existing stable install. Full option reference: [The install script](/lookup/installer).
</Tab>
</Tabs>

<Callout type="info">
A dev build is ahead of the released version on PyPI, so `fmx self upgrade` reports it up to date and leaves it alone rather than downgrade the CLI under benches a newer fmx wrote. Re-run the install command above instead.
</Callout>

## If something goes wrong [#if-something-goes-wrong]

- **`fmx: command not found` after install**: the tool's bin directory isn't on `PATH`. Run `uv tool update-shell` or `pipx ensurepath`, then open a new shell.
- **Got fmx 0.18.0 instead of current**: the interpreter used didn't satisfy current fmx's `requires-python`, so the installer silently resolved an old release that still supports it. Re-install with `--python 3.14` (or `3.14`) pinned.
- **`fmx self upgrade` says up to date but you're still on an old dev build**: expected for dev builds; re-run the original install command instead of `fmx self upgrade`.