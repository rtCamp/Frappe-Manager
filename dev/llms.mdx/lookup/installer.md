# The install script (/lookup/installer)

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash
```

One copy of the script, served by this site. It installs `uv` and the fmx CLI, and the old `fm` name, which still works but prints a deprecation warning and will be withdrawn in a later release. Docker is **not** installed by default; see [Docker is opt-in](#docker-is-opt-in) below. Compare with [installing with uv, pipx or pip](/tasks/installing-fmx-with-uv-pipx-or-pip), where Docker, Git and Python are already yours.

Options go after `bash -s --`:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --with-docker
```

## Docker is opt-in [#docker-is-opt-in]

A default run never touches Docker. If the machine already has it, the script only checks it is reachable. If it doesn't, the script names the options rather than picking one for you:

```
fmx needs Docker and this machine has none. Install one, then re-run this script:
  Docker Desktop   brew install --cask docker
  OrbStack         brew install --cask orbstack   (free for personal use only; a
                    company or freelance seat is $8/user/month)
  Colima           brew install colima            (MIT, free for any use)
Or re-run with --with-docker to install Docker Desktop now.
```

On Ubuntu the one option is Docker Engine:

```
fmx needs Docker and this machine has none. Install it, then re-run this script:
  Docker Engine    curl -fsSL https://get.docker.com | sh
Or re-run with --with-docker to install it now (adds Docker's apt repository).
```

Pass `--with-docker` (or set `FMX_INSTALL_WITH_DOCKER`) to have the script install it instead: Docker Desktop on macOS, Docker Engine on Ubuntu. An interactive run with no Docker on the machine offers this once, defaulting to No. The root flow (below) always puts the created user in the `docker` group, whether or not `--with-docker` installed the engine itself; a user who already runs Docker on the host just needs the group to reach its socket.

## No sudo, no password [#no-sudo-no-password]

Run **as root** on a fresh server, the script does every privileged step itself, then drops to the created user for the rest: that user is put in the `docker` group, **not** `sudo`, and gets no password, so password login is disabled until root sets one. This is the path the [server tutorial](/start/deploy-to-a-server) takes.

Run **as yourself**, it configures the account you are in and never touches other users or needs root. `--username` is refused outside root, since there is nothing to create. Requesting `--with-docker` as a non-root user with no sudo access is refused up front, before anything is installed, rather than failing partway through.

What root sees when the user has no SSH keys fetched:

```
Created user frappe (docker group). No password is set, so password login is disabled.
   Set one:        passwd frappe
   Add your keys:  re-run with --ssh-key-from-github <your-github-user>
   Make it admin:  usermod -aG sudo frappe
   Work as them:   su - frappe
```

## Reaching the account with `--ssh-key-from-github` [#ssh-key-from-github]

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --ssh-key-from-github octocat
```

Fetches `https://github.com/<user>.keys` and **appends** every key to the account's `authorized_keys`; a key already present (matched on its type and material, not the whole line) is skipped, so re-running never duplicates and never drops a key you are currently logged in with. Each appended line gets an origin comment, `fmx:github.com/<user>`, since GitHub serves `.keys` stripped of comments and an anonymous key is unreadable later. The script sets `~/.ssh` to `700` and `authorized_keys` to `600`, since sshd ignores a file anyone else could write to.

