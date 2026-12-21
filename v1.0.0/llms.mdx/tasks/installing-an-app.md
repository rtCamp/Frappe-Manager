# Installing an app (/tasks/installing-an-app)

Name the apps on the create, and the bench comes up with them installed:

```bash
fmx create shop/erp.localhost --apps erpnext
```

This is the shape to reach for: fmx clones each app, builds the bench around them, installs them into the site and starts it, all from the one command. `--apps` is repeatable and the order you give is the install order, so a dependency goes before the app that needs it:

```bash
fmx create shop/erp.localhost --apps erpnext --apps hrms
```

For a bench that already exists, `fmx apps add` does the same work afterwards:

```bash
fmx apps add shop/all erpnext
```

That fetches `erpnext`'s code onto the bench, installs it into every site `shop` serves, runs `bench migrate` on each, and cycles the web and worker processes so the new app is live.

You never have to name Frappe itself: fmx puts it at the head of the app list either way, pinned to `version-16` when you leave the ref off. Everything else you pass installs after it, in the order you gave.

Check the list before paying for it. `--dry-run` prints the config a real create would write, including an `[[apps]]` entry per app with the ref it resolves to, so a typo in a repo name or a branch costs a second instead of a build:

```bash
fmx create shop/erp.localhost --apps erpnext --apps hrms --dry-run
```

```toml
[[apps]]
name = "erpnext"
repo = "frappe/erpnext"
ref = "develop"
```

The ref comes from the same `ls-remote` that checks the repository exists, so what you see is the branch the clone will take, not a guess.

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx apps list shop
fmx info shop
```

`fmx apps list shop` prints what is actually installed on disk (`sites/apps.txt`). `fmx info shop` lists installed apps with the ref each sits on and its commit. Add `--json` to either command (and `--fields` on `apps list`) to get the same facts as data instead of parsing text.

## Before you start [#before-you-start]

- The bench must already be running. `fmx apps add` refuses on a stopped bench.
- It holds the bench's lock for the length of the run, so a second `fmx apps add`, or any other fmx command touching the same bench, waits for this one to finish rather than racing it.
- Needs an editable workspace, the default `mount` runtime. An `image` bench bakes app code into the image: ship app changes with `fmx bake` then `fmx switch` instead. Runtime is fixed at create time.

## Picking what to install [#picking-what-to-install]

`fmx apps add` takes one of three addresses, which decide how far the install goes:

```bash
# Fetch and record on the bench, installed into nothing yet
fmx apps add shop erpnext

# Fetch and install into every site the bench serves
fmx apps add shop/all erpnext

# Fetch and install into one site only
fmx apps add shop/SITE erpnext
```

A bare `BENCH` stops after cloning: the app is recorded but not deployed, so a site created afterward picks it up. Naming a site goes further and deploys it there. `BENCH/all` reports a per-site failure and keeps going instead of stopping at the first.

The app itself can be given several ways:

| Form | Example |
| --- | --- |
| Short name | `erpnext` → `frappe/erpnext`, repo default branch |
| Short name with ref | `erpnext:version-16` |
| Full `org/repo` with ref | `frappe/erpnext:version-16` |
| HTTPS URL | `https://github.com/org/repo:main` |
| SSH URL | `git@github.com:org/repo:main` |
| Monorepo subdirectory | `frappe/frappe:version-16#apps/frappe` (`repo#path/to/subdir`) |
| Exact commit | `frappe/erpnext:<40-char-sha>` |

## Installing a private repo [#installing-a-private-repo]

```bash
fmx apps add shop org/private-app:main --github-token YOUR_TOKEN
```

`-t`/`--github-token` works the same on `fmx create`. Setting `GITHUB_TOKEN` in the environment does the same without passing it on the command line. Either way the token is used for that one run only and never written to `bench_config.toml`, so a later `fmx apps add` on the same private app needs it again.

For an `org/repo` spec, fmx tries the token first (when one is given), then plain HTTPS, retrying a brief network error up to three times; a host that gives no answer at all within 10 seconds fails on that first try instead of retrying. It falls back to SSH with whatever keys the host has only when HTTPS was refused for an access reason, not when the host was simply unreachable. GitHub answers a missing repository exactly like a private one, so for a GitHub repo that doesn't exist SSH is still tried, and the error says GitHub can't tell the two apart. A full HTTPS or SSH URL is cloned from that URL only, with no fallback: give the app as an SSH URL (`git@github.com:org/repo:main`) and fmx clones with the host's own keys, nothing to pass or type twice.

A manual git operation that has to run inside the container, for example a hand-run `bench get-app`, needs its own forwarding: `fmx shell shop --ssh-agent` forwards the ssh-agent already running on your machine for that one shell, so no key enters the container. It needs `SSH_AUTH_SOCK` set on Linux (macOS forwards automatically), and is refused when `DOCKER_HOST` names a remote daemon, since the agent it would forward lives on this machine, not that one.

## Removing an app [#removing-an-app]

There is no `fmx` command for this; use the bench CLI inside the bench:

```bash
fmx shell shop/SITE -- bench remove-app erpnext
```

Naming the site exports `FRAPPE_SITE`, so the command lands on that site even on a bench serving several.

## If something goes wrong [#if-something-goes-wrong]

- **Refuses to run**: the bench is stopped, or another fmx command already holds its lock. Start the bench, or wait for the other command to finish.
- **Interrupted partway (Ctrl-C) on `BENCH/all` or `BENCH/SITE`**: safe to resume. The web and worker processes are already restarted onto the new code regardless of how many sites finished migrating, so a half-done run never serves new app files against an old schema. fmx reports which sites migrated and which did not; re-run `fmx apps add shop/SITE ...` for the rest.
- **A drain times out**: `fmx apps add` suspends RQ workers before installing and waits up to `[workers].drain_timeout` (300 seconds by default) for in-flight jobs. If the wait outlasts that, nothing is changed, the workers resume, and the command exits non-zero. Raise the timeout or re-run in a quieter window; `--no-drain` skips the wait instead, interrupting whatever is in flight.
- **`apps list` shows `installed: null`**: not an empty list, a bench with no mounted `sites/apps.txt` to read (an image-runtime bench). fmx is saying it does not know, not that nothing is installed.

## Mechanism [#mechanism]

FM always clones the app fresh, installs its Python and Node dependencies, and builds its assets. `fmx apps add` also records any `[[apps]]` table a hand-written `bench_config.toml` carries for `fmx bake --config`; fmx itself never writes that table.