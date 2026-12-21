# Logs and debugging (/lookup/logs)

## Log locations [#log-locations]

| What | Where |
|---|---|
| CLI operations | `~/frappe/logs/fm.log` |
| Bench Frappe processes | `~/frappe/benches/<bench>/workspace/frappe-bench/logs/` |
| Bench nginx | `~/frappe/benches/<bench>/configs/nginx/logs/` (`access.log`, `error.log`) |
| Global MariaDB | `~/frappe/services/mariadb/logs/` |
| Global nginx proxy | `~/frappe/services/nginx-proxy/logs/` |
| Global Postgres | none (no log bind at all; container stdout only, via `docker logs fm_postgres`) |
| Redis (per bench, no global dir) | `fmx logs <bench> --service redis-cache` |
| Any bench container | `fmx logs <bench> --service <service>` |

```bash
# The only route to the three global services' output
docker logs fm_postgres
docker logs fm_mariadb
docker logs fm_nginx-proxy
```

## `fm.log` [#fm-log]

Everything every `fmx` invocation did, at `DEBUG` by default.

```bash
tail -f ~/frappe/logs/fm.log
```

| Tag | Means |
|---|---|
| `[<timestamp>] <LEVEL>:` | one record per line, stamped with ambient context at emit time |
| `corr=<id>` | first 8 chars of a UUID generated once per invocation |
| `bench=` / `op=` | the bench and command the line belongs to, when known |
| `component=` | the subsystem that logged it (`docker`, `migration`, `output`, `main`, ...) |
| `cmd=<id>` | a child process (docker, acme.sh, git, bench): 4-char id, separate from `corr=`, tagging its start line, every output line (`out`/`err`), and its exit line |

```bash
grep 'corr=a8c2a3de' ~/frappe/logs/fm.log   # everything one command did, in order
grep 'cmd=a3f1' ~/frappe/logs/fm.log        # everything one child process printed, in order
```

Lines tagged `[component=output] [OUTPUT]` mirror what printed to your terminal, so the file is a superset of the console.

