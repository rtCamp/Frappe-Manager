# When something is broken (/troubleshoot)

Start from what you see, not from a job you wanted to do.

## The site is unreachable [#the-site-is-unreachable]

**Symptom:** the bench's URL does not load at all, in any browser.

**Confirm, in this order.** The first one that fails is the cause:

1. Docker is running: `docker ps`
2. The bench is listed and running: `fmx list`
3. The global nginx proxy came up. It needs ports 80 and 443 on the host, so anything else already bound there will have stopped it: `fmx services start all`
4. On Windows 10, `*.localhost` may not resolve; add a `hosts` entry as described in [Running fmx on Windows](/tasks/run-fmx-on-windows)
5. Still stuck? Read the log: `fmx logs mybench -f`, then [Which log answers which question](#which-log-answers-which-question)

`fmx create`, `start`, `restart`, `domain add` and `ssl add` wait up to 60 seconds for the shared proxy to confirm it picked up the change, and warn rather than hide it when the proxy is merely slow to re-render:

```text
mybench is running, but the proxy is not serving it yet: run `fmx info mybench` to check
```

That warning means wait a moment and re-check with `fmx info`, not that step 3 above failed. The same 60 seconds is also the ceiling when the proxy container itself is paused or wedged, not just slow: the wait reads the proxy's config through a `docker exec` bounded by whatever time is left on the clock, so a frozen `fm_nginx-proxy` still ends in the warning above rather than hanging the command forever.

`fmx create` and `fmx start` wait up to 120 seconds (`wait-for-it`, bounded the same way against a frozen container) for the bench's own database and Redis to answer before giving up; a mariadb or redis that never responds fails the command instead of hanging it:

```text
mybench : Waiting for service mariadb:3306 timed out. 120
```

## HTTPS shows a certificate error [#https-shows-a-certificate-error]

**Confirm and fix.** Find the one you are seeing:

| What you see | Confirm | Fix |
|---|---|---|
| Browser shows `NET::ERR_CERT_DATE_INVALID` | `openssl s_client -connect example.com:443 -servername example.com < /dev/null 2>&1 \| grep -E "^(depth\|verify\|subject\|issuer)"` shows an expired date | [Keep certificates renewed](/tasks/keep-certificates-renewed#if-it-does-not-work-the-first-time) |
| Browser shows `NET::ERR_CERT_COMMON_NAME_INVALID` | `fmx ssl list mybench` shows which domains the certificate actually covers | [Issue an HTTPS certificate](/tasks/issue-https-certificate#if-it-does-not-work-the-first-time) |
| A `--dev` certificate is untrusted in the browser, but fine in `curl` | The same URL works in `curl` but not Firefox or Chrome | [Issue a local development certificate](/tasks/issue-a-local-development-certificate#if-it-does-not-work-the-first-time) |
| `ERR_TOO_MANY_REDIRECTS` behind Cloudflare | The domain is proxied (orange-clouded) in the Cloudflare dashboard | [Run fmx behind a proxy or CDN](/tasks/run-fmx-behind-a-proxy-or-cdn#if-it-does-not-work-the-first-time) |
| `fmx ssl add` refuses outright, or HTTP-01 never completes | `dig +short example.com` and `curl -v http://example.com/.well-known/acme-challenge/test` | [Issue an HTTPS certificate](/tasks/issue-https-certificate#if-it-does-not-work-the-first-time) |
| DNS-01 (Cloudflare) challenge fails | `fmx ssl dns-config cloudflare --show` | [Issue a certificate when port 80 is closed](/tasks/issue-certificate-when-port-80-is-closed#if-it-does-not-work-the-first-time) |
| The renewal cron ran last night and nothing renewed | Run `fmx ssl renew all` by hand and read the real error; cron's minimal `PATH` is the usual cause | [Keep certificates renewed](/tasks/keep-certificates-renewed#if-it-does-not-work-the-first-time) |

## Bench creation failed partway through [#bench-creation-failed-partway-through]

**Symptom:** `fmx create` exits non-zero and the bench is left half-built.

**Meaning:** fmx leaves the half-built bench and its containers in place on purpose, so you can inspect what went wrong; the error names the log file.

**Fix.** What happens next depends on how you ran it:

- Run interactively, fmx asks whether to remove the bench and its containers.
- Run non-interactively (`-n`, no TTY, a CI runner), fmx declines on your behalf and prints the path and the command to remove it yourself: `fmx delete shop --yes`.
- Add `--remove-on-failure` to skip the question and always clean up. The command still exits non-zero either way: cleaning up is not the same as succeeding.

```bash
fmx create shop/erp.localhost --apps erpnext --remove-on-failure
```

## A command looks stuck [#a-command-looks-stuck]

**Symptom:** fmx sits on one line and nothing moves.

**What to read first.** A step that outlives two seconds grows a counter, and where the step has a deadline it shows that too:

```
⚙️  Draining RQ workers · 18s/120s
```

A counter that is still climbing means fmx is waiting on something, not wedged. The number after the slash is when it gives up by itself, so a drain at `18s/120s` has a hundred seconds to go before it refuses.

**A step with no number after the slash has no deadline**, because the thing it waits on has none to quote: a `docker pull`, a `git clone`, a database dump, `bench build`. Those end when they end, and the elapsed count is the only honest signal fmx can give.

**Some waits show nothing at all, and that is Docker, not fmx.** `docker pull` writes no progress when its output is a pipe rather than a terminal, which is how fmx runs it: measured on a 2.25 GB image, zero output for 22 seconds and then every line at once. The counter beside the step is what to watch there.

**When a child does print progress**, such as `bench migrate` during a deploy or an app install, its last lines appear under the step, redrawing in place. A bar that stops advancing while the counter keeps climbing is the one shape worth investigating: that is the child stalled, not fmx.

**Confirm from outside** if you want certainty about which container is busy:

```bash
fmx logs mybench --service frappe
```

## fmx warns about something, unprompted [#fmx-warns-about-something-unprompted]

**Symptom:** a command you ran for another reason opens by warning about state it did not create.

**Meaning:** an earlier command was killed, crashed, or lost its lock before it finished undoing what it started, and fmx reports what it left rather than touching it for you. Every command that changes a bench checks for these, right after it takes the bench's lock:

| What fmx reports | Meaning | Fix |
|---|---|---|
| "Background jobs on BENCH are paused, and no fmx command is running on it." | A paused-jobs hold with nothing still holding it. | `fmx jobs resume BENCH` |
| "Maintenance mode is on for BENCH, and no fmx command set it in this run." | Same, for maintenance mode. | prod: `fmx shell BENCH -c 'bench --site SITE set-config -g maintenance_mode 0 && supervisorctl -c /opt/user/supervisord.conf signal HUP frappe-bench-frappe-web'`. dev: swap the last command for `supervisorctl -c /opt/user/supervisord.conf restart frappe-bench-dev:frappe-bench-frappe-dev`. The reload brings the site back in seconds instead of waiting for Frappe's own config cache to expire. |
| "The scheduler is paused for BENCH, and no fmx command holds its lock." | Emails, backups and scheduled reports have stopped running. | `fmx shell BENCH -c 'bench --site SITE set-config -g pause_scheduler 0'` |
| "N container(s) on BENCH do not match their compose file." | A real drift (a different image or a changed setting), not the label a rolling web swap leaves on its surviving containers, which fmx recognizes as current. | `fmx restart BENCH --recreate` |
| "BENCH's processes run different Python versions (web ..., workers ...)." | `fmx update --python` was killed between restarting the two. | `fmx restart BENCH` |
| "N interrupted job(s) on BENCH still show as running." | A `--no-drain` stop, restart, update or apps add killed a job mid-run; RQ hasn't caught up yet. | None needed: RQ marks it failed or retries it within about 10 minutes on its own. If BENCH was stopped, that clock only starts once it's running again. |

`fmx info BENCH` lists whichever of these apply under a `leftovers` section, and `fmx list` marks the bench, so you do not have to run a command and get warned to notice. A bench parked mid-switch (below) shows its own warning instead of these, since there the paused jobs and maintenance page are deliberate.

`fmx restart BENCH --recreate` above recreates the whole web and worker tier. Naming one container with `--service` scopes it down: `fmx restart BENCH --recreate --service NAME` replaces exactly that container and nothing else, and it works on every service alike, code or infra (nginx, redis).

## A command refuses, saying it could not drain [#a-command-refuses-saying-it-could-not-drain]

**Symptom:** a stop, restart, update, apps add, switch, `fmx migrate` or `fmx services migrate` exits without doing anything:

```
Drain timed out after 300s: workers still busy. Nothing was changed and the workers are still running, so the restart can be retried. Raise [workers].drain_timeout, wait for the jobs to finish, or re-run with --no-drain to interrupt them.
```

**Meaning:** a job really was still running, and fmx refuses to touch a bench mid-job rather than risk corrupting it. Nothing changed, and the suspend fmx placed has been lifted again, so the bench is exactly as it was.

**Fix.** Wait and re-run, raise [`[workers].drain_timeout`](/lookup/configuration/deploy#workers), or accept the loss with `--no-drain`.

A crashed worker used to cause this with no job running at all: its last registration stayed marked busy, and every drain then waited out the whole budget before refusing. `fmx stop` and every non-rolling restart now stop the worker containers before the bench's own redis, so that registration cannot outlive the queue that holds it.

`fmx migrate` and `fmx services migrate` hit this identical gate; the message's action name reads `bench migrate` or `services migrate` there instead of the command name above.

## A deploy or migration stopped halfway [#a-deploy-or-migration-stopped-halfway]

**Symptom:** `fmx info mybench` shows `parked`, with an unfinished switch section naming the target image, phase and backup location; a plain `fmx switch mybench <other-image>` refuses.

**Meaning:** a failure or a Ctrl-C after a site's migrate had started left the maintenance page up and the workers suspended on purpose, so nothing runs against a half-migrated schema until you decide what happens next.

**Fix:** finish it (`fmx switch mybench <image>`, the same image that was in progress), go back (`fmx switch mybench --previous --restore-db`), or accept it as is (`fmx switch mybench --dismiss`). The full three-way breakdown, including what each one restores and when it refuses, lives at [Recovering a parked switch](/tasks/roll-back-a-release#recovering-a-parked-switch).

## Migration refuses to run [#migration-refuses-to-run]

| What fmx says | Meaning | Fix |
|---|---|---|
| "fmx's global services & configuration are behind (vX < vY). Run 'fmx services migrate' first." | The bench tier never migrates the host-wide services tier as a side effect. | `fmx services migrate`, then `fmx migrate all` |
| "The `<engine>` datadir is parked mid-rollback at `<path>`. Starting the engine now would create an empty database over the gap. Resolve the rollback (or restore the parked directory by hand) before starting services." from `fmx services start <engine>`, `fmx services restart <engine>` (with or without `--recreate`) and `fmx services migrate`; `fmx migrate` ends the opening sentence with "Resolve that rollback (or restore the parked directory by hand) before migrating benches." instead, since it never starts the engine itself | A previous engine-upgrade rollback (the shared database's datadir or volume, moved aside mid-recovery) never finished, so the data at that path is not reliably the live datadir yet. All four commands now refuse identically; a sibling service, or the host's other database engine, still starts, since the guard is scoped to the engine the marker names. Until now, `fmx services migrate`'s own refusal reached only `fm.log`, so the console just showed a bare failed command; it is printed there too now. | Restore the parked directory by hand, then retry. Re-running `fmx services migrate` only resumes the rollback when the parked engine is already running: if it is stopped, the ordinary case right after a parked rollback, `fmx services migrate` hits this exact refusal instead of starting it over the gap. |
| "Run: `fmx migrate <bench>`" | That bench is behind the CLI you have installed. | `fmx migrate <bench>` |
| A migration refuses, naming `[schema]` as unknown | A missing or unparseable `[schema].version` in `bench_config.toml` reads as version `0.0.0`; fmx will not guess rather than risk re-running migrations against a state that may already be current. | If you know the real version (for example, a bench restored from a partial backup), write it into `bench_config.toml` by hand and re-run. |
| "Cannot migrate from v0.18.0. Minimum supported version is v0.19.0." | Migrations only reach back to v0.19.0; anything older needs the path the message prints. | No single command does this today: install each intermediate fmx version in turn (starting at v0.19.0) and run `fmx services migrate` / `fmx migrate all` at each stop before moving to the next. See [Migrations](/lookup/migrations#minimum-supported-version). |
| "Bench not found at `~/frappe/sites/...`" after upgrading | 1.0.0 moved benches to `~/frappe/benches`; something still names the old folder | Look under `~/frappe/benches`; `fmx list` always shows the real set |

<Callout type="warn" title="Two gaps in the current docs">
Neither of the last two rows has a fully documented recovery path today: nothing says what to do when you do **not** know a bench's real version (only the "if you know it" case is covered), and nothing spells out the exact install commands for walking the v0.18.0 to v0.19.0 to v1.0.0 path hop by hop.
</Callout>

## Migration failed partway through [#migration-failed-partway-through]

**Symptom:** `fmx migrate` or `fmx services migrate` exits non-zero, or a kill left a bench stuck mid-migration.

**Walk through it step by step:** [Recovering from a failed migration](/tasks/recover-a-failed-migration). Read this section too rather than instead: the exact lines fmx prints, and what each one means, are here and not there.

**Confirm:** `fmx migrate <bench> --dry-run` shows what is still pending; the backup timestamps under `~/frappe/benches/<bench>/backups/migrations/` show what fmx already saved before touching anything.

**Fix:** the default `--on-failure=prompt` already asks whether to roll the bench back or leave it for a manual fix and retry; `--on-failure=rollback` answers that unattended, and `--on-failure=archive` (with `all`) sets failed benches aside while keeping the rest migrated. Restoring a saved dump by hand, and what to do when the backup itself is what failed, are covered in full at [Restoring a migration backup by hand](/lookup/backups#restoring-a-migration-backup-by-hand) and [When migration backups misbehave](/lookup/backups#when-migration-backups-misbehave). The decision tree behind `--on-failure` is explained at [Migrations](/lookup/migrations#on-failure).

A Ctrl-C mid-migration is caught the same way, not just terminated: fmx prints `Interrupted mid-migration (Ctrl+C)`, runs the interruption through the same `--on-failure` policy as any other failure (so the default still rolls the bench back), then re-raises, so the process exits as an interrupt rather than a plain failure.

If a bench is still down when the run ends, fmx leaves its maintenance page up on purpose rather than guess it is safe to lower:

```
BENCH: migration stopped with the maintenance page still up. Finish or recover the migration, then run 'fmx maintenance disable BENCH'.
```

Finish or recover the migration first; `fmx maintenance disable BENCH` only removes the page, not whatever stopped the bench.

A bench whose status fmx could not even read during the run is guarded all the same, but for a different reason, and the run says so three times, not once:

```
BENCH: could not read bench status (<error>); leaving it guarded rather than assuming it's safe.
BENCH: could not set up the RQ drain (<error>). Continuing without draining it.
BENCH: its state could not be read, so the maintenance page was left up rather than lowered over a bench nobody could check. Fix its compose file, then run 'fmx maintenance disable BENCH'
```

The first two print as the run goes: the first is why fmx raised the page for that bench anyway instead of skipping it, the second only fires if the same unreadable compose file also keeps fmx from draining its RQ queue. The third line is the exit line, and it means something different from the halted-run line above it: that one names a bench known to be down, so you finish or recover its migration before lowering the page. This one means fmx never found out either way, the bench may have migrated cleanly behind its own page, so fix whatever makes its compose file unreadable first, then run the same `fmx maintenance disable BENCH`.

A rollback can itself fail, partly or entirely:

```
Rollback incomplete: X could not be restored
Rollback failed: nothing could be restored (X)
```

`X` names what is still broken, not a generic failure: the global database engine, or a bench that never came back up. Nothing fmx already backed up is deleted when this happens; if the rollback ladder is fully exhausted, the error printed right after this line names the exact path to recover by hand.

## When fmx contacts the registry [#when-fmx-contacts-the-registry]

**Symptom:** a routine command reaches out to a registry, on a host where you believed every image was already present.

fmx fetches an image at six moments, and nowhere else:

| When | What it fetches |
|---|---|
| the first command on a host with no images yet | the stock set, only the ones absent |
| `fmx self update-images` | all of them, unconditionally: that is the whole command |
| creating the shared services | only what is absent |
| `fmx create` with a custom `--base-image` | that image |
| `fmx switch` to an image built elsewhere | that app image, and its nginx companion |
| the 1.0.0 migration's database rollback | the previous engine, so a rollback cannot strand a host without a database |

**Starting a container never fetches.** Every container fmx starts is started with the registry closed off, so a command that needs an image which is not there fails saying so rather than quietly downloading it. That is deliberate: on a rate-limited, metered or air-gapped host, a surprise fetch is worse than a refusal you can read.

**If something does reach out when the table above says it should not**, that is a bug worth reporting, with the command and `fmx logs` around it.

**No command reads the registry just to tell you something.** `fmx info` reports a newer published image from what fmx last learned, and says how old that knowledge is, so it works the same offline as on. Two commands refresh it: `fmx info BENCH --check-registry`, which asks about that bench's own image, and `fmx self update-images --check`, which asks about the stock set. Both read a manifest of a few hundred bytes and download no image.

## Docker images fail to pull [#docker-images-fail-to-pull]

fmx reads the registry's own answer and names the fix in the error it prints, so start there. The causes it tells apart:

| What fmx says | What to do |
|---|---|
| rejected this host's stored credentials | `docker logout ghcr.io`. fmx's images are public, so no login is needed, and a stale or expired token is refused where no token at all would have worked |
| cannot run the credential helper named in `~/.docker/config.json` | install that helper, or delete the `credsStore`/`credHelpers` entry naming it. Nothing pulls at all while it is broken, public images included. A `config.json` copied from a Mac is the usual source: it names `docker-credential-desktop`, which a Linux host does not have |
| no such image is published | fmx publishes images for released versions only, so a git checkout or dev build has none. Install a released fmx, or build the images yourself: `Docker/build.sh` runs from the repo root or from inside `Docker/`, either way |
| could not reach the registry at all | DNS, the network, or an HTTP proxy. A proxy is the docker daemon's setting, not your shell's |
| is rate-limiting this host's anonymous pulls | `docker login docker.io` with any account, or wait. Most of the images fmx pulls (mariadb, postgres, redis, nginx-proxy, adminer, mailpit) come from Docker Hub |
| the TLS certificate is not trusted | an intercepting proxy. Add its CA to the docker daemon's trust store |
| the disk is full | `fmx services prune` for fmx's own host-tier leftovers, `fmx prune BENCH` for one bench's, `docker system prune` for Docker's. Bare `fmx prune` is a usage error: it takes a bench |
| refused an anonymous request | that image is private: `docker login <registry>`. fmx uses the daemon's credentials and holds none itself |

Retry with `fmx self update-images`, or by running the same command again if this was a first install. If pulls still fail, check the CLI log for details: [Which log answers which question](#which-log-answers-which-question).

## A site is missing or unmanaged [#a-site-is-missing-or-unmanaged]

They are the two ways `bench_config.toml` and the disk can disagree, and they are opposites.

**`unmanaged`** is a site directory fmx has no record of, which is what `bench new-site` run inside `fmx shell` leaves behind. fmx reports it and never touches it: it does not drop a schema it did not create, so `fmx delete BENCH --all-sites` will not take that database with it. Adopt it by recording it yourself, or remove the directory and its schema by hand.

**`missing`** is the reverse: a site recorded in `[sites]` with no `sites/<site>/site_config.json`. Frappe cannot open such a site, so it can be listed and routed while no command can act on it. Clear the record with:

```bash
fmx delete mybench/ghost.localhost --yes
```

fmx will say it found no schema name to drop. That is the point of the message rather than an error: a schema is minted as `fm_<site>_<hex>` and the name is written only into the site config that is gone, so if a database was ever created for that site it is still on `mariadb` under a name only a listing can reveal.

## fmx shell lands on the wrong site [#fmx-shell-lands-on-the-wrong-site]

**Symptom:** a command that names a bench without naming a site acts on a site you did not expect.

**Meaning:** such a command acts on the bench's primary site, and the first thing that decides it is Frappe's own `default_site` in `common_site_config.json`. So `bench use other.localhost`, run inside a shell at any point in the past, moves it.

**Confirm:** `fmx info mybench` shows which site fmx resolves to, marked `● primary`.

**Fix:** address the site explicitly: `fmx shell mybench/other.localhost`. The full resolution order is in [Configuration: primary site](/lookup/configuration/bench-basics#primary-site).

## Frappe's AI agent stops working after a restart [#frappes-ai-agent-stops-working-after-a-restart]

**Symptom:** frappe's AI agent worked, and stopped after something recreated the bench's containers: `fmx stop` then `fmx start`, a switch, a reboot, a Docker daemon restart. `fmx restart` on its own does not cause this.

**Meaning:** frappe forks that daemon once, detached, and nothing restarts it, so it dies with the container it was forked in.

**Confirm.** Ask the daemon, inside the bench:

```bash
fmx shell mybench -c "bench flow-server status"
```

It answers `flow server running on ...` or `flow server not running`.

**Fix.** Have fmx supervise it instead of frappe: upgrade, and the 1.0.0 migration adopts every existing bench. On a bench created since, check [`flow_server`](/lookup/configuration/bench-basics#flow-server) is on. A bench on frappe older than v16 has no such daemon and is not broken.

## A command refuses saying something else is busy [#a-command-refuses-saying-something-else-is-busy]

**Symptom:** a command exits immediately with a line like one of these, instead of doing anything:

```
⛔ fmx is busy: bake (pid 4242) is running on this host. Waited 5s for it to finish; let it finish, then re-run.
⛔ migration (pid 4242) is in progress on this host; wait for it to finish and retry.
⛔ Bench mybench is busy: switch (pid 4242) is running on it. Let it finish, then re-run.
```

**Meaning:** two fmx processes tried to touch the same host-wide state, or the same bench, at once. fmx fences that with a lock file under `~/frappe/locks/`, so the pid named in the message is still running right now, not a stale leftover.

**Confirm:** `ps -p <pid>` against the pid named in the message. If it is genuinely gone and the refusal persists, that is a bug to report, not a lock to clear yourself.

**Fix:** let the named command finish, then re-run the one that was refused. Never `kill -9` an fmx process to get past this: that is exactly how a bench ends up parked, or carrying the leftover warnings above, instead.

See [Process locks](/lookup/locks) for which commands take which lock, and why observers like `fmx list` and `fmx info` never get fenced.

## Which log answers which question [#which-log-answers-which-question]

| Your situation | Check |
|---|---|
| A command itself failed or did not do what you expected | `~/frappe/logs/fm.log`, filtered to that run: `grep 'corr=<id>' ~/frappe/logs/fm.log` (the id is printed in the error) |
| A child process fmx ran (docker, acme.sh, git, bench) failed inside a command | The same file, filtered by its `cmd=<id>` tag instead |
| The site is slow or erroring for visitors | The bench's own nginx access log, `~/frappe/benches/<bench>/configs/nginx/logs/access.log` (JSON, one line per request) |
| A background job or the scheduler is not running | `~/frappe/benches/<bench>/workspace/frappe-bench/logs/worker.error.log` / `schedule.error.log` |
| A container exited or will not start | `fmx logs <bench> --service <service> -f` |
| The shared MariaDB, Postgres, or the global nginx proxy is misbehaving | `docker logs fm_mariadb` / `fm_postgres` / `fm_nginx-proxy` (Postgres has no log file at all, only container stdout) |
| You need everything one `fmx` run printed, to attach to a bug report | `fmx -vv <command>`, then the matching `corr=` lines in `fm.log` |

Full detail on each of these, including the `jq` recipes for the access log and the rotation rules: [Logs and debugging](/lookup/logs).