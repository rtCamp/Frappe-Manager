# Changing an app's version (/tasks/changing-an-apps-version)

```bash
fmx apps add mybench/all erpnext:version-16
```

This replaces `erpnext`'s code with a fresh clone at `version-16`, reinstalls its dependencies, rebuilds its assets, runs `bench migrate` on every site the bench serves, and cycles the web and worker processes. Several apps move in one call:

```bash
fmx apps add mybench/all erpnext:version-16 hrms:version-16
```

See [Installing an app](/tasks/installing-an-app#picking-what-to-install) for the full set of ways to write an app and ref (short name, `org/repo`, URL, monorepo subdirectory, exact commit).

## How to tell it worked [#how-to-tell-it-worked]

```bash
fmx info mybench
```

Lists each installed app with the ref it now sits on and its commit.

## Before you start [#before-you-start]

- The bench must already be running, and only one `fmx apps add` (or other fmx command touching the bench) can run against it at a time; a second one waits for the first to finish.
- Needs an editable workspace, the default `mount` runtime. On an `image` bench, ship the new version with `fmx bake` then `fmx switch` instead.

## Choosing how far the change goes [#choosing-how-far-the-change-goes]

The address decides whether the new code actually serves anything:

```bash
# Replace the code only, nothing deployed yet
fmx apps add mybench erpnext:version-16

# Replace the code and deploy it to every site
fmx apps add mybench/all erpnext:version-16

# Replace the code and deploy it to one site
fmx apps add mybench/SITE erpnext:version-16
```

For every form, FM replaces the code with a fresh clone at the requested ref, reinstalls dependencies, and rebuilds that app's assets, whether or not a site is named. Naming a site is what installs the new code into that site's database: it runs `bench migrate` there and cycles web and worker. A bare `BENCH` only grafts the code, same as fetching a new app.

<Callout type="info" title="The old code is stashed, not deleted">
The replaced code moves to a timestamped `.fm-apps-stash-*` directory inside the workspace, and FM prints the path, because it may hold uncommitted work. Nothing prunes it automatically: delete it yourself once you've looked.
</Callout>

## If something goes wrong [#if-something-goes-wrong]

- **Interrupted partway (Ctrl-C) on `BENCH/all` or `BENCH/SITE`**: safe to resume. The web and worker processes are already restarted onto the new code regardless of how many sites finished migrating, so a half-done run never serves new app files against an old schema. fmx reports which sites migrated and which did not; re-run `fmx apps add mybench/SITE ...` for the rest.
- **A drain times out**: before installing, fmx suspends RQ workers and waits up to `[workers].drain_timeout` (300 seconds by default) for in-flight jobs. If that wait is exceeded, nothing changes, workers resume, and the command exits non-zero. Raise the timeout, re-run in a quieter window, or pass `--no-drain` to skip the wait and interrupt whatever is in flight instead.