# Your first bench

This assumes fmx is installed. If not, start with [Installation](installation.md). If you already ran `fmx create mybench` from the home page, the bench exists: skip to [the commands you will use daily](#the-commands-you-will-use-daily).

## Create the bench

```bash
fmx create mybench
```

The bench name is also its domain. A bare name has no dot in it, so fmx appends `.localhost` and this bench answers on `mybench.localhost`. Creating a bench also starts it; fmx prints the URL, the login credentials and the installed apps when it finishes.

With no `--environment`, this builds a **dev** bench: auto-reloading, and its containers are not set to restart on their own. A prod bench needs `fmx create mybench --environment prod`; see [Environments](../concepts/environments.md) and the reboot note under [daily commands](#the-commands-you-will-use-daily) below.

!!! note "The first create takes a few minutes"
    The first `fmx create` on a machine also pulls the shared images, several gigabytes of them, and starts the shared MariaDB server and nginx proxy every bench uses. That cost is paid once; later creates reuse it and finish in moments.

!!! tip "Need ERPNext?"
    `--apps` is repeatable, and each app can be pinned to a branch, tag, or commit:

    ```bash
    fmx create mybench --apps erpnext --apps hrms
    ```

!!! note "Names with a dot in them"
    `fmx create mybench.test` is used verbatim rather than getting `.localhost` appended, and nothing resolves it for you. Add a `hosts` file entry pointing the name at `127.0.0.1`, or use a real domain with [HTTPS](../server/https/ssl.md).

## If creation fails

fmx leaves the half-built bench and its containers in place so you can inspect what went wrong; the error names the log file. What happens next depends on how you ran it:

- Run interactively, fmx asks whether to remove the bench and its containers.
- Run non-interactively (`-n`, no TTY, a CI runner), fmx declines on your behalf and prints the path and the command to remove it yourself: `fmx delete mybench --yes`.
- Add `--remove-on-failure` to skip the question and always clean up. The command still exits non-zero either way: cleaning up is not the same as succeeding.

```bash
fmx create mybench --apps erpnext --remove-on-failure
```

## Open the site

Visit `http://mybench.localhost` and log in as `Administrator`. fmx mints a random password for each site it creates and records it, so read it off the card:

```bash
fmx info mybench
```

Pick your own instead with `fmx create mybench --admin-pass 'your-password'`, or change it later with Frappe's own command inside the bench:

```bash
fmx shell mybench -c "bench set-admin-password 'a-better-password'"
```

## The commands you will use daily

```bash
fmx list             # every bench, with status, runtime and installed apps
fmx info mybench     # this bench's URL, credentials, apps and service state
fmx stop mybench     # free the resources; fmx start mybench brings it back
fmx logs mybench -f  # follow the web server log
fmx shell mybench    # a shell inside the bench container
fmx delete mybench   # remove it entirely: containers, workspace and (optionally) its database
```

!!! warning "A dev bench does not come back on its own after a reboot"
    A dev bench's containers have restart policy `no`, so a host reboot or a Docker restart leaves them stopped rather than crashed. Run `fmx start mybench` to bring it back. A prod bench (`--environment prod`) restarts on its own.

## Next

Read [How fmx works](../concepts/index.md). It is five minutes and it explains the two choices, runtime and environment, that every later decision depends on.
