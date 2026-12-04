# Commands

Every `fmx` command has a page here: arguments, options and worked examples. `fmx <command> --help` prints the same option list in the terminal.

## What you address

Most commands take an address, not a bare name. A bench holds one or more sites, so an address says which of the two you mean:

| Form | Means |
|---|---|
| `mybench` | the bench, or its primary site where a command acts on one site |
| `mybench/site1.localhost` | one named site in that bench |
| `mybench/example.com` | one hostname, where the command is about domains |
| `mybench/all` | every site in that bench |
| `all` | every bench fmx manages |

`all` is always an address, never a flag: it goes where a bench name would, as in `fmx migrate all`, and no command accepts it as an option. Which forms a given command accepts is on its own page, and in `fmx <command> --help`. [Bench, site, domain](../concepts/index.md#bench-site-domain) explains why a bench and a site are different things.

## Global options

These come before the subcommand and work everywhere.

| Option | Default | Description |
|---|---|---|
| `-v`, `--verbose` | off | Show more on screen: `-v` what fmx changed and ran, `-vv` why it chose it |
| `--log-level TEXT` | `warning` | Set the level directly instead of counting `-v`: `info` matches `-v`, `debug` matches `-vv`. Also accepts `error` |
| `--no-color` | off | Render without colour. `NO_COLOR` in the environment does the same |
| `--progress VALUE` | `auto` | How progress is drawn: `auto` animates at a terminal, `plain` prints one line per step, `none` prints nothing at all. `--non-interactive` and `--events json` both imply `plain` |
| `-n`, `--non-interactive` | off | Never prompt. A prompt that would have been shown becomes an error naming the flag that answers it |
| `--events json` | off | Stream what fmx is doing as one JSON line per event (JSONL). Implies `--non-interactive` |
| `-V`, `--version` | | Print the fmx version and exit |

## The scripting contract

What `--yes`, `--force`, `--dry-run` and a command's own `--json` each mean, how exit codes map to success and failure, and the event stream `--events json` emits: rules that hold across every command, for a program rather than a person at a terminal. That contract now lives on [Driving fmx from a script or an agent](../reference/scripting.md).

## Bench lifecycle

| Command | What it does |
|---|---|
| [`fmx create`](create.md) | Build a new bench and start it |
| [`fmx start`](start.md) | Bring a stopped bench's containers up |
| [`fmx stop`](stop.md) | Shut a bench's containers down, keeping all data |
| [`fmx restart`](restart.md) | Restart web and workers through supervisor, whole containers, or a rolling swap that minimises downtime |
| [`fmx delete`](delete.md) | Remove a bench directory, and optionally its database |
| [`fmx reset`](reset.md) | Drop the database and reinstall every app from scratch |
| [`fmx list`](list.md) | Every bench with its status, runtime and apps |
| [`fmx info`](info.md) | One bench's URL, credentials, apps and service state |

## Working on a bench

| Command | What it does |
|---|---|
| [`fmx shell`](shell.md) | A shell, a single command, or the Frappe console inside the bench |
| [`fmx code`](code.md) | Open the bench in VS Code attached to its container |
| [`fmx logs`](logs.md) | Show or follow a bench service's log |
| [`fmx compose`](compose.md) | Raw `docker compose` against a bench, with its compose files already wired up |

## Changing a bench

| Command | What it does |
|---|---|
| [`fmx update`](update.md) | Change environment, developer mode, restart policy, Python or Node version, upload limit, database CA and Redis endpoints. Plan-first |
| [`fmx apps`](apps.md) | Fetch an app onto a bench, install it into one site or all, and list what is installed |
| [`fmx domain`](domain.md) | Add, remove and list a bench's alias domains |
| [`fmx tools`](tools.md) | Start, stop and inspect the bench's Adminer and Mailpit containers |
| [`fmx telemetry`](telemetry.md) | Turn New Relic reporting on or off, and report whether it is reporting |
| [`fmx jobs`](jobs.md) | Pause or resume a bench's background job queue (RQ workers) |
| [`fmx ngrok`](ngrok.md) | Expose a local bench to the internet through an ngrok tunnel |

## Access control

| Command | What it does |
|---|---|
| [`fmx auth`](auth.md) | Put HTTP basic auth in front of the site, the admin tools, or both |
| [`fmx maintenance`](maintenance.md) | Serve a maintenance page for a bench's domains, with allow lists and a bypass URL |
| [`fmx ssl`](ssl.md) | Issue, import, renew, list and remove certificates; manage DNS credentials and the dev CA |

## Deployment

| Command | What it does |
|---|---|
| [`fmx bake`](bake.md) | Provision a bench's apps into an immutable image, from a bench or standalone in CI |
| [`fmx switch`](switch.md) | Point a bench at an image, or roll back to the previous one |
| [`fmx prune`](prune.md) | Reclaim a bench's disk: old releases, old backup sessions, oversized logs |

The full workflow is in the [Deployment guide](../deploy/index.md).

## Host and shared services

| Command | What it does |
|---|---|
| [`fmx services`](services.md) | Manage the shared MariaDB and nginx proxy: info, migrate, start, stop, restart, shell, ports, trusted-proxies, prune |
| [`fmx migrate`](migrate.md) | Bring benches up to the installed fmx version, with backups and rollback |
| [`fmx self`](self.md) | Upgrade fmx, pull images, stop everything fmx manages, or uninstall it |
