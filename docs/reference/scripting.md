# Driving fmx from a script or an agent

Everything here was run against this repo's `fmx` (`uv run fmx ...`; a packaged install may be older). It covers how a program, not a person at a terminal, discovers what fmx can do, reads a command's answer, and tells success from failure. Flag-by-flag detail for one command lives on that [command's own page](../commands/index.md); this page is about the machine-readable surface as a whole.

## Discover the CLI: `--help --json`

Three command lines answer three different questions:

```bash
fmx --help --json              # every command fmx has
fmx info --help --json         # one command's arguments and flags, as a JSON Schema
fmx ssl --help --json          # a group's own commands
```

The index, trimmed:

```json
{
  "v": 1, "ok": true,
  "result": {
    "commands": [
      {"name": "start", "summary": "Start what is stopped, from the files as they are, and nothing else.", "changes": true, "json": false},
      {"name": "info", "summary": "Show a bench's URL, credentials, apps, deploy history and live service state.", "changes": false, "json": true}
    ],
    "global_options": { "verbose": {"type": "integer", "flag": "--verbose"}, "log-level": {"...": "..."} },
    "concepts": { "addresses": "...", "flag_conventions": ["..."], "exit_codes": {"...": "..."} }
  }
}
```

A single command, trimmed to its schema:

```json
{
  "result": {
    "name": "info", "changes": false, "json": true,
    "input_schema": {
      "type": "object",
      "properties": {
        "benchname": {"type": "string", "hint": "BENCH"},
        "json": {"type": "boolean", "flag": "--json"},
        "fields": {"type": "string", "flag": "--fields"}
      }
    },
    "examples": [{"title": "Read one fact out of it", "argv": "mybench --json", "detail": "fmx info mybench --json | jq -r '.result.url'"}]
  }
}
```

A group, trimmed:

```json
{"result": {"name": "ssl", "commands": [
  {"name": "ssl renew", "changes": true, "json": true},
  {"name": "ssl list",  "changes": false, "json": true},
  {"name": "ssl remove", "changes": true, "json": false}
]}}
```

**Ask for the index first.** Measured on this tree: the index is 16,148 bytes, while fetching every command's own `--help --json` separately totals 183,456 bytes, over 11× more. A caller paying per token asks for one command's schema only once it knows the name.

A name fmx doesn't have is refused with the same envelope every failure uses, exit 2:

```bash
$ fmx nosuchcmd --help --json
{"v": 1, "ok": false, "result": null, "error": "No such command: nosuchcmd",
 "next": ["Run 'fmx --help --json' for every command"], "error_type": "NoSuchCommand", "exit_code": 2}
```

`concepts` in the index carries the same facts the rest of this page states as prose: `addresses`, `flag_conventions` and `exit_codes`, as data rather than words to parse. Under `--events json`, `--help` still prints on stderr, not into the event stream, because a catalogue isn't part of a run.

## Which commands answer as data

Not every command has a `--json` that returns a result; the index says so per command (`"json": true`/`false`), so ask the index rather than keeping your own list:

```bash
fmx --help --json | jq '.result.commands[] | select(.json) | .name'
```

A command that does supports `--fields key,key` to trim its result, and `--json` always wraps the answer the same way:

```bash
$ fmx list --json
{"v": 1, "ok": true, "result": []}
```

`result` is `null` on failure instead, and the envelope carries `error`, `error_type`, `exit_code` and `next` (commands to run). The shape is the same whether fmx expected the failure or not:

```bash
$ fmx info --json
{"v": 1, "ok": false, "result": null, "error": "No benches exist yet on this host",
 "next": ["Create one with 'fmx create <name>'"], "error_type": "MissingArgumentError",
 "exit_code": 2, "details": {}}
```

## Addresses: the thing an agent gets wrong first

Most commands take one address argument, not a bare name, and [What you address](../commands/index.md#what-you-address) is the human-readable version of the rule. What matters to a program is that the grammar is published: the catalogue's `concepts.addresses` names every form a command can take, so an agent reads the shape rather than guessing it.

| Form | Means |
|---|---|
| `BENCH` | one bench, by name |
| `BENCH(/SITE)` | bare bench = primary site; `BENCH/SITE` = one site |
| `BENCH(/DOMAIN)` | bare bench = primary site; `BENCH/DOMAIN` = one hostname |
| `BENCH(/SITE\|all)` | `BENCH/SITE` = one site; `BENCH/all` = every site |
| `BENCH\|all` | a bench, or `all` for every bench fmx manages |
| `BENCH(/DOMAIN)\|all` | one bench's domain, one bench, or every bench (`fmx ssl renew`) |

`all` is an address value, never a flag: nothing in the CLI accepts it as one.

## Flag conventions

Three rules hold across every command and don't have their own section below:

- **`--yes` / `-y` answers a confirmation prompt, and only that.** It means "do the thing I typed, don't ask," and never expands what a command does. Every prompt defaults to No, so a bare Enter aborts; under `--non-interactive` an unanswered prompt refuses and names `--yes` as the fix.
- **A decision that changes what happens gets its own named flag, never `--yes`.** `--restore-db`, `--delete-backups`, `--skip-db-backup`, `--on-failure` and the like are never buried in a bare confirmation.
- **`--force` selects a stronger action**, such as recreating containers, interrupting jobs, or renewing a certificate early. It never skips a question: that's what `--yes` is for.

`--dry-run`, exit codes, and `--events json` versus a command's own `--json` each get their own section below.

## Reading a plan first: `--dry-run`

`--dry-run` prints the plan, changes nothing, exits 0, and never prompts, so it is safe to run without `--yes` or a real bench. Combine it with `--json` to get the plan as data instead of prose:

```bash
$ fmx create demobench --dry-run --json 2>/dev/null
{"v": 1, "ok": true, "result": {"kind": "config", "config": {
  "name": "demobench", "environment": "dev", "runtime": "mount",
  "sites": {"demobench.localhost": {"alias_domains": [], "database": {"type": "mariadb"}}}
}}}

$ fmx self uninstall --dry-run --json 2>/dev/null
{"v": 1, "ok": true, "result": {"kind": "plan", "removed": {
  "containers": ["fm_nginx-proxy"], "volumes": ["fm-mariadb-data"],
  "paths": [{"path": "/Users/you/frappe/logs", "bytes": 602810, "privileged": false}],
  "total_bytes": 677786, "images": ["mariadb:11.8", "..."]
}}}
```

Every plan document names its own `kind` so a reader branches on the answer, not on which command produced it. `"plan"` lists what would change; `fmx create` answers `"kind": "config"` instead, because nothing exists yet to list a before/after for.

A real (non-dry-run) result carries no `kind` at all; `ok` already says the run finished. Prose (the ✦/⚠ lines above) goes to stderr; stdout above, captured alone, is clean JSON.

## Watching a run: `--events json`

`--json` is a command's *answer*; `--events json` is the *run*, as it happens: one JSON object per line on stdout (JSONL), sealed by a final `run.finished` carrying `ok` and the process's own `code`. Use `--events` for a long or failing run you want to narrate or log; use a command's `--json` for the one document you actually want back.

```bash
$ fmx --events json info 2>&1
{"event": "run.started", "run": "cde22076", "v": 1, "fm": "1.0.0.dev0", "argv": "--events json info"}
{"event": "step.started", "run": "cde22076", "step": "Working"}
{"event": "command.started", "run": "cde22076", "cmd": "4e7a", "argv": "docker version --format json"}
{"event": "command.finished", "run": "cde22076", "cmd": "4e7a", "exit": 0}
{"event": "step.finished", "run": "cde22076", "step": "Working", "ok": false}
{"event": "error", "run": "cde22076", "error": "No benches exist yet on this host", "exception": "MissingArgumentError", "next": ["Create one with 'fmx create <name>'"]}
{"event": "run.finished", "run": "cde22076", "ok": false, "code": 2, "duration_ms": 420}
```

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

A command line fmx refuses is an `error` event like any other: the reason, click's own exception class in `exception`, and the `--help` that explains it in `next`; the stream is then sealed with exit 2. An `error` event carries whatever the `--json` envelope carries about the same failure: the two differ in shape and timing, never in which facts exist.

`expected: true` on a `command.finished` means fmx ran that child knowing it might fail and does not mind: a readiness poll's `curl` exits 7 while the container is still booting, and a database probe's non-zero IS the answer it reads.

A watcher looking for trouble should ignore those and react to the rest. A poll fmx has not marked still reads as a failure, which is the safe direction to be wrong in.

`effect` is the one to read if you want to know what a run did to the host: a container restarted, a certificate issued, a schema dropped.

`changed` is `false` on the deliberate non-changes a program still needs: a database left in place, a backup skipped because nothing changed, a `--test-ca` rehearsal that issues a real certificate and deploys nothing. Absence can't say those things, since absence is also what a crash looks like.

Every event carries `level` (`info`, `warn` or `error`), so finding what went wrong is one field rather than three shapes read together, and `ts`, the moment it was written, in UTC.

Live, `ts` tells you nothing your own clock does not; in a stream saved to a file it is the only way to see where a six-minute run spent its time, since `duration_ms` on the last line is the total. Text fields are plain: the terminal's styling is stripped before an event is written.

Every event also carries `run`, the same correlation id fmx stamps on each line of `~/frappe/logs/fm.log`, and every `command.*` event carries `cmd`, the same four characters that tag that command's lines in the log. A run's stream and its log file can be read against each other:

```bash
fmx --events json restart mybench.localhost > run.jsonl
jq -r 'select(.event=="command.started") | "\(.cmd)  \(.argv)"' run.jsonl
grep 'cmd=a3f1' ~/frappe/logs/fm.log     # the same command, in the log
```

A step is a unit of work opening, not a sentence fmx printed. A command that polls while it waits, `fmx update` draining its queue, re-states its progress every few seconds; that narration never reaches this stream, so a wait of any length is one `step.started` and one `step.finished`.

The stream always ends with `run.finished`. A reader who has seen it knows nothing more is coming, which is the one thing tailing a pipe can't tell you on its own.

## Exit codes

| Code | Means |
|---|---|
| `0` | done |
| `1` | fmx tried and could not, including an interrupt, on most commands |
| `2` | the command line was wrong |
| `130` | interrupted, from a command that runs until stopped |

The exit code answers "did the thing I typed happen?" Declining a confirmation exits non-zero: the command was asked to act and did not. A non-interactive run with no `--yes` gives that same answer, so a script can't tell a human saying no from a refused flag, and neither reads as success. A command that finds nothing to do, `fmx migrate` with no stale benches, still exits 0: that one did finish.

Measured, not assumed: `fmx info` with no bench named and none on the host exits **2** (`MissingArgumentError`, caught by fmx itself, not the parser), a reminder that 2 means "fix what you typed" regardless of which half of the CLI noticed.

`--non-interactive` typed after the subcommand is a parser-level exit 2 too, since it's a global option: `fmx delete demobench --non-interactive` refuses with "goes before the command."

**130 is honest about where it applies, not where the rule says it should.** Today only `fmx ngrok`'s own `SIGINT` handler exits 130 (`frappe_manager/ngrok.py`): its tunnel runs until stopped, so a Ctrl-C there is it finishing.

Everywhere else, a Ctrl-C raises `typer.exceptions.Abort`, which `frappe_manager/main.py` turns into a plain exit **1**, the same code as any other failure, so a script cannot yet tell a cancelled run from a broken one outside `ngrok`. Commit `f4df992b` corrected an earlier, false "130 means interrupted everywhere" claim.

## Running without a human

- On a CI runner, fmx detects it and flips to `--non-interactive` and plain `--progress` on its own, with neither flag typed. A step needing an answer refuses the same way it would under `--non-interactive` by hand. See [Configuration → CI detection](configuration/environment.md#env-ci-detection) for the exact variables and the falsey-value exception.
- A command's own `--json` implies `--non-interactive`: a step that would confirm refuses instead of prompting nobody is there to answer, naming the flag that answers it instead.
- Every prompt defaults to No, so a bare Enter (or EOF, under `--non-interactive`) is a decline, not an accident waiting to happen.
- `--yes`/`-y` means exactly "do the thing I typed": it answers a confirmation and nothing else. A choice that changes *what* happens (`--restore-db`, `--on-failure`, which image to pull) always has its own named flag; `--yes` never answers one of those for you.

```bash
$ fmx --non-interactive self uninstall 2>&1 | tail -3
⛔ Cannot prompt in non-interactive mode: Type 'uninstall' to confirm (anything else aborts)
   • Use: --yes or -y
🔍 More info about error is logged in /Users/you/frappe/logs/fm.log
```

## What isn't machine-readable yet

`"json": false` in the index means exactly that: nothing was omitted from this page. List them the same way you'd list the ones that do answer:

```bash
fmx --help --json | jq '.result.commands[] | select(.json | not) | .name'
```

That currently includes every command that streams or hands you a live session rather than returning a document (`shell`, `code`, `compose`, `logs`, `ngrok`), plus several reporting and lifecycle commands that haven't grown a `--json` yet, among them `start`, `stop`, `reset`, `self upgrade`, `ssl remove`, `auth enable`/`disable`.

A script needing one of these today has to parse prose or avoid the command; check the index before depending on either.

---

**See also:** [Commands → every command's own flags](../commands/index.md), [Configuration files](configuration/index.md)
