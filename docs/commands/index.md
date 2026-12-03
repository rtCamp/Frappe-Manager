# Commands

Every `fmx` command has a page here: arguments, options and worked examples. `fmx <command> --help` prints the same option list in the terminal.

<div class="grid cards" markdown>

-   :material-plus-circle:{ .lg .middle } **[Create a bench](create.md)**

    ---

    ```bash
    fmx create mybench
    fmx create mybench --apps erpnext
    ```

-   :material-play-circle:{ .lg .middle } **[Start and stop](start.md)**

    ---

    ```bash
    fmx start mybench
    fmx stop mybench
    ```

-   :material-console:{ .lg .middle } **[Run commands](shell.md)**

    ---

    ```bash
    fmx shell mybench
    fmx shell mybench -c "bench --version"
    ```

-   :material-certificate:{ .lg .middle } **[Add HTTPS](ssl.md)**

    ---

    ```bash
    fmx ssl add mybench/example.com
    fmx ssl add mybench/example.com --challenge dns01
    ```

</div>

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

## Flag conventions

Seven rules hold across every command, so a flag means the same thing everywhere.

**`--yes` / `-y` answers confirmation prompts.** It means "do the thing I typed, don't ask," and never expands what a command does. Every prompt defaults to No, so a bare Enter aborts. Under `--non-interactive`, an unanswered prompt refuses and names `--yes`.

**A decision that changes what happens gets its own named flag.** `--restore-db`, `--delete-backups`, `--skip-db-backup`, `--on-failure`: that kind of choice is never buried in a prompt alone, and `--yes` never answers it for you.

**`--force` selects a stronger action**, such as recreating containers, interrupting jobs, or renewing a certificate early. It never skips a question.

**`--dry-run` prints the plan and changes nothing.** Exit 0, never prompts. It's on every plan-first command: `create`, `delete`, `migrate`, `services migrate`, `prune`, `services prune`, `update`, `self uninstall`, `ssl ca remove`. It's the scriptable way to see a plan, because a non-interactive run without `--yes` refuses instead.

**The exit code answers "did the thing I typed happen?"** Declining a confirmation exits non-zero: the command was asked to act and did not. A non-interactive run without `--yes` gives that same answer, so a script can't tell a human saying no from a refused flag, and neither reads as success. A command that finds nothing to do, such as `fmx migrate` with no stale benches, exits 0: that one did finish.

**Exit 2 means the command line was wrong; exit 1 means fmx tried and could not.** A missing or invalid argument, an unknown flag, a bad value, a flag combination fmx refuses, or a name that doesn't exist is 2, whether Click caught it or fmx did: those are all "fix what you typed." A declined confirmation, a drain that timed out, docker being unreachable: those, and everything else fmx refuses or fails, are 1. A script can branch on 2 alone to mean "my invocation is broken," without enumerating messages. These two commands are the same mistake and answer the same way:

```bash
fmx create          # exit 2, caught by the parser
fmx info            # exit 2, caught by fmx
```

**Exit 130 means interrupted, on a command that runs until you stop it.** `fmx ngrok` is the one today: a tunnel is asked to run until stopped, so a Ctrl-C is it finishing rather than failing, and a caller that reads 130 as an unknown failure retries a run that was healthy. Everywhere else an interrupt is a failure and exits 1, which is the same answer as "fmx tried and could not" — a caller cannot currently tell a cancelled deploy from one that broke. Where an interrupt leaves a bench half-changed, the command says so and names what clears it.

**`--events` is the stream; a command's `--json` is the result.** They answer different questions and are deliberately not the same flag. `fmx --events json` describes what fmx did, as it happens: one JSON line per event, ending in a terminal exit event, useful for a CI log or a progress UI. A command's own `--json`, such as `fmx list --json`, returns the answer: one document on clean stdout, ready for `jq`. `--events` comes before the subcommand because it changes how everything is rendered; `--json` comes after it, because it belongs to that command. Docker Compose splits the same way, with `--progress json` against `ps --format json`.

A `--json` failure is the same envelope with `ok: false`: `error` is the reason in words, `next` lists commands to run, and `error_type` and `exit_code` are what you branch on, since the reason is written for a person and may be reworded. Every failure answers this way, including one fmx did not expect.

**`--json` implies `--non-interactive`**, the way `--events json` does. A command that would otherwise confirm refuses instead, naming the flag that answers it, rather than asking a question nobody is there to read. `--yes` still answers permission.

### Reading a plan before running it

Every command that plans before it acts returns that plan under `--dry-run --json`, changing nothing and exiting 0: `create`, `delete`, `update`, `prune`, `services prune`, `migrate`, `services migrate`, `self uninstall`, `ssl ca remove`.

```bash
fmx delete mybench --dry-run --json    # the sites, each schema, the backups, the images
fmx prune mybench --dry-run --json     # each category, its paths, and the bytes it frees
```

Sizes are raw byte counts, not the strings the human view formats, because `9583128576` can be compared and `~9.0 GB` cannot.

