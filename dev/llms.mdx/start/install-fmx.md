# Installing fmx (/start/install-fmx)

By the end of this page, `fmx` is on your `PATH` and `fmx --version` prints a version number.

Ports 80 and 443 need to be free: fmx's shared proxy binds both.

<Steps>
<Step>
## Run the installer [#1-run-the-installer]

On Ubuntu or macOS:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash
```

On Windows, run this same command inside a WSL 2 distro.

This installs `uv` and `fmx`. It does **not** install Docker: if the machine has none, it prints the options (Docker Desktop, OrbStack, Colima on macOS; Docker Engine on Ubuntu) and stops short of installing one. Already have Docker running? The script only checks it is reachable. Want the script to install Docker Desktop/Engine for you:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash -s -- --with-docker
```

Already have `uv`? This installs fmx on its own, leaving Docker to you:

```bash
uv tool install --python 3.14 frappe-manager
```

[Installing fmx with uv, pipx or pip](/tasks/installing-fmx-with-uv-pipx-or-pip) covers upgrades, and running it once with `uvx` without installing anything.
</Step>

<Step>
## Confirm it worked [#2-confirm-it-worked]

Open a new terminal, then:

```bash
fmx --version
```

Success looks like a version number, for example `1.0.0`. If it says `command not found`, you are still in the old terminal session: the installer updates your shell's startup file, which only takes effect in a new one.
</Step>
</Steps>

Every option the script takes (`--with-docker`, unattended runs, the user it creates as root, `--ssh-key-from-github`, dev builds): [The install script](/lookup/installer). Installing with `uv`, `pipx` or `pip` instead, a development branch, or shell completion: [Installing fmx with uv, pipx or pip](/tasks/installing-fmx-with-uv-pipx-or-pip). The WSL 2 specifics for Windows (keeping `~/frappe` off `/mnt/c`, the Windows 10 hosts-file entry): [Running fmx on Windows](/tasks/run-fmx-on-windows). Keeping an install current: [Upgrading fmx](/tasks/upgrade-fmx).

## Next [#next]

[Create your first bench](/start/first-bench).