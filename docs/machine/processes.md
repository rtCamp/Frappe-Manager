# Processes and logging

What runs inside each container, and where each log lands.


Every fmx container runs supervisord, driven by the split `*.fm.supervisor.conf` files fmx writes into `workspace/frappe-bench/config/`. `SERVICE_NAME` (or `WORKER_NAME`) picks which one a container waits for and runs, which is how one image serves the web, socketio, scheduler and worker roles.

**`frappe`, dev:**

```
supervisord
├── bench serve --port 80        (Werkzeug)
└── bench watch                 (asset rebuild watcher)
```

See [Web serving and concurrency](../concepts/web-serving.md) for the concurrency model this runs with.

**`frappe`, prod:**

```
supervisord
└── fm-web-server.sh
    └── gunicorn -b 0.0.0.0:80 -w <N> --worker-class=gthread --threads <T> \
        --max-requests <max> --max-requests-jitter <10% of max> -t <http_timeout> \
        --graceful-timeout 30 frappe.app:application --preload
```

`<N>`, `<T>` and `max_requests` are computed from CPU count and RAM, each overridable in `common_site_config.json`; see [Web serving and concurrency](../concepts/web-serving.md#gunicorn-workers-and-threads) for the formulas.

When New Relic is enabled the wrapper runs gunicorn under `newrelic-admin` with a `post_fork` hook, because `--preload` forks after the agent loads.

**Worker containers:** `bench worker --queue <queues>`, at `numprocs = background_workers`.

**`schedule`:** `bench schedule`.

**`socketio`:** `node apps/frappe/socketio.js`.

---

## Logging architecture {#logging}

| Log | Location |
|-----|----------|
| fmx CLI | `~/frappe/logs/fm.log` |
| Frappe app | `sites/<bench>/workspace/frappe-bench/logs/` |
| Bench nginx | `sites/<bench>/configs/nginx/logs/` |
| Global proxy | `services/nginx-proxy/logs/` |
| Container stdout/stderr | the Docker log driver |

Bench nginx and the global proxy write the same JSON access-log format, including `request_id`, `client`, `xff` and upstream timings, so a single request can be followed across both hops.

What rotates each of these, how to read them, and the logrotate and `fmx prune` options are in [Logs and debugging](../reference/logs.md).

---

**See also:** [Logs and debugging](../reference/logs.md), [Background jobs and workers](../concepts/background-jobs.md)
