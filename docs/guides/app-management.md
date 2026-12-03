# App management

Install apps when you create a bench, or add and update them later with `fmx apps add`.

You never have to ask for Frappe itself. FM puts it at the head of the app list whether or not you name it, and pins `version-16` when you leave the ref off. Everything else you pass installs after it, in the order you gave.

## Installing

At create time:

```bash
fmx create mybench --apps erpnext
```

On an existing bench, `fmx apps add` takes one of three addresses:

```bash
# Fetch the code and record it on the bench, installed into nothing yet
fmx apps add mybench erpnext

# Fetch the code and install it into every site the bench serves
fmx apps add mybench/all erpnext

# Fetch the code and install it into one site only
fmx apps add mybench/SITE erpnext
```

`fmx apps add` needs the bench already running: it refuses on a stopped one. It also holds the bench's lock for the length of the run, so a second `fmx apps add`, or any other fmx command that touches the same bench, waits for this one to finish instead of racing it.

FM always clones the app, installs its Python and Node dependencies, and builds its assets.

A bare `BENCH` stops there: the app is recorded on the bench but installed into nothing, so a site created afterwards picks it up.

Naming a site with `BENCH/SITE` or `BENCH/all` goes further: it installs the app into that site's database, runs `bench migrate`, and cycles the web and worker processes so the new code is live.

`BENCH/all` reports a per-site failure and keeps going instead of stopping at the first.

!!! note "Mount benches only"
    `fmx apps add` needs an editable workspace (the default `mount` runtime). On an `image` bench, app code is baked into the image: ship changes with `fmx bake` then `fmx switch`.

    Runtime is fixed at create time; if you need an editable copy of what an image bench runs, create a new bench with `fmx create NAME --apps-from REPO:TAG`. See the [Deployment guide](../deploy/index.md).

## Private repos

Give fmx a token with `--github-token` (`-t` on `fmx create`), or set `GITHUB_TOKEN` in the environment. The flag exists on both `fmx create` and `fmx apps add`:

```bash
fmx create mybench --apps org/private-app:main --github-token YOUR_TOKEN
```

fmx uses the token for that one run only. It is never written to `bench_config.toml`, so a later `fmx apps add` for the same private app needs the token passed again.

For an `org/repo` spec, fmx tries authentication in order: the token first, then plain HTTPS, then SSH with whatever keys the host has. A spec given as a full HTTPS or SSH URL is cloned from that URL only, no fallback.

!!! tip "SSH instead of a token"
    Give the app as an SSH URL (`git@github.com:org/repo:main`) and fmx clones with the host's keys. Nothing to pass, nothing to type twice.

!!! tip "Manual git access inside the container"
    `fmx apps add` itself clones on your machine, so it already reaches whatever keys or agent you have there. For a manual git operation that has to run inside the container instead, for example a hand-run `bench get-app` or working directly in a mounted monorepo, use `fmx shell mybench --ssh-agent`.

    It forwards the ssh-agent already running on your machine for that one shell, so no key ever enters the container. It needs `SSH_AUTH_SOCK` set on Linux, macOS forwards automatically, and it is refused when `DOCKER_HOST` names a remote daemon: the agent it would forward lives on this machine, not that one.

## App string formats

```
erpnext                                    -> frappe/erpnext, repo default branch
erpnext:version-16                         -> frappe/erpnext, version-16 branch
frappe/erpnext:version-16                  -> organization/repo and branch
https://github.com/org/repo:main           -> full GitHub URL
git@github.com:org/repo:main               -> SSH URL for private repos
frappe/frappe:version-16#apps/frappe       -> monorepo subdirectory (repo#path/to/subdir)
frappe/erpnext:<40-char-sha>               -> full commit SHA as the ref
```

!!! tip "Monorepo apps"
    When an app lives inside a subdirectory of a larger repo, common in company monorepos, use the `#` separator: `org/repo:branch#apps/my-app`. FM clones the repo once and picks the right subdirectory.

## Removing an app

There is no `fmx` command for this. Use the bench CLI inside the bench:

```bash
fmx shell mybench/SITE -- bench remove-app erpnext
```

Naming the site exports `FRAPPE_SITE`, so the command lands on that site even on a bench serving several; a bare `fmx shell mybench` leaves it aimed at whatever `bench use` last wrote. Drop the site and everything after `--` for an interactive shell with the same access, the place for anything the `fmx` commands do not cover: `bench migrate`, `bench build`, `bench console`, and the rest.

!!! tip
    `fmx apps list mybench` prints what is actually installed on disk (`sites/apps.txt`, rewritten from the deployed image by every `fmx switch`).

    It also prints any `[[apps]]` recorded in `bench_config.toml`, normally nothing: fmx never writes that table, and it exists only in a config you wrote yourself for `fmx bake --config`.

    `fmx info mybench` lists the installed apps with the ref each one sits on and its commit.

    `fmx apps list mybench --json` and `fmx apps add ... --json` return the same facts as data, and `--fields` selects which ones come back.

    On `apps list`, `installed` comes back `null`, not `[]`, when there is no `sites/apps.txt` to read: an image-runtime bench with no mounted sites directory. fmx is saying it does not know what is installed, not that nothing is.

## Updating or switching an app's version

`fmx apps add` also works on apps that are already installed; it grafts the requested ref onto the running bench:

```bash
# Move an installed app to another branch or tag, on every site the bench serves
fmx apps add mybench/all erpnext:version-16

# Several apps at once
fmx apps add mybench/all erpnext:version-16 hrms:version-16
```

For each app, FM replaces the code with a fresh clone at the requested ref, reinstalls dependencies, and rebuilds that app's assets, whether or not a site is named.

Naming a site (`mybench/SITE` or `mybench/all`) is what installs the new code into that site: it runs `bench migrate` there and cycles web and worker.

A bare `fmx apps add mybench erpnext:version-16` only grafts the code, the same as fetching a new app.

The replaced code is **stashed, never deleted**: it moves to a timestamped `.fm-apps-stash-*` directory inside the workspace, and FM prints the path, because it may hold uncommitted work. Nothing prunes it, so delete it yourself once you have looked.

!!! note "Ctrl-C mid-install is safe to resume"
    On `mybench/all` or `mybench/SITE`, interrupting `fmx apps add` after it has started installing leaves the web and worker processes restarted onto the new code regardless of how many sites finished migrating, so a half-done run never serves new app files against an old schema.

    It reports which sites migrated and which did not, and re-running `fmx apps add mybench/SITE ...` for the rest is safe.

!!! note "Draining, not just cycling"
    `fmx apps add` drains RQ workers by default. Before installing or migrating, it suspends them and waits, up to `[workers].drain_timeout` (300 seconds by default), for in-flight jobs to finish, then cycles the web and worker supervisor processes and resumes the workers.

    A drain that times out changes nothing: the workers resume and the command exits non-zero, so raise `[workers].drain_timeout` or re-run in a quieter window. `--no-drain` skips the wait instead, interrupting whatever is in flight.

    See [Background jobs](../concepts/background-jobs.md) for how draining works across every fmx command that does it, and [`[workers]`](../reference/configuration/deploy.md#workers) for the timeouts.