Each DRY-RUN document says which kind it is, so a reader branches on the answer rather than on knowing which command produced it. A real result carries no `kind`: `ok` already says the run finished, and the field exists only to separate the two things a dry run can return. `kind: "plan"` is a list of what would happen. `fmx create` answers `kind: "config"` instead: nothing exists yet, so there is no before-and-after to list, and what it returns is the bench_config your `--config` file and your flags resolved to.

A failure carries its own facts the same way. `fmx switch` that cannot finish returns `details` beside `error_type` and `exit_code`: the outcome, whether the bench is parked, whether a maintenance page is still up, how far it got, and the image the bench is running NOW — which after a rollback is not the one you asked for.

### Help as data

`--help --json` answers with what fmx can do instead of a page, so a program can discover the CLI without parsing one drawn for a terminal:

```bash
fmx --help --json              # every command: name, summary, whether it changes anything
fmx create --help --json       # one command: its arguments and flags as a JSON Schema, with examples
fmx ssl --help --json          # a group: the commands under it
```

Ask for the index first and one command second: the whole catalogue is around 97 KB, and the index is 11 KB. Each entry says `changes` — whether running it alters the host — and `json`, whether that command answers as data yet. A name fmx does not have is refused with the usual envelope and exit 2.

Under `--events json` a help page still prints on standard error, because stdout there is the stream of one run and a catalogue is not part of a run.

### The event vocabulary

Eleven event types, named after what fmx did rather than what it drew. The first line declares the schema version; fields may be added to the stream, but no field already emitted will be renamed or change meaning. Event types are additive too: a reader must ignore a type it doesn't recognise rather than treat the line as malformed, and a new type doesn't bump the version.

| Event | When | Carries |
|---|---|---|
| `run.started` | first line of every run | `v`, fmx version, `argv` |
| `step.started` / `step.finished` | fmx opens or closes a unit of work | `step`, and `ok` on finish |
| `command.started` | fmx runs a child process | `cmd`, `argv` |
| `command.output` | that process writes a line | `cmd`, `stream` (`out`/`err`), `text` |
| `command.finished` | that process exits | `cmd`, `exit`, and `expected` when fmx asked for a failure |
| `effect` | fmx changed something | `text`, `changed` |
| `result` | the command's own answer | `data` or `text` |
| `warning`, `error` | as they occur | `text`, or `error` and `exception` |
| `run.finished` | last line of every run | `ok`, `code` |

A command line fmx refuses is an `error` event like any other: the reason, click's own exception class in `exception`, and the `--help` that explains it in `next`; the stream is then sealed with exit 2. An `error` event carries whatever the `--json` envelope carries about the same failure — the two differ in shape and timing, never in which facts exist.

`expected: true` on a `command.finished` means fmx ran that child knowing it might fail and does not mind: a readiness poll's `curl` exits 7 while the container is still booting, and a database probe's non-zero IS the answer it reads. A watcher looking for trouble should ignore those and react to the rest. A poll fmx has not marked still reads as a failure, which is the safe direction to be wrong in.

`effect` is the one to read if you want to know what a run did to the host: a container restarted, a certificate issued, a schema dropped. `changed` is `false` on the deliberate non-changes a program still needs: a database left in place, a backup skipped because nothing changed, a `--test-ca` rehearsal that issues a real certificate and deploys nothing. Absence can't say those things, since absence is also what a crash looks like.

Every event carries `level` (`info`, `warn` or `error`), so finding what went wrong is one field rather than three shapes read together, and `ts`, the moment it was written, in UTC. Live, `ts` tells you nothing your own clock does not; in a stream saved to a file it is the only way to see where a six-minute run spent its time, since `duration_ms` on the last line is the total. Text fields are plain: the terminal's styling is stripped before an event is written.

Every event also carries `run`, the same correlation id fmx stamps on each line of `~/frappe/logs/fm.log`, and every `command.*` event carries `cmd`, the same four characters that tag that command's lines in the log. A run's stream and its log file can be read against each other:

```bash
fmx --events json restart mybench.localhost > run.jsonl
jq -r 'select(.event=="command.started") | "\(.cmd)  \(.argv)"' run.jsonl
grep 'cmd=a3f1' ~/frappe/logs/fm.log     # the same command, in the log
```

A step is a unit of work opening, not a sentence fmx printed. A command that polls while it waits, `fmx update` draining its queue, re-states its progress every few seconds; that narration never reaches this stream, so a wait of any length is one `step.started` and one `step.finished`.

The stream always ends with `run.finished`. A reader who has seen it knows nothing more is coming, which is the one thing tailing a pipe can't tell you on its own.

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

`fmx info` names more than a bench's own state: when the registry has published a newer build than the one the host is running, a `newer` row under the image says so and names the fix. On an image bench that is `docker pull` of the app image and its nginx partner (when one is recorded), then `fmx switch BENCH IMAGE` to move the bench onto them. On a mount bench, which runs fmx's own stock image, it is `fmx self update-images`, then `fmx restart BENCH --recreate`. `fmx self update-images --check` asks the same question for every image fmx's own stack runs (the shared services, and a mount bench's stock frappe/nginx images), print-only, before you commit to the pull: `fmx self update-images` is what actually catches those up.
