# Commands (/lookup/commands)

Every `fmx` command has a page here: arguments, options and worked examples. `fmx <command> --help` prints the same option list in the terminal.

## What you address [#what-you-address]

Most commands take an address, not a bare name. A bench holds one or more sites, so an address says which of the two you mean:

| Form | Means |
|---|---|
| `mybench` | the bench, or its primary site where a command acts on one site |
| `mybench/site1.localhost` | one named site in that bench |
| `mybench/example.com` | one hostname, where the command is about domains |
| `mybench/all` | every site in that bench |
| `all` | every bench fmx manages |

`all` is always an address, never a flag: it goes where a bench name would, as in `fmx migrate all`, and no command accepts it as an option. Which forms a given command accepts is on its own page, and in `fmx <command> --help`. [Bench, site, domain](/understand#bench-site-domain) explains why a bench and a site are different things.

### Leaving the address out [#leaving-the-address-out]

Omit it entirely and fmx asks, offering exactly the forms that command accepts. A command taking `BENCH` asks only which bench; one taking `BENCH(/SITE)` then asks which address, listing the bench itself alongside each of its sites, because the bare form has its own meaning — `fmx update mybench --upload-limit 50M` sets the bench default, `fmx update mybench/shop.localhost --upload-limit 50M` sets that one site's. `mybench/all` appears where the command accepts it.

Three cases are not asked about: a bench serving one site, a bench you named on the command line, and a bench implied by the directory you are standing in. A bench another command is working on is listed as `mybench  (busy: create)`; it stays selectable, since that command can finish while you are reading, and the refusal — if it comes — names what holds it.

With `--non-interactive`, or any time fmx is not attached to a terminal, nothing is asked: the command refuses and names the argument to pass.

## Reading an option's shape [#reading-an-options-shape]

An option that takes a value shows its shape in place of `--flag TEXT`, the same way `BENCH(/SITE)` already does for an address above.

| Notation | Means | Example |
|---|---|---|
| `REPO[:TAG]` | the part in `[...]` is optional | `--app-image REPO[:TAG]` |
| `DOMAIN...` | repeat the flag, or give one comma-joined list | `--alias-domains DOMAIN...` |
| `[auto\|plain\|none]` | an enum: the value is exactly one of the listed words | `--progress [auto\|plain\|none]` |
| `TEXT` | free text with no further shape, such as a password | `--password TEXT` |

The same name always means the same shape: `DOMAIN` is a hostname and `REPO[:TAG]` is a docker image reference on every command that takes one, not just the ones shown here. Each command's own page lists which options it has.

## Global options [#global-options]

These come before the subcommand and work everywhere.

| Option | Default | Description |
|---|---|---|
| `-v`, `--verbose` | off | Show more on screen: `-v` what fmx changed and ran, `-vv` why it chose it |
| `--log-level LEVEL` | `warning` | Set the level directly instead of counting `-v`: `info` matches `-v`, `debug` matches `-vv`. Also accepts `error` |
| `--no-color` | off | Render without colour. `NO_COLOR` in the environment does the same |
| `--progress [auto\|plain\|none]` | `auto` | How progress is drawn: `auto` animates at a terminal, `plain` prints one line per step, `none` prints nothing at all. `--non-interactive` and `--events json` both imply `plain` |
| `-n`, `--non-interactive` | off | Never prompt. A prompt that would have been shown becomes an error naming the flag that answers it |
| `--events json` | off | Stream what fmx is doing as one JSON line per event (JSONL). Implies `--non-interactive` |
| `-V`, `--version` | | Print the fmx version and exit |

## The scripting contract [#the-scripting-contract]

What `--yes`, `--force`, `--dry-run` and a command's own `--json` each mean, how exit codes map to success and failure, and the event stream `--events json` emits: rules that hold across every command, for a program rather than a person at a terminal. That contract now lives on [Driving fmx from a script or an agent](/lookup/scripting).

## Bench lifecycle [#bench-lifecycle]

| Command | What it does |
|---|---|
| [`fmx create`](/lookup/commands/create) | Build a new bench and start it |
| [`fmx start`](/lookup/commands/start) | Bring a stopped bench's containers up |
| [`fmx stop`](/lookup/commands/stop) | Shut a bench's containers down, keeping all data |
| [`fmx restart`](/lookup/commands/restart) | Restart web and workers through supervisor, whole containers, or a rolling swap that minimises downtime |
| [`fmx delete`](/lookup/commands/delete) | Remove a bench directory, and optionally its database |
| [`fmx reset`](/lookup/commands/reset) | Drop the database and reinstall every app from scratch |
| [`fmx list`](/lookup/commands/list) | Every bench with its status, runtime and apps |
| [`fmx info`](/lookup/commands/info) | One bench's URL, credentials, apps and service state |

## Working on a bench [#working-on-a-bench]

| Command | What it does |
|---|---|
| [`fmx shell`](/lookup/commands/shell) | A shell, a single command, or the Frappe console inside the bench |
| [`fmx code`](/lookup/commands/code) | Open the bench in VS Code or Zed, attached to its container |
| [`fmx logs`](/lookup/commands/logs) | Show or follow a bench service's log |
| [`fmx compose`](/lookup/commands/compose) | Raw `docker compose` against a bench, with its compose files already wired up |

## Changing a bench [#changing-a-bench]

| Command | What it does |
|---|---|
| [`fmx update`](/lookup/commands/update) | Change environment, developer mode, restart policy, Python or Node version, upload limit, database CA and Redis endpoints. Plan-first |
| [`fmx apps`](/lookup/commands/apps) | Fetch an app onto a bench, install it into one site or all, and list what is installed |
| [`fmx domain`](/lookup/commands/domain) | Add, remove and list a bench's alias domains |
| [`fmx tools`](/lookup/commands/tools) | Start, stop and inspect the bench's Adminer and Mailpit containers |
| [`fmx telemetry`](/lookup/commands/telemetry) | Turn New Relic reporting on or off, and report whether it is reporting |
| [`fmx jobs`](/lookup/commands/jobs) | Pause or resume a bench's background job queue (RQ workers) |
| [`fmx ngrok`](/lookup/commands/ngrok) | Expose a local bench to the internet through an ngrok tunnel |

## Access control [#access-control]

| Command | What it does |
|---|---|
| [`fmx auth`](/lookup/commands/auth) | Put HTTP basic auth in front of the site, the admin tools, or both |
| [`fmx maintenance`](/lookup/commands/maintenance) | Serve a maintenance page for a bench's domains, with allow lists and a bypass URL |
| [`fmx ssl`](/lookup/commands/ssl) | Issue, import, renew, list and remove certificates; manage DNS credentials and the dev CA |

## Deployment [#deployment]

| Command | What it does |
|---|---|
| [`fmx bake`](/lookup/commands/bake) | Provision a bench's apps into an immutable image, from a bench or standalone in CI |
| [`fmx switch`](/lookup/commands/switch) | Point a bench at an image, or roll back to the previous one |
| [`fmx prune`](/lookup/commands/prune) | Reclaim a bench's disk: old releases, old backup sessions, oversized logs |

The full workflow is in the [Deployment guide](/lookup/configuration/deploy).

## Host and shared services [#host-and-shared-services]

| Command | What it does |
|---|---|
| [`fmx services`](/lookup/commands/services) | Manage the shared MariaDB and nginx proxy: info, migrate, start, stop, restart, shell, ports, trusted-proxies, prune |
| [`fmx migrate`](/lookup/commands/migrate) | Bring benches up to the installed fmx version, with backups and rollback |
| [`fmx self`](/lookup/commands/self) | Upgrade fmx, pull images, stop everything fmx manages, or uninstall it |