As root this targets the user being created, and a failed or empty fetch (a typo'd username, for instance) **refuses the whole install**: those keys are the only way into a passwordless account, so a silent failure there would lock you out. As a plain user it targets your own home, and a failed fetch is only a warning.

Trust posture, stated by `--help` itself: this trusts GitHub as the key source over TLS at install time, with no pinning. Fine for a hand-run bootstrap; not a substitute for your own key management on a security-sensitive host.

## Options [#options]

| Flag | Environment | What it does |
| --- | --- | --- |
| `--dry-run` | | Prints the plan and changes nothing, not even a log file. Never prompts; exits 0. See [The plan](#the-plan). |
| `--yes`, `-y` | `FMX_INSTALL_YES` | Accepts the plan without being asked. For runs with no terminal at all: CI, cron, a Docker build. A run there that has changes to make refuses and names this flag; a pipe you run by hand needs nothing, since the question still reaches your terminal. |
| `--non-interactive` | `FMX_INSTALL_NON_INTERACTIVE` | Asks nothing that could be asked. It no longer doubles as consent: with changes to make and no `--yes`, the run refuses and names `--yes`, the same way every other fmx refusal does. A plain pipe does not need it. |
| `--no-modify-path` | `FMX_INSTALL_NO_MODIFY_PATH` | Leaves your shell rc file alone; the `PATH` line is printed instead, for you to add by hand. The same opt-out rustup and uv's own installer offer. |
| `--username NAME` | `FMX_INSTALL_USERNAME` | User to create or configure. Root only; default `frappe`. |
| `--with-docker` | `FMX_INSTALL_WITH_DOCKER` | Also installs Docker (Docker Desktop on macOS, Docker Engine on Ubuntu). Omitted, the script installs fmx only and names your options. |
| `--ssh-key-from-github USER` | `FMX_INSTALL_SSH_KEY_FROM_GITHUB` | Appends that GitHub user's public keys to the account's `authorized_keys`. See [above](#ssh-key-from-github). |
| `--dev` | `FMX_INSTALL_DEV` | Installs from the `develop` branch instead of PyPI. Re-running with it replaces an existing stable install. |
| `--branch NAME` | `FMX_INSTALL_BRANCH` | Installs from that git branch; implies `--dev`. |
| `--force` | `FMX_INSTALL_FORCE` | Reinstalls every component regardless of what is already present. |
| `--help` | | Prints the script's own reference. |

These carry their own `FMX_INSTALL_` prefix, separate from the `FMX_` names fmx itself reads, so a setting meant for the installer can never be mistaken for one the CLI reads.

In a provisioning tool, prefer the environment variables over flags; both reach the same switches.

<Callout type="info" title="The password flags are gone">
`--password`/`--pass` and `FMX_INSTALL_PASSWORD`/`FMX_INSTALL_SUDO_PASSWORD` no longer exist. The created account is password-less; see [No sudo, no password](#no-sudo-no-password) for how you actually get in.
</Callout>

## The plan [#the-plan]

Before touching anything, the script reads the machine it is actually going to change (the target user's home in the root flow, not root's own), prints what it found and what it will do, then asks `Proceed? [Y/n]:`. The question reaches your terminal even when the script arrives through a pipe, the way rustup's installer asks, so a hand-run `curl | bash` is still a conversation. Only a run with no terminal at all (CI, cron, a Docker build), or one passed `--non-interactive`, refuses instead and names `--yes`. `--yes` answers the question up front; `--dry-run` prints the same plan and stops there, exiting 0 without prompting, without installing, and without writing even a log file.

A real run on a machine that already had fmx, current `uv` and `PATH` set up printed:

```
On this machine:  fmx v1.0.0.dev0 · uv 0.13.13 · Docker 29.8 (OrbStack) · bash
Needs sudo:       no

Will change:
  › fmx          v1.0.0.dev0  →  v0.20.0 (PyPI)
Unchanged:
  › uv — already current
  › PATH — ~/.local/bin already in ~/.bashrc
```

Each line under "Will change" is a transition the script resolved against the real state (here, the actual latest release on PyPI, not a guess); each line under "Unchanged" names why nothing happens, including every skip. With `--with-docker` set and Docker not yet installed, the plan also lists every privileged command it will run, spelled out rather than left for you to discover afterward.

Two things this fixes that older behavior didn't:

- **No reinstall just because you re-ran it.** The plan asks PyPI directly for the latest release and compares it to what's installed; `fmx` only appears under "Will change" when a newer version actually exists (or `--force` is given). Running the installer again against an already-current fmx is a no-op, shown under "Unchanged" as `fmx vX.Y.Z` already being the latest release.
- **No duplicate `PATH` line.** If `uv`'s own installer already put `~/.local/bin` on `PATH`, the plan shows that as unchanged and the script adds nothing further. Pass `--no-modify-path` to opt out of this step entirely; the line to add by hand is printed instead.

## See also [#see-also]

- [Install fmx](/start/install-fmx): the tutorial that runs this script and verifies the result
- [Deploying your first bench to a server](/start/deploy-to-a-server): the root flow on a fresh server, with `--with-docker` and `--ssh-key-from-github`
- [Installing fmx with uv, pipx or pip](/tasks/installing-fmx-with-uv-pipx-or-pip): when Docker, Git and Python are already on the machine