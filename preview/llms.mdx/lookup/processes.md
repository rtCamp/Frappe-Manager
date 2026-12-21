# Processes and logging (/lookup/processes)

Every fmx container runs supervisord, driven by the split `*.fm.supervisor.conf` files fmx writes into `workspace/frappe-bench/config/`. `SERVICE_NAME` (or `WORKER_NAME`) picks which one a container waits for and runs, which is how one image serves the web, socketio, scheduler and worker roles.

## What each container runs [#what-each-container-runs]

| Container | Process tree |
|---|---|
| `frappe`, dev | `supervisord` → `bench serve --port 80` (Werkzeug) and `bench watch` (asset rebuild watcher) |
| `frappe`, prod | `supervisord` → `fm-web-server.sh` → `gunicorn -b 0.0.0.0:80 -w <N> --worker-class=gthread --threads <T> --max-requests <max> --max-requests-jitter <10% of max> -t <http_timeout> --graceful-timeout 30 frappe.app:application --preload` |
| workers | `bench worker --queue <queues>`, at `numprocs = background_workers` |
| `schedule` | `bench schedule` |
| `socketio` | `node apps/frappe/socketio.js` |

`<N>`, `<T>` and `max_requests` are computed from CPU count and RAM, each overridable in `common_site_config.json`; see [Gunicorn sizing](/lookup/configuration/bench-basics#gunicorn-sizing) for the values and keys, and [Web serving and concurrency](/understand/web-serving) for why they're sized automatically.

<Callout type="info" title="New Relic forks after the agent loads">
When New Relic is enabled the wrapper runs gunicorn under `newrelic-admin` with a `post_fork` hook, because `--preload` forks after the agent loads.
</Callout>

## Logging architecture [#logging]

| Log | Location |
|---|---|
| fmx CLI | `~/frappe/logs/fm.log` |
| Frappe app | `benches/<bench>/workspace/frappe-bench/logs/` |
| Bench nginx | `benches/<bench>/configs/nginx/logs/` |
| Global proxy | `services/nginx-proxy/logs/` |
| Container stdout/stderr | the Docker log driver |

Bench nginx and the global proxy write the same JSON access-log format, including `request_id`, `client`, `xff` and upstream timings, so one request can be followed across both hops.

Rotation, reading each log, and the logrotate/`fmx prune` options: [Logs and debugging](/lookup/logs).

**See also:** [Logs and debugging](/lookup/logs), [Background jobs and workers](/understand/background-jobs)