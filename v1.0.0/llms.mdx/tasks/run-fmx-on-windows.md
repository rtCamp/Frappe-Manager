# Running fmx on Windows (/tasks/run-fmx-on-windows)

fmx runs on Windows through WSL 2. Install it inside the WSL distro exactly as you would on Linux:

```bash
curl --proto '=https' --tlsv1.2 -fsSL https://opensource.rtcamp.com/Frappe-Manager/install.sh | bash
```

Or, with `uv` already in the distro:

```bash
uv tool install --python 3.14 frappe-manager
```

Run it in the distro's shell, never in PowerShell: a Windows-side `uv` installs a Windows-side fmx that cannot reach the Docker socket, and the failure looks exactly like Docker being down.

Then check it answers from inside the distro, not from PowerShell:

```bash
fmx --version
```

A version here means fmx is installed in the distro and can reach Docker. If it cannot, the error names the daemon rather than the command.

## Before you start [#before-you-start]

- WSL 2, with a Linux distro installed.
- Docker Desktop with its **WSL 2 backend** enabled, and integration switched on for that specific distro. fmx talks to the Docker socket from inside the distro, so a Docker Desktop that is running but not integrated with it looks exactly like a Docker that is down.
- Every fmx command runs inside the distro. There is no Windows-native fmx.

## Keep the bench on the Linux filesystem [#linux-filesystem]

`~/frappe/` must live under the distro's own home, `/home/youruser/frappe`, and never under `/mnt/c/`.

Bench workspaces are bind-mounted into containers, and a bind mount that crosses from the Windows filesystem into Linux is slow enough to change how the tool feels: asset builds, installs and migrations all pay it on every file. This is the single mistake that makes fmx look broken on Windows when it is working correctly.

## If it does not work the first time [#troubleshooting]

- **`http://mybench.localhost` does not resolve.** Windows 11 resolves `*.localhost` itself. Windows 10 does not always, and needs an entry in `C:\Windows\System32\drivers\etc\hosts`:

  ```text
  127.0.0.1 mybench.localhost
  ```

- **fmx says Docker is not running, but Docker Desktop is open.** Integration is off for this distro. Turn it on in Docker Desktop's settings under Resources, WSL integration, then open a new shell.

- **Everything is slow.** Check where the bench actually is with `fmx info mybench`. A path under `/mnt/c/` is the cause.

## See also [#see-also]

<Cards>
<Card title="Install fmx" href="/start/install-fmx">
The install itself, which is the same inside the distro as on any Linux host.
</Card>

<Card title="Your first bench" href="/start/first-bench">
Creating a bench and opening the site, once fmx answers.
</Card>
</Cards>