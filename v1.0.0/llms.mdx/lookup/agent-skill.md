# Managing Frappe benches with fmx (/lookup/agent-skill)

This is the file `fmx self skill` prints: a ready-made skill file that teaches an AI coding agent fmx's address grammar, JSON envelope and traps, so it stops guessing flags and subcommands. Get the real file from the command, not by copying this page, and save it where your harness looks for skills:

```bash
fmx self skill > .claude/skills/fmx/SKILL.md
```

The real file opens with a YAML header (`name`, `description`) a skill harness reads to decide when to load it. This page strips that header to render as a normal doc below, so pasting the body alone will not produce a file any harness recognizes: always get it from `fmx self skill`.

For driving fmx yourself from a script instead of handing it to an agent, see [Driving fmx from a script or an agent](/lookup/scripting).

fmx manages Frappe benches as Docker containers. One host runs many benches, sharing one MariaDB server, one Postgres server and one nginx proxy.

**Never guess a flag or a subcommand.** The CLI publishes itself; read it instead.

```bash
fmx --help --json | jq '.result.commands[] | {name, summary, json}'
fmx create --help --json | jq '.result'
```

The index tells you which commands answer as data (`"json": true`), what shape each address takes, and what every flag means. A flag you did not read there does not exist.

## 1. Address the right thing [#1-address-the-right-thing]

This is the mistake an agent makes first. Most commands take **one address**, not a bare name, and a bare bench name means *the bench's primary site*, which is not always the site you meant.

| Form | Means |
|---|---|
| `BENCH` | one bench |
| `BENCH/SITE` | one site on it |
| `BENCH/all` | every site the bench serves |
| `all` | every bench on the host |

A bench name is a name, not a domain. The bench `clientone` can serve `shop.example.com`; `fmx create clientone/shop.example.com` is how a bench gets a first site named differently from itself.

`all` is an address value, never a flag. The exact grammar per command is in the catalogue under `concepts.addresses`.

Before acting on a bench you did not create in this session, confirm what it serves:

```bash
fmx info mybench --json | jq '.result.sites'
```

## 2. Read the answer, do not parse the prose [#2-read-the-answer-do-not-parse-the-prose]

Every `--json` command returns the same envelope, success or failure:

```json
{"v": 1, "ok": true, "result": ...}
{"v": 1, "ok": false, "result": null, "error": "...", "error_type": "...",
 "exit_code": 2, "next": ["commands to run"]}
```

`next` carries the commands fmx would have suggested to a human. Read it before deciding what to do about a failure; it is usually the answer.

Trim large results with `--fields name,status`.

### Narrating a long run: `--events json` [#narrating-a-long-run---events-json]

`--json` hands you one document when the command ENDS. A create, a migration or a switch is minutes of silence before that, which is no use if you have to report progress or work out where a failure happened.

**The flag goes BEFORE the subcommand.** `fmx list --events json` is accepted and emits nothing at all; the stream only starts when it precedes the command. This is the mistake to expect.

```bash
fmx --events json migrate all --yes | jq -r 'select(.event == "step.started") | .step'
```

One JSON object per line on stdout. Every line carries `event`, `ts`, `run` (one id for the whole run, so interleaved runs can be told apart) and `level`. The eight types:

| event | the fields worth reading |
|---|---|
| `run.started` | `fm` (version), `argv` |
| `step.started` / `step.finished` | `step`, `text`; finished adds `ok` |
| `command.started` | `cmd` (id), `argv` -- a docker/bench command fmx is running |
| `command.output` | `cmd`, `stream` (`out`/`err`), `text` |
| `command.finished` | `cmd`, `exit` |
| `result` | `data` -- the same payload `--json` would have returned |
| `run.finished` | `ok`, `code`, `duration_ms` |

Ignore event types you do not recognise rather than treating the line as malformed: the set grows.

**A non-zero `command.finished` is not a failure.** fmx probes with commands it expects to fail -- a plain `fmx list` emits one with `exit: 1` -- so keying on that reports trouble on a healthy run. The signals that mean something went wrong are `step.finished` with `ok: false` and `run.finished` with `ok: false`.

Watch a bench come up, printing only the steps that actually failed:

```bash
fmx --events json start mybench \
  | jq -r 'select(.event == "step.finished" and .ok == false) | "failed: \(.step)"'
```

Take the result without losing the progress, in one run:

```bash
fmx --events json create mybench --apps erpnext \
  | tee /tmp/run.jsonl \
  | jq -r 'select(.event == "step.started") | .step'
jq -r 'select(.event == "result") | .data.sites[].url' /tmp/run.jsonl
```

**The stream is sealed.** `run.finished` is always the last line, including on interrupt: a SIGTERM still emits it with `code: 143`, so a watcher never has to infer the end from silence. A refusal emits an `error` event and then `run.finished` with `ok: false` and the exit code (`2` for a bad address or a refused flag).

