# Driving fmx from a script or an agent (/lookup/scripting)

Run against this repo's `fmx` (`uv run fmx ...`; a packaged install may be older). Flag-by-flag detail for one command: [Commands](/lookup/commands).

## Discover the CLI: `--help --json` [#discover-the-cli-help-json]

| Command | Answers |
|---|---|
| `fmx --help --json` | every command fmx has |
| `fmx info --help --json` | one command's arguments/flags, as a JSON Schema |
| `fmx ssl --help --json` | a group's own commands |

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

**Ask for the index first.** Measured on this tree: the index is 16,148 bytes; every command's own `--help --json` separately totals 183,456 bytes, over 11× more. Ask for one command's schema only once you know the name.

```bash
$ fmx nosuchcmd --help --json
{"v": 1, "ok": false, "result": null, "error": "No such command: nosuchcmd",
 "next": ["Run 'fmx --help --json' for every command"], "error_type": "NoSuchCommand", "exit_code": 2}
```

`concepts` in the index carries `addresses`, `flag_conventions` and `exit_codes` as data, matching what the rest of this page states as prose. Under `--events json`, `--help` still prints on stderr, not into the event stream.

## Which commands answer as data [#which-commands-answer-as-data]

```bash
fmx --help --json | jq '.result.commands[] | select(.json) | .name'
```

A command that supports it takes `--fields key,key` to trim the result; `--json` always wraps the answer the same way:

```bash
$ fmx list --json
{"v": 1, "ok": true, "result": []}

$ fmx info --json
{"v": 1, "ok": false, "result": null, "error": "No benches exist yet on this host",
 "next": ["Create one with 'fmx create <name>'"], "error_type": "MissingArgumentError",
 "exit_code": 2, "details": {}}
```

`result` is `null` on failure; the envelope carries `error`, `error_type`, `exit_code`, `next` (commands to run). The shape is the same whether or not fmx expected the failure.

## Addresses [#addresses-the-thing-an-agent-gets-wrong-first]

Most commands take one address argument, not a bare name. The grammar is published in the catalogue's `concepts.addresses`.

| Form | Means |
|---|---|
| `BENCH` | one bench, by name |
| `BENCH(/SITE)` | bare bench = primary site; `BENCH/SITE` = one site |
| `BENCH(/DOMAIN)` | bare bench = primary site; `BENCH/DOMAIN` = one hostname |
| `BENCH(/SITE\|all)` | `BENCH/SITE` = one site; `BENCH/all` = every site |
| `BENCH\|all` | a bench, or `all` for every bench fmx manages |
| `BENCH(/DOMAIN)\|all` | one bench's domain, one bench, or every bench (`fmx ssl renew`) |

`all` is an address value, never a flag.

## Flag conventions [#flag-conventions]

| Rule | Detail |
|---|---|
| `--yes` / `-y` | answers a confirmation prompt, nothing else: "do the thing I typed, don't ask." Every prompt defaults to No; `--non-interactive` refuses an unanswered one and names `--yes` |
| A decision that changes WHAT happens | its own named flag, never `--yes` (`--restore-db`, `--delete-backups`, `--skip-db-backup`, `--on-failure`, ...) |
| `--force` | selects a stronger action (recreate containers, interrupt jobs, renew early); never skips a question |

## Reading a plan first: `--dry-run` [#reading-a-plan-first-dry-run]

On every plan-first command (`create`, `prune`, `update`, `migrate`, `services migrate`, `services prune`, `ssl ca remove`), `--dry-run` prints the plan, changes nothing, exits 0, never prompts: safe without `--yes`, a real bench, or the shared services (mariadb, postgres, nginx-proxy) installed at all. That used to not hold on a host where those services were never installed or merely stopped, since working out the plan could start or create them, write fm's own config, or create a network on the way. On a host with no shared services installed, one of these now prints this and exits 0 instead:

```bash
$ fmx create demobench --dry-run
fmx's shared services (mariadb, postgres, nginx-proxy) aren't installed on this host; a real run would create them first
```

Combine with `--json` for the plan as data:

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

Every plan names its own `kind` so a reader branches on the answer: `"plan"` lists what would change, `fmx create` answers `"kind": "config"` since nothing exists yet for a before/after. Most real (non-dry-run) results carry no `kind`; `ok` already says the run finished. The migration commands are the exception: their closing `"kind": "result"` document is next. Prose (✦/⚠ lines) goes to stderr; stdout is clean JSON.

## What a migration run answers: `steps`, `benches`, `rollback` [#migration-result-documents]

`fmx services migrate --json` and `fmx migrate --json` close a real run with a `"kind": "result"` document read off the same checklist the operator watched, never a second computation. `--dry-run` documents are unchanged: a dry run still answers the plan (`"kind": "plan"`), with none of the fields below.

