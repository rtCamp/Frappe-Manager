# FAQ and troubleshooting

Two halves: **something is broken** below, then **questions** about how fmx works. Both are on this page so you do not have to guess which one your problem is.

## Something is broken

### The site does not load at mybench.localhost

Work through these in order:

- Docker is running: `docker ps`
- The bench is listed and running: `fmx list`
- The global nginx proxy came up. It needs ports 80 and 443 on the host, so anything else already bound there will have stopped it: `fmx services start all`
- On Windows 10, `*.localhost` may not resolve; add a `hosts` entry as described in [Installation](getting-started/installation.md#windows)
- Still stuck? Read the log: `fmx logs mybench -f`, then [Reading logs](reference/logs.md)

### fmx warns about paused jobs, maintenance mode or mismatched containers, unprompted

An earlier command was killed, crashed, or lost its lock before it finished undoing what it started, and `fmx` reports what it left rather than touching it for you. Every command that changes a bench checks for these, right after it takes the bench's lock:

- **Jobs paused, nothing holding them.** "Background jobs on BENCH are paused, and no fmx command is running on it." Fix: `fmx jobs resume BENCH`.
- **Maintenance mode on, nothing holding it.** "Maintenance mode is on for BENCH, and no fmx command set it in this run." The fix also reloads the web process, so the site comes back within seconds instead of up to a minute later when Frappe's own config cache expires:
    - prod: `fmx shell BENCH -c 'bench --site SITE set-config -g maintenance_mode 0 && supervisorctl -c /opt/user/supervisord.conf signal HUP frappe-bench-frappe-web'`
    - dev: `fmx shell BENCH -c 'bench --site SITE set-config -g maintenance_mode 0 && supervisorctl -c /opt/user/supervisord.conf restart frappe-bench-dev:frappe-bench-frappe-dev'`
- **The scheduler paused, nothing holding it.** "The scheduler is paused for BENCH, and no fmx command holds its lock." Emails, backups and scheduled reports stop running. Fix: `fmx shell BENCH -c 'bench --site SITE set-config -g pause_scheduler 0'`.
- **Containers drifted from their compose file.** "N container(s) on BENCH do not match their compose file." This means a real change (a different image or a changed setting), not the label a rolling web swap leaves on its surviving containers, which fmx recognizes as current and never reports here.

    Fix: `fmx restart BENCH --recreate`, which drains in-flight jobs first (same as any restart, unless you add `--force`) and then recreates the containers from scratch instead of just restarting them in place.
- **Web and workers on different Pythons.** A `fmx update --python` killed between restarting the two leaves them running different interpreters. "BENCH's processes run different Python versions (web ..., workers ...)." Fix: `fmx restart BENCH`.

`fmx info BENCH` lists whichever of these apply under a `leftovers` section, and `fmx list` marks the bench, so you do not have to run a command and get warned to notice. A bench still parked mid-switch shows its own parked warning instead of these, since there the paused jobs and maintenance page are deliberate and `fmx switch` is what clears them.

### Docker images fail to pull

fmx reads the registry's own answer and names the fix in the error it prints, so start there. The causes it tells apart:

| What fmx says | What to do |
| --- | --- |
| rejected this host's stored credentials | `docker logout ghcr.io`. fmx's images are public, so no login is needed, and a stale or expired token is refused where no token at all would have worked |
| cannot run the credential helper named in `~/.docker/config.json` | install that helper, or delete the `credsStore`/`credHelpers` entry naming it. Nothing pulls at all while it is broken, public images included. A `config.json` copied from a Mac is the usual source: it names `docker-credential-desktop`, which a Linux host does not have |
| no such image is published | fmx publishes images for released versions only, so a git checkout or dev build has none. Install a released fmx, or build the images yourself with `Docker/build.sh` |
| could not reach the registry at all | DNS, the network, or an HTTP proxy. A proxy is the docker daemon's setting, not your shell's |
| is rate-limiting this host's anonymous pulls | `docker login docker.io` with any account, or wait. Most of the images fmx pulls (mariadb, postgres, redis, nginx-proxy, adminer, mailpit) come from Docker Hub |
| the TLS certificate is not trusted | an intercepting proxy. Add its CA to the docker daemon's trust store |
| the disk is full | `fmx prune`, `docker system prune` |
| refused an anonymous request | that image is private: `docker login <registry>`. fmx uses the daemon's credentials and holds none itself |

Retry with `fmx self update-images`, or by running the same command again if this was a first install. If pulls still fail, check the CLI logs for details: [Logs](reference/logs.md).

### fmx info says a site is missing or unmanaged

They are the two ways `bench_config.toml` and the disk can disagree, and they are opposites.

`unmanaged` is a site directory fmx has no record of, which is what `bench new-site` inside `fmx shell` leaves behind. fmx reports it and never touches it: it does not drop a schema it did not create, so `fmx delete BENCH --all-sites` will not take that database with it. Adopt it by recording it yourself, or remove the directory and its schema by hand.

`missing` is the reverse: a site recorded in `[sites]` with no `sites/<site>/site_config.json`. Frappe cannot open such a site, so it can be listed and routed while no command can act on it, and it is skipped when fmx decides which site is the bench's [primary](reference/configuration/bench-basics.md#primary-site). Clear the record with:

```bash
fmx delete mybench/ghost.localhost --yes
```

fmx will say it found no schema name to drop. That is the point of the message rather than an error: a schema is minted as `fm_<site>_<hex>` and the name is written only into the site config that is gone, so if a database was ever created for that site it is still on `mariadb` under a name only a listing can reveal.

### fmx shell lands on the wrong site

A command that names a bench without naming a site acts on the bench's primary, and the first thing that decides it is Frappe's own `default_site` in `common_site_config.json`. So `bench use other.localhost`, run inside a shell at any point in the past, moves it.

`fmx info mybench` shows which site fmx resolves to, marked `● primary`. To act on a different one, address it: `fmx shell mybench/other.localhost`. The [full resolution order](reference/configuration/bench-basics.md#primary-site) is in the configuration reference.

---

## Getting started

### How do I install Frappe Manager?

```bash
uv tool install --python 3.13 frappe-manager
```

`uv` owns that command, not fmx. For pipx, uvx, dev builds, and the prerequisites, see [Installation](getting-started/installation.md).

### How do I update fmx itself?

```bash
fmx self upgrade
fmx services migrate
fmx migrate all
```

The first updates the CLI. The second brings fmx's own config and the global services up to match it. The third brings your benches up to match those. `fmx migrate` refuses to run while the global services are behind, so do not skip a step. Details: [Upgrading fmx](getting-started/installation.md#upgrading-fmx).

### How do I remove fmx completely from a host?

```bash
fmx self uninstall
```

The plan comes first: every bench, the shared services, the images fmx pulled or built, and its dev CA in the host's trust stores, each with a size, before anything is touched.

A typed confirmation follows; `--dry-run` shows the plan without asking, `-y`/`--yes` skips the confirmation, and `--only` narrows the run to one or more of `benches`, `services`, `host`, `trust`.

fmx's own package stays installed; the command that removes it prints at the end.

Expect a password prompt. Some of what the containers leave behind, nginx-proxy's cache among them, is owned by root, and fmx marks that path `(needs sudo)` in the plan and runs `sudo rm -rf` on it to clear it.

Without sudo rights, being in the docker group is enough: fmx deletes the path instead from inside a throwaway root container mounted on only that path's parent, the same access the group already grants.

A path neither clears is reported with the manual command to finish it, and whatever is left will not stop the next `fmx create` from rebuilding what it needs.

### Can I run multiple benches on the same machine?

Yes. Each bench gets its own containers, workspace, apps and database schema. What is shared: a MariaDB server (`mariadb`) and a Postgres server (`postgres`), each running only while some bench on the host uses that engine, and one nginx proxy holding ports 80 and 443, which routes to the right bench by domain. `fmx list` shows them all.

### Why does `fm` print a deprecation warning?

`fm` and `fmx` install side by side and run the same program, but `fm` prints one line on stderr every time you run it and will be withdrawn in a later release. Switch scripts and cron jobs to `fmx`; nothing else changes. See [The fmx and fm names](getting-started/installation.md#the-fmx-and-fm-names).

### Can I use fmx alongside another web server on this machine?

Yes, move fmx off 80/443 first: `fmx services ports --http 8080 --https 8443`. Add `--bind 127.0.0.1` to keep fmx reachable only from a local front. On a host with no services yet this just records the setting; on an existing one it recreates the proxy. See [fmx services](commands/services.md).

### Where are fmx's own logs?

`~/frappe/logs/fm.log`. Every run is tagged with a correlation id, and a long or failing command narrates more detail there than the screen shows. See [Reading logs](reference/logs.md).

---

## Working with benches

### How do I install ERPNext?

At create time: `fmx create mybench --apps erpnext`. On an existing `mount` bench: `fmx apps add mybench erpnext`. Refs, private repos and monorepo layouts: [App management](guides/app-management.md).

### How do I check installed apps and versions?

```bash
fmx info mybench
```

### How do I use a private GitHub repo for an app?

Pass `--github-token YOUR_TOKEN`, or export `GITHUB_TOKEN` before running the command. Either works on `fmx create` and on `fmx apps add`, and fmx never writes the token to disk: it lives in memory for that one run and is gone when it finishes, so you pass it again next time.

Either way, fmx checks the repo and ref with `git ls-remote` before it starts building, so a bad token fails early.

See [App management](guides/app-management.md).

### How do I change the Administrator password?

Without losing data, using Frappe's own `bench` command inside the container:

```bash
fmx shell mybench -c "bench set-admin-password 'a-better-password'"
```

`fmx reset` also takes `--admin-pass`, but it reinstalls the site from scratch and destroys everything in it.

### How do I reset a bench to a clean state?

`fmx reset mybench` drops the site's database and reinstalls every app. All site data is lost, so back up first. It only works on the database server fmx owns: a bench with its own `[database]` config entry is refused, because that schema is not fmx's to drop. See [fmx reset](commands/reset.md).

### How do I back up my bench?

Backups are Frappe's job; fmx just runs the command for you. `bench backup --with-files` is a Frappe flag, not an fmx one:

```bash
fmx shell mybench -c "bench backup --with-files"
```

Where the files land, scheduled backups, and restoring: [Backup and restore](guides/backup-restore.md).

### How do I run bench commands like migrate or build?

`fmx shell` puts you in the bench container, where the `bench` CLI lives. fmx never wraps `bench` subcommands; you call them yourself.

```bash
fmx shell mybench                      # interactive shell
fmx shell mybench -c "bench migrate"   # one command, its exit code becomes fmx's
fmx shell mybench -- bench build       # same thing, everything after -- is the command
```

`fmx shell mybench --bench-console` gets you a Frappe console with `frappe` already initialised and connected.

### How do I share my bench for testing?

Create a temporary public URL with ngrok. An auth token is required; sign up at [ngrok.com](https://ngrok.com) if you don't have one.

```bash
fmx ngrok mybench --auth-token YOUR_TOKEN --save-token
```

`--save-token` writes it to fmx's config so later runs are just `fmx ngrok mybench`. Without either `--save-token` or `--no-save-token`, fmx asks. `NGROK_AUTHTOKEN` works too.

For a stable custom domain instead of a temporary URL, see [Domains](guides/domains.md).

### How do I enable HTTPS for my bench?

```bash
fmx ssl add mybench/example.com
```

The default HTTP-01 challenge needs the domain's A record pointing at this server and port 80 reachable from the internet. If you cannot open port 80, use `--challenge dns01` with saved provider credentials.

For a local bench that needs no public DNS at all, `--dev` issues from fmx's own CA. Already hold a certificate from your own issuer? Import it with `--custom --cert PATH --key PATH` instead of issuing one.

Behind Cloudflare's proxy (orange cloud), trust it once for the whole host with `fmx services trusted-proxies set --cdn cloudflare`, otherwise the origin's own redirect loops ([details](guides/ssl-topology.md#behind-proxy)).

Renewal is not automatic: run `fmx ssl renew all` from a daily cron. A certificate imported with `--custom` is the one exception; fmx never rotates it, re-import a fresh one instead. [Renewals and troubleshooting](guides/ssl-renewals.md) has step-by-step instructions for all of it.

---

## Workers and restarts

### How do I restart just the web server or just the workers?

`fmx restart mybench --no-workers` for web only, `fmx restart mybench --no-web` for workers only, or `--service NAME` (repeatable) for one named service such as `socketio`, `nginx`, or a single worker. Inside the container, `fmx` gives finer control. See [fmx restart](commands/restart.md) and [Inside the bench container](reference/bench-container.md).
