# Frappe Manager Scripts

This directory contains helper scripts for installing and maintaining Frappe Manager.

| Script | Purpose |
|--------|---------|
| [`install.sh`](#installation-script-installsh) | Install the Frappe Manager CLI (`fmx`); Docker is opt-in via `--with-docker` |
| [`update_cli_docs.py`](#cli-documentation-generator-update_cli_docspy) | Generate Markdown CLI docs from the live Typer app |
| [`deploy-preflight.sh`](#deploy-preflight-deploy-preflightsh) | Check a host can receive `fmx switch`, before anything is built |
| [`expand-config.py`](#config-expansion-expand-configpy) | Substitute `FMX_ACTION_*` environment variables into a config file, for CI |
| `docslint.py` | Docs checks mkdocs does not do: dash style, link hygiene, flags that no longer exist. Run via `just docs-lint` |
| `mutation_test.py` | Mutation testing: does a bug in covered code get CAUGHT. Run via `just mutate` |
| `deadcode.py` | Dead-code radar: vulture over the Python packages plus a never-called-function scan over the container shell scripts. Run via `just deadcode` |
| `gen_config_example.py` | Generate the annotated example config files from the pydantic models. Run via `just config-example` |
| `justfile.depends` + `depends-common.sh` | Dependabot PR triage: list open PRs with CI/mergeable/review status, approve-and-merge, or ask `@dependabot recreate`. Run via `just depends`, `just depends-merge`, `just depends-recreate` |
| [`e2e/`](#e2e-harness-scriptse2e) | CI-only end-to-end harness: site lifecycle smoke test plus migration and rollback-drill scenarios |

---

## Installation Script (`install.sh`)

Installs the Frappe Manager CLI on Ubuntu and macOS. By default it installs only:

- [uv](https://docs.astral.sh/uv/) (Python package manager, which also provides the Python fmx needs)
- The `fmx` CLI itself (plus the deprecated `fm` name, which still works but prints a warning)

Docker is NOT installed by default. Pass `--with-docker` to add it (Docker Desktop on macOS, Docker Engine on Ubuntu); without it, a machine that has no Docker is told which options it has.

This README is a pointer for developers. The full reference (every option, its environment variable, root versus non-root behaviour) lives in `docs/lookup/installer.mdx`, published at <https://opensource.rtcamp.com/Frappe-Manager/latest/lookup/installer/>.

```bash
bash <(curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh)
```

The script prints its plan first and asks `Proceed? [Y/n]` before changing anything, the way rustup does, including when piped through `curl | bash`. Only a run with no terminal at all (CI, cron, a Docker build) refuses and names `--yes`.

---

## Installation as root

On a fresh server, run it as root: the privileged half runs first, then the script drops to a regular user.

1. Creates the user (default: `frappe`, override with `--username`), or configures an existing one
2. Adds it to the `docker` group only, not `sudo`
3. Sets no password, so password login is disabled; pass `--ssh-key-from-github <your-github-user>` to make the account reachable over SSH
4. Re-runs itself as that user to install uv and fmx

```bash
bash <(curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh) \
  --username myuser --ssh-key-from-github my-github-user
```

---

## Installation as non-root user

The default run installs uv and fmx into your own home directory and needs no sudo. Sudo is only asked for when something system-level is actually requested: `--with-docker`, or joining the `docker` group.

---

## Flags

| Flag | What it does |
|------|--------------|
| `--with-docker` | Also install Docker (Docker Desktop on macOS, Docker Engine on Ubuntu) |
| `--dry-run` | Print the plan and change nothing. Never prompts; exits 0 |
| `--yes`, `-y` | Accept the plan without being asked; for contexts with no terminal (CI, cron) |
| `--no-modify-path` | Leave your shell rc file alone; the PATH line is printed instead |
| `--non-interactive` | Ask nothing that could be asked. A missing decision is refused, not guessed: a run with changes to make still needs `--yes` |
| `--username <name>` | User to create or configure when running as root (default: `frappe`) |
| `--ssh-key-from-github <user>` | Append the public keys from `https://github.com/<user>.keys` to the account's authorized_keys |
| `--dev` | Install from the `develop` branch instead of PyPI; always replaces an existing stable install |
| `--branch <name>` | Install from a specific git branch (implies `--dev`) |
| `--force` | Force reinstall/update of all components |

Every flag has an `FMX_INSTALL_*` environment variable equivalent (for example `FMX_INSTALL_WITH_DOCKER`, `FMX_INSTALL_YES`); CLI flags take precedence. The full table is in the published reference linked above.

---

## Notes

- The script is idempotent: safe to re-run, steps already up to date are skipped.
- **Ubuntu**: log out and back in after a run that changed your groups (Docker installs) for the `docker` group to take effect.
- Installation log is written to the directory where the script was invoked; the child re-run (as the created user) writes its log to that user's home directory.

---

## CLI Documentation Generator (`update_cli_docs.py`)

`update_cli_docs.py` introspects the live Frappe Manager Typer CLI app and generates up-to-date Markdown documentation for every command and command group.

### What it does

- Generates one `.md` file per command/group under `<output_dir>/commands/`
- Loads usage examples from `frappe_manager/utils/examples.json` and embeds them in each doc
- If `Home.md` and `_Sidebar.md` exist in the output directory, updates their commands sections in-place
- With `--update-readme`, also updates the `## 📋 Command Reference` table in the project root `README.md`

### Requirements

`frappe-manager` (or a development install of it) must be importable in the current Python environment, along with `typer` and `rich`.

### Usage

```bash
# Auto-detect output directory (see resolution order below)
python scripts/update_cli_docs.py

# Also update the command reference table in the project README.md
python scripts/update_cli_docs.py --update-readme

# Write docs to an explicit directory
python scripts/update_cli_docs.py --output-dir /path/to/wiki
```

### Output directory resolution

The script picks an output directory in this order:

1. `--output-dir <path>` CLI flag
2. `WIKI_DIR` environment variable
3. `/tmp/frappe-manager-wiki` - if that path exists (convenient for a local wiki clone)
4. `docs/cli/` inside the project root - created automatically if nothing else matches

### Typical wiki update workflow

```bash
# 1. Clone the GitHub wiki locally
git clone https://github.com/rtCamp/Frappe-Manager.wiki.git /tmp/frappe-manager-wiki

# 2. Run the generator (auto-detects /tmp/frappe-manager-wiki)
python scripts/update_cli_docs.py

# 3. Optionally also refresh the project README command table
python scripts/update_cli_docs.py --update-readme

# 4. Review, commit, and push the wiki
cd /tmp/frappe-manager-wiki
git add -A
git commit -m "Update CLI docs"
git push
```

---

## Deploy preflight (`deploy-preflight.sh`)

Checks that a host can receive `fmx switch`, before anything is built.

```bash
scripts/deploy-preflight.sh --host prod.example.com --user deploy
```

Prints the absolute path of `fmx` on that host to stdout (falling back to the retired `fm`
name on a host that has not upgraded yet), or exits 1 explaining what is
wrong. The GitHub Action runs it before the bake, so a target that cannot deploy is caught
in seconds rather than after a build and a registry push.

It exists because of one non-obvious failure mode. `ssh host "fmx switch ..."` gets a
**non-interactive** shell, which reads neither `.bashrc` nor `.profile`, so `PATH` is the
bare system default. An `fmx` installed by `uv tool install` lives in `~/.local/bin` and is
invisible there: `command -v fmx` returns nothing on a host where fmx is installed and
working. So the script resolves fmx explicitly (falling back to the retired `fm` name for a
host that has not upgraded yet), against `PATH` then `~/.local/bin`, `/usr/local/bin` and
`/usr/bin`, and runs `--version` on what it finds, because an interrupted install still
leaves the shim behind.

Connection problems are reported separately from a missing fmx. Both used to look the same
from the outside, which sent the reader after the wrong thing.

| Option | Meaning |
|--------|---------|
| `--host`, `--user` | required |
| `--port` | default 22 |
| `--key-file` | private key file; or pass the key **content** in `SSH_PRIVATE_KEY` |
| `--known-hosts` | known_hosts file; or its **content** in `SSH_KNOWN_HOSTS` |
| `--keyscan` | no known_hosts supplied: accept what `ssh-keyscan` returns (trust on first use). Without it, ssh uses your own config |
| `--fmx-path` | absolute path to fmx (or fm), skipping discovery |
| `--workdir` | where generated files go; a temp dir is used and removed otherwise |
| `--github-output` | append `key=`, `known-hosts=` and `fmx-bin=` to a file |

Secrets go through the environment, not argv, because argv is readable by every other
process on the machine.

---

## Config expansion (`expand-config.py`)

Substitutes `FMX_ACTION_*` environment variables into a config file, so a file committed to the
repo can reference a secret instead of carrying it.

```bash
FMX_ACTION_REGISTRY_TOKEN=... scripts/expand-config.py --in ci/prod.toml --out /tmp/prod.toml
```

```toml
# before
password = "${FMX_ACTION_REGISTRY_TOKEN}"
# after
password = "ghp_..."
```

Used by the GitHub Action on every overlay it passes to `fmx bake`. Three rules, each one a
reaction to how `os.path.expandvars` behaves:

- **Only `FMX_ACTION_*` names.** `expandvars` rewrites anything, so a legitimate `$HOME` or `$PATH`
  in a config value would silently become a host path. Everything without the prefix is
  left exactly as written.
- **An unset reference is an error.** `expandvars` leaves `${FMX_ACTION_TOKENN}` as literal text,
  so a typo becomes a password of `${FMX_ACTION_TOKENN}` and surfaces much later as a registry
  rejection. Every missing name is listed at once.
- **Values are never printed.** Only the names that were substituted.

`${FMX_ACTION_TOKEN:-fallback}` is refused rather than passed through: shell defaults are not
supported, and forwarding the text verbatim would look like it worked. Output is written
mode 600.

`--prefix` changes the prefix. `--in -` and `--out -` use stdin and stdout, which is how
the action expands an inline overlay without ever putting it in a command line.

This deliberately does not live in fmx. Expanding at config-load time would write the
plaintext back out on the next save, since `export_to_toml` builds from the model and
normal operation rewrites `bench_config.toml` from dozens of call sites.

---

## E2E harness (`scripts/e2e/`)

Not run via `just`: CI invokes these scripts directly, with `working-directory: scripts/e2e`.

| File | Role |
|------|------|
| `helpers.sh` | Colored logging (`info_red`/`info_green`/...) and OS/prerequisite checks; sourced by both entry scripts |
| `fmx.sh` | Site lifecycle actions (`CreateSite`, `StopSite`, `StartSite`, `TestSiteReachability`, `GetInfoSite`, `DeleteSite`, `ListSites`, `RemoveDanglingDockerStuff`, ...) built on the real `fmx` CLI |
| `e2e_test.sh` | Full site lifecycle smoke test (create/list/stop/start/reach/info/delete for a prod and a dev site). Run by `.github/workflows/e2e-site.yaml` via `./e2e_test.sh` |
| `matrix/` | Migration testing is group **M** of the e2e matrix: `scripts/e2e/matrix/run.sh M` (or `just e2e-migrate`). Installs the previous release, migrates it to the one under test, and includes a rollback drill: a migration injected to fail at the end of the chain, proving rollback rewound the ledger, kept the site serving, and the same migration succeeds once the injected failure is removed |