| Fact | Detail |
|---|---|
| Rotation | 10 MiB, keeps 3 gzipped backups (`fm.log.1.gz`..`.3.gz`); cannot be turned off |
| File log level | `~/frappe/fm_config.toml` → `[logs] file_level`, one of `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`; anything else is a configuration error. Applies to `fm.log` only, not console verbosity. See [`logs.file_level`](/lookup/configuration/global#logs-file-level) |
| Frappe's harmless install-time noise | `bench new-site`/`install-app`/`migrate` print a stack plus `Error in query:` on every query against a table that does not exist yet (routine before the schema is created). The live screen hides that exact shape unless `-v` or higher is given; `fm.log` always has it, and a command that actually fails still shows it in full in the error output regardless of `-v` |

## `fmx logs` [#fmx-logs]

```bash
fmx logs mybench             # the bench's web server log files
fmx logs mybench -f          # stream them
fmx logs mybench --service nginx -f   # a container's docker logs instead
```

| Mode | Behavior |
|---|---|
| no `--service` | reads bench log **files** from the host (dev: `web.dev.log`; prod: `web.error.log` then `web.log`), so it works whether or not the bench is running. Missing files are skipped; none found prints `No log files found.` |
| `--service NAME` | reads from docker; the container must be running, else fmx reports it is not running and prints nothing. Accepts any service in `docker-compose.yml` (`frappe`, `nginx`, `socketio`, `schedule`, `redis-cache`, `redis-queue`), `docker-compose.workers.yml` (`short-worker`, `long-worker`, plus custom queues), `docker-compose.admin-tools.yml` (`adminer`, `mailpit`, when enabled). An unknown name prints the bench's actual list |

## Container log caps [#container-log-caps]

Docker's `json-file` driver never rotates on its own; without a cap a container's stdout grows for the life of the container, somewhere `fmx prune` cannot reach (it rotates the bench/nginx log *files* below, not docker's own store).

| Key | Scope | See |
|---|---|---|
| `[logs].container_max_size` / `container_max_files` | every service fmx writes into a compose file | [global config](/lookup/configuration/global#logs-container-caps) |
| `[logs.containers.<service>]` | one service override | [global config](/lookup/configuration/global#logs-containers) |

A compose file fmx already wrote is never re-rendered, so a hand-edited logging block survives; a new value here only reaches a compose file written fresh by `fmx create`, a migration, or anything else that regenerates it.

```bash
# what docker is actually capping, per service
fmx compose mybench config | grep -A2 logging
```

## Bench log files [#bench-log-files]

Written by supervisor inside the container to `~/frappe/benches/<bench>/workspace/frappe-bench/logs/`.

| File | Environment | Content |
|---|---|---|
| `web.dev.log` | dev | dev server, stdout and stderr combined |
| `watch.dev.log` | dev | asset watcher |
| `web.log` / `web.error.log` | prod | gunicorn stdout / stderr |
| `worker.log` / `worker.error.log` | both | every background worker (short, long, default, custom) |
| `schedule.log` / `schedule.error.log` | both | scheduler |
| `node-socketio.log` / `node-socketio.error.log` | both | Socket.IO server |

## Bench nginx access log [#nginx-access-log]

`~/frappe/benches/<bench>/configs/nginx/logs/access.log`, the same structured JSON format the global proxy uses:

```json
{"time":"2026-08-24T13:15:43+00:00","request_id":"7f3c...","client":"203.0.113.7","xff":"203.0.113.7","host":"mybench.localhost","scheme":"https","method":"GET","path":"/app/todo","status":200,"bytes":18244,"request_time":0.212,"upstream":"10.0.5.3:80","upstream_status":"200","upstream_time":"0.208","referer":"-","ua":"Mozilla/5.0 ..."}
```

| Field | Trap |
|---|---|
| `status`, `bytes`, `request_time` | numbers |
| `upstream*` | strings: `-` when there was no upstream (e.g. a maintenance 503), comma-separated on retry |
| `client` | the visitor's address, not the proxy's: trusted from `X-Real-IP` via the `real-ip.conf` overlay, re-materialised on every `fmx start` |
| `scheme` | the VISITOR's scheme, never the connection the logging nginx received: behind a TLS-terminating front every internal hop is plain HTTP, so logging the connection would record `http` for every HTTPS request. See [The request path](/understand/request-path#real-ip) |

<Callout type="info" title="Older benches log a different format">
The JSON format arrived with the v1.0.0 migration, which deletes the generated `conf.d/default.conf` so the container re-renders it. A bench that has not been migrated still writes nginx's combined format.
</Callout>

```bash
# Slowest requests
jq -sr 'sort_by(-.request_time) | .[:20] | .[] | "\(.request_time) \(.status) \(.path)"' \
  ~/frappe/benches/mybench.localhost/configs/nginx/logs/access.log

# Error rate by path
jq -r 'select(.status >= 500) | .path' \
  ~/frappe/benches/mybench.localhost/configs/nginx/logs/access.log | sort | uniq -c | sort -rn
```

## Flags before the subcommand [#flags-before-the-subcommand]

| Flag | Effect |
|---|---|
| `-v` / `--verbose` | one level: effects (certificate copied, CA installed, `host_name` updated) |
| `-vv` | adds reasoning (which challenge type, which lookup, which cleanup was skipped and why) |
| `--log-level debug\|info\|warning\|error` | same dial: `info` = `-v`, `debug` = `-vv`; anything else exits 1 with the valid list; overrides `-v` when both are given |

```bash
fmx -v start mybench
fmx --log-level debug create mybench
```

<Callout type="info" title="Neither flag touches the log file">
`fm.log` always records at `logs.file_level`, and neither flag puts log records on your screen; results, tables and prompts are unaffected by both.
</Callout>

The live event stream behind `--events json` is [Driving fmx from a script → Watching a run](/lookup/scripting#watching-a-run-events-json). Other global options: [Commands → Global options](/lookup/commands#global-options).

## Rotating bench logs [#rotating-bench-logs]

Frappe does not rotate its own logs, and fmx does not rotate on a schedule.

| Option | How |
|---|---|
| logrotate (Linux servers, recommended) | OS rotates nightly regardless of fmx. Use `copytruncate`: the processes hold their log files open and will not reopen them, so a plain rename would silently stop the logging |
| `fmx prune BENCH --only logs` | rotates bench frappe/nginx logs on demand: files over `rotate_logs_over` (10 MB default) gzipped to `<name>.log.<timestamp>.gz` and truncated in place, keeping `keep_log_archives` archives per file |
| `fmx services prune --only logs` | same, for the shared mariadb/nginx-proxy logs |

Thresholds: [`[prune]` config table](/lookup/configuration/global#fm-prune). The two approaches coexist safely: if logrotate already keeps a file small, `fmx prune` finds nothing to do.

```
# /etc/logrotate.d/frappe-manager
/home/user/frappe/benches/*/workspace/frappe-bench/logs/*.log
/home/user/frappe/benches/*/configs/nginx/logs/*.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
```

**See also:** [Configuration reference](/lookup/configuration), [What is on the machine](/understand)