The services tier's document carries `from_version`, `to_version` and a flat `steps` array. Each step is `{"step": ..., "outcome": ...}` with `outcome` one of `ran`, `skipped`, `failed`, `not_run` (`not_run`: the run ended before the row resolved, the screen's backfilled `·`). `reason` appears only on `skipped` (the skip's own reason, e.g. `nothing to do`) and `failed` (the same sentence the console prints), never on `ran` or `not_run`:

```json
{"kind": "result", "ok": false,
 "from_version": "0.20.0", "to_version": "1.0.0.dev0",
 "steps": [{"step": "apply the v0.9.0 migration", "outcome": "failed", "reason": "engine died"}],
 "rollback": {"outcome": "complete", "reverted": ["services compose"], "incomplete": []}}
```

`fmx migrate`'s document is `benches`, one entry per bench, `outcome` one of `migrated`, `skipped`, `failed`, `not_run`. A migrated or failed bench carries its own `steps` array (same vocabulary as above); a bench whose steps were never entered (parked, busy, or waiting when the run ended) carries no `steps` at all, same as its one-line row on screen. `to_version` appears only on `migrated`; `reason` only on `skipped` (the verbatim parked or busy sentence) and `failed`:

```json
{"kind": "result", "ok": false, "benches": [
  {"bench": "good", "from_version": "0.9.0", "to_version": "1.0.0.dev0", "outcome": "migrated",
   "steps": [{"step": "prepare the bench", "outcome": "ran"},
             {"step": "apply the bench change", "outcome": "ran"}]},
  {"bench": "parked", "from_version": "0.0.0", "outcome": "skipped",
   "reason": "parked mid-switch to x/y:v3"},
  {"bench": "bad", "from_version": "0.9.0", "outcome": "failed", "reason": "boom in bad",
   "steps": [{"step": "prepare the bench", "outcome": "ran"},
             {"step": "apply the bench change", "outcome": "failed", "reason": "boom in bad"}],
   "rollback": {"outcome": "complete", "reverted": ["admin tools compose for bad"], "incomplete": []}}
]}
```

`rollback` appears only when a rollback actually ran (`--on-failure halt` produces none; empty lists alone could not say that). Its `outcome` names the three-way: `complete` (everything back), `incomplete` (`reverted` lists what came back, `incomplete` what did not), `failed` (nothing could be reverted). On the services tier it sits at the top of the document; on the bench tier, on the failed bench's own entry.

## Watching a run: `--events json` [#watching-a-run-events-json]

`--json` is a command's *answer*; `--events json` is the *run*: one JSON object per line (JSONL), sealed by a final `run.finished`.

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

| Event | When | Carries |
|---|---|---|
| `run.started` | first line of every run | `v`, fmx version, `argv` |
| `step.started` / `step.finished` | fmx opens/closes a unit of work | `step`, `ok` on finish |
| `command.started` | fmx runs a child process | `cmd`, `argv` |
| `command.output` | that process writes a line | `cmd`, `stream` (`out`/`err`), `text` |
| `command.finished` | that process exits | `cmd`, `exit`, `expected` when fmx asked for a failure |
| `effect` | fmx changed something | `text`, `changed` |
| `result` | the command's own answer | `data` or `text` |
| `warning`, `error` | as they occur | `text`, plus `error`, `exception` and `next` on an error |
| `run.finished` | last line of every run, including one killed with Ctrl-C (`code` 130) or SIGTERM (`code` 143) | `ok`, `code` |

**Every event carries its own message under `text`.** An error also carries it under `error`, and a step under `step`, which is where those two used to carry it alone: a reader that asked `.text` matched nothing on exactly the events worth watching. Read `text` and you never have to know which event you are holding.

| Field | Trap |
|---|---|
| Schema version | the first line declares it; fields may be added, none already emitted is renamed or re-meaning; event types are additive too: a reader must ignore an unrecognised type, never bump the version itself |
| `expected: true` | fmx ran that child knowing it might fail and does not mind (a readiness poll's `curl` exiting 7, a database probe reading non-zero as the answer). A poll fmx has not marked still reads as a failure: the safe direction to be wrong in |
| `changed: false` | on a deliberate non-change a program still needs (DB left in place, backup skipped because nothing changed, a `--test-ca` rehearsal). Absence can't say that, since absence is also what a crash looks like |
| `noop: true` | on `step.finished` for a step that ran its check and found nothing to do, with the skip's `reason` (the checklist's `−` row, a skipped migration step, a parked or busy bench with its verbatim reason). A skipped step never opens a scope of its own, so without the pair the stream showed nothing at all for it; `noop` and `reason` appear only here, never on a step that ran |
| `level` | `info`/`warn`/`error` on every event |
| `ts` | UTC, written moment; tells a live reader nothing their own clock doesn't, but is the only way to see where a saved multi-minute run spent its time |
| `run`, `cmd` | same correlation id as `fm.log`'s `corr=`/`cmd=`, so a stream and the log file cross-reference |
| a step | a unit of work opening, not a printed sentence: a polling command (`fmx update` draining) is one `step.started`/`step.finished` regardless of how long it narrates |
| `command.output` text | raw, one event per line, with no filtering at all: Frappe's own harmless install-time noise (`Error in query:` plus a stack, routine before `bench new-site`/`migrate` creates its schema) reaches this stream even though the terminal's own live display hides that shape by default. A reader scanning `command.output` for a crash must not treat that shape alone as one |
| the first few lines | a command line rejected during parsing is refused BEFORE the stream exists, so an unknown command, an unknown global flag or a bad value for one prints `⛔` text and exits 2 with no JSON at all. A reader must treat an empty stream as a usage error, not a crash |
| stderr | the human-readable page a group prints when given no subcommand goes there, not into the stream. Read stdout alone and it stays parseable; `2>&1` will fold that page into your JSONL |

```bash
fmx --events json restart mybench.localhost > run.jsonl
jq -r 'select(.event=="command.started") | "\(.cmd)  \(.argv)"' run.jsonl
grep 'cmd=a3f1' ~/frappe/logs/fm.log     # the same command, in the log
```

A command line fmx refuses is an `error` event like any other, sealed with exit 2. A parse error (an unknown flag, a missing argument) carries click's exception class in `exception` and `--help` in `next`. An address refusal is fmx's own: `exception` names an fmx error, and `next` carries the corrected command lines fmx would have suggested to a human, such as `fmx switch shop` for a `switch` given a site.

## Exit codes [#exit-codes]

| Code | Means |
|---|---|
| `0` | done |
| `1` | fmx tried and could not |
| `2` | the command line was wrong, including an address that named something absent: a bench fmx cannot find was still a wrong thing to ask for |
| `130` | interrupted (Ctrl-C or Ctrl-D), on every command |
| `143` | killed with SIGTERM, on every command; the stream is sealed before fmx goes |

| Fact | Detail |
|---|---|
| Declining a confirmation | exits non-zero: the command was asked to act and did not, same answer as a non-interactive run with no `--yes` |
| Nothing to do | still exits 0 (e.g. `fmx migrate` with no stale benches) |
| Measured | `fmx info` with no bench named and none on the host exits **2** (`MissingArgumentError`, caught by fmx itself) |
| `--non-interactive` after the subcommand | exit 2 at the parser level: "goes before the command" |
| **Every command's Ctrl-C exits 130 now, not just `fmx ngrok`'s** | typer's own standalone dispatch already turned a bare `KeyboardInterrupt` into `Exit(130)`; `frappe_manager/main.py` now catches the `typer.exceptions.Abort` every OTHER interrupt raises and renders and exits it the same way, instead of standalone mode's own hardcoded exit **1**. A script can tell a cancelled run (130) from one that actually failed (1) on any command, not only `ngrok`'s |

## Running without a human [#running-without-a-human]

| Fact | Detail |
|---|---|
| CI detection | flips to `--non-interactive` and plain `--progress` automatically, no flag typed. Variables and the falsey-value exception: [Configuration → CI detection](/lookup/configuration/environment#env-ci-detection) |
| A command's own `--json` | implies `--non-interactive`: a step that would confirm refuses instead, naming the flag that answers it |
| Every prompt | defaults to No; bare Enter (or EOF under `--non-interactive`) is a decline |

```bash
$ fmx --non-interactive self uninstall 2>&1 | tail -3
⛔ Cannot prompt in non-interactive mode: Type 'uninstall' to confirm (anything else aborts)
   • Use: --yes or -y
🔍 More info about error is logged in /Users/you/frappe/logs/fm.log
```

## What isn't machine-readable yet [#what-isnt-machine-readable-yet]

```bash
fmx --help --json | jq '.result.commands[] | select(.json | not) | .name'
```

Currently includes every command that streams or hands you a live session (`shell`, `code`, `compose`, `logs`, `ngrok`), plus several that haven't grown a `--json` yet, among them `start`, `stop`, `reset`, `self upgrade`, `ssl remove`, `auth enable`/`disable`. Check the index before depending on either parsing prose or avoiding the command.

**See also:** [Commands → every command's own flags](/lookup/commands), [Configuration files](/lookup/configuration)