Use `--json` when you want the answer. Use `--events json` when you want progress, or when a run failed and you need to see which command inside it did.

Some commands have no `--json`: they stream, they hand over a session, or they have not grown one yet. The set moves, so read it rather than memorising it:

```bash
fmx --help --json | jq -r '[.result.commands[] | select(.json | not) | .name] | join(" ")'
```

## 3. Plan before you act [#3-plan-before-you-act]

Plan-first commands print what they would do, change nothing, exit 0 and never prompt:

```bash
fmx prune mybench --only releases --dry-run --json
fmx migrate all --dry-run --json
```

`fmx create --dry-run` is different: it prints the fully resolved `bench_config.toml` after flags and `--config` merge. A preview, not a plan/apply split, because a create cannot half-build.

## 4. Flags mean one thing each [#4-flags-mean-one-thing-each]

- **`--yes` answers a confirmation and nothing else.** Every prompt defaults to No. It never widens what a command does.
- **A decision that changes *what* happens has its own flag**: `--restore-db`, `--delete-backups`, `--skip-db-backup`, `--on-failure`. `--yes` never answers one of these for you.
- **`--force` selects a stronger action** (recreate containers, interrupt jobs, renew early). It never skips a question.

## 5. Running without a human [#5-running-without-a-human]

A command's own `--json` already implies `--non-interactive`, and fmx detects CI and flips to it unaided. A step that needs an answer then refuses and names the flag that answers it, rather than hanging.

Exit codes:

| Code | Means |
|---|---|
| `0` | done, including "nothing to do" |
| `1` | fmx tried and could not |
| `2` | the command line was wrong, including an address naming a bench that is not there |
| `130` | interrupted (Ctrl-C) |
| `143` | killed with SIGTERM; the `--events json` stream is sealed before fmx goes |

Declining a confirmation exits non-zero: the command was asked to act and did not. A non-interactive run missing `--yes` gives the same answer, so neither reads as success.

## 6. Inside a bench container [#6-inside-a-bench-container]

**Never `docker exec` into a bench.** It gets the user, environment and working directory wrong.

### Python against a site: `--bench-console` [#python-against-a-site---bench-console]

The route an agent usually misses. It opens a Python REPL with `frappe` already imported and connected to the site, so there is no bootstrapping to write:

```bash
fmx shell clientone/shop.example.com --bench-console <<'PY'
import frappe
print(frappe.get_all("User", filters={'enabled': 1}, limit=3))
PY
```

**Always the heredoc, never `-c`.** `-c` exists and works, but the code is a shell word, so a single quote inside it (every Frappe filter dict has them) needs `'"'"'` around each one, multi-line code needs literal `\n`, and over SSH the whole thing escapes twice. A quoted heredoc passes the bytes through untouched, so the code you write is the code that runs.

The site comes from the address. `fmx shell BENCH/SITE --bench-console` connects `frappe` to the site you named, and in a plain shell it also exports `FRAPPE_SITE` so every bare `bench` command aims there. Without `/site` you get the bench's default site, which on a multi-site bench is whichever one `bench use` last set.

### Shell commands [#shell-commands]

```bash
fmx shell clientone/shop.example.com <<'SHELL'
bench list-apps
SHELL
```

`bench` is a passthrough to Frappe's own CLI, so to learn what `bench <cmd>` does, read the Frappe source, not fmx. The command's exit code becomes fmx's.

## Traps [#traps]

- **A command may refuse because something else holds a lock.** The message names a pid that is genuinely still running. Wait and retry; never kill an fmx process to get past it, which is how a bench ends up parked mid-deploy.
- **A migration gate can refuse before your command runs.** "Run `fmx services migrate` first" means the shared services are behind the CLI; the bench tier never migrates them as a side effect.
- **`fmx logs` shows the bench's containers, not fmx's own log.** fmx logs to `~/frappe/logs/fm.log`, filterable by the `corr=<id>` printed in an error.
- **Redis config is per-bench, the database endpoint is per-site.** `common_site_config.json` holds redis, `sites/<site>/site_config.json` holds the db. Do not swap them.
- **Restoring or attaching a database needs the site's original `encryption_key`.** Without it Frappe silently mints a new one and every existing encrypted secret becomes undecryptable. `--db-file` (`fmx create`/`fmx update`) and `--db-host` (attaching) both take `--encryption-key` for this.
- **An image bench has no editable code.** App changes, `fmx bake` from workspace and developer mode are refused on it by design; a mount bench cannot `fmx switch`. Runtime is fixed at create time.

## Verify, do not assume [#verify-do-not-assume]

After any command that changes a bench, confirm the end state rather than trusting the exit code alone:

```bash
fmx info mybench --json | jq '{status: .result.status, sites: .result.sites}'
curl -I https://shop.example.com
```