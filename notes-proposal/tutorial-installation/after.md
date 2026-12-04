# Installation

By the end of this page `fmx` runs on your `PATH` and `fmx --version` prints a number. Nothing here assumes you have used fmx before.

## Before you install

- **Python 3.13 or 3.14**: needed only to run the fmx tool itself. fmx requires `>=3.13,<3.15`; `uv` downloads a matching interpreter for you. Benches use their own Python inside containers, set per bench with `fmx create --python`.
- **Docker**: Docker Desktop (macOS/Windows) or Docker Engine (Linux). Benches run inside Docker containers, and your user needs permission to use Docker without root. fmx checks the daemon on every command and exits if it is down.
- **Git**: fmx runs `git ls-remote` on the host to check that every app repo and ref you ask for exists before it starts building. The clones themselves happen inside the container.
- **Ports 80 and 443 free**: the shared nginx proxy binds both on the host and routes every bench by domain.

!!! tip "Quick checks"
    ```bash
    python3 --version
    docker --version
    git --version
    ```

## Install fmx

Four ways in, same CLI at the end. The script is the one that also installs what fmx needs; the other three assume Docker is already there.

Pick the method on the first bar; the second bar picks the latest release or any branch of the repository, `develop` included.

=== "script"

    Ubuntu and macOS. Installs Docker, uv and fmx, and configures your user to reach the Docker socket.

    === "latest release"

        ```bash
        curl -fsSL https://raw.githubusercontent.com/rtCamp/Frappe-Manager/develop/scripts/install.sh | bash
        ```

    === "from a branch"

        ```component
        <BranchCommand method="script" />
        ```

        `--branch NAME` installs from that branch and implies `--dev`; the branch also decides which copy of the script is fetched, which is why both halves of the command above move together. `--dev` alone is the same thing pinned to `develop`. Re-running replaces an existing stable install.

        Run as root it creates a user to own the benches (`--username`, default `frappe`); run as yourself it configures the account you are in. Piped like this it is non-interactive, because stdin is not a terminal.

        Other options: `--force` reinstalls every component regardless of version, `--non-interactive` skips the prompts, `--password` sets the created user's password. Each has an environment equivalent (`FM_DEV`, `FM_BRANCH`, `FM_FORCE`, `FM_NON_INTERACTIVE`, `FM_USERNAME`, `FM_PASSWORD`). `--help` prints the lot.

=== "uv"

    === "latest release"

        ```bash
        uv tool install --python 3.13 frappe-manager
        ```

        To try it without installing:

        ```bash
        uvx --python 3.13 --from frappe-manager fmx --help
        ```

        `--from` tells `uvx` which package provides the `fmx` executable. Upgrade later with `uv tool upgrade frappe-manager`.

    === "from a branch"

        ```component
        <BranchCommand method="uv" />
        ```

        `--force` overwrites the existing install; `--reinstall` refreshes uv's cache, which is what actually picks up later commits on the branch. Drop both on a first install.

=== "pipx"

    === "latest release"

        ```bash
        pipx install --python 3.13 frappe-manager
        ```

        Unlike uv, pipx does not download interpreters. If 3.13 is not already on the machine, install it yourself or add `--fetch-python missing`. Upgrade later with `pipx upgrade frappe-manager`.

    === "from a branch"

        ```component
        <BranchCommand method="pipx" />
        ```

        `--force` is what re-installs over an existing copy and picks up later commits; drop it on a first install.

=== "pip"

    ```bash
    pip install frappe-manager
    ```

    Not recommended for a system install, and there is no development build here: use uv or pipx for that. This uses whichever interpreter owns that `pip`, so it only gets you current fmx if that interpreter is 3.13 or 3.14.

!!! warning "Keep the `--python` pin"
    Installing on an older interpreter does not fail. Every installer here resolves the newest fmx release whose `requires-python` that interpreter satisfies, so a 3.12 environment silently gets you **fmx 0.18.0** instead of an error, and that build then crashes on import against current dependencies.

    Pin the interpreter and you get the current release or a clear resolution error.

A dev build (any "from a branch" tab above) can break in ways a release will not: use it to test an unreleased feature, to contribute, or to chase a bug that may already be fixed. `fmx self upgrade` will not touch it; see [What `fmx self upgrade` does](../commands/self.md#fmx-self-upgrade) if you installed one and want the released build instead.

## Verify

```bash
fmx --version
```

If the command is not found, the tool's bin directory is not on your `PATH`. Run `uv tool update-shell` or `pipx ensurepath`, then open a new shell.

## Shell completion

```bash
fmx --install-completion
```

Installs a completion script for your shell; open a new shell afterward for it to take effect. `fmx --show-completion` prints that script instead, if you would rather add it yourself. Once installed, completion covers every subcommand and flag, and completes bench names from the benches already on disk.

## Windows

fmx runs on Windows through WSL 2. Install it inside the WSL distro exactly as you would on Linux, and use Docker Desktop's WSL 2 backend with integration enabled for that distro so fmx can reach the Docker socket.

Keep `~/frappe/` on the Linux filesystem (`/home/youruser/frappe`), never under `/mnt/c/`. Bench workspaces are bind-mounted into containers and cross-filesystem mounts are slow.

Windows 11 resolves `*.localhost` on its own. Windows 10 may need an entry in `C:\Windows\System32\drivers\etc\hosts`:

```text
127.0.0.1 mybench.localhost
```

## Next

Create your first bench: [Your first bench](quick-start.md).

!!! info "Already have fmx, and looking for something else"
    - Upgrading an existing install, or the two-command sequence that keeps benches in sync with the CLI: [Migrations](../reference/migrations.md#migrate-services).
    - Why `fm` still works but warns: [FAQ](../faq.md#why-does-fm-print-a-deprecation-warning).
    - Where fmx puts its files on disk: [Workspace layout](../reference/architecture/workspace.md).
    - Removing fmx entirely: [FAQ](../faq.md#how-do-i-remove-fmx-completely-from-a-host).
