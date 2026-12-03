# Architecture

How fmx's containers, networks and volumes fit together, and the path a request takes to reach your code.

## Two tiers of containers, two runtimes

fmx's containers split into two tiers:

1. **Global services**, shared once per machine: MariaDB (`mariadb`) and Postgres (`postgres`), each started only once some bench actually uses that engine, and a `jwilder/nginx-proxy` (`nginx-proxy`) that owns ports 80 and 443.
2. **Per-bench services**, one stack per bench: the frappe web container, its own nginx, socketio, the scheduler, two Redis instances, the RQ worker containers and (optionally) admin tools.

Many benches share one host, fmx's database servers and one proxy.

Orthogonally, each bench runs in one of two **runtimes** ([`runtime`](../configuration.md#runtime) in `bench_config.toml`):

- **`mount`** (default): app code lives on the host in `workspace/frappe-bench/` and is live-mounted into the containers. Editable; built for development.
- **`image`**: app code is baked into an immutable image (`fmx bake`) and deploys happen by switching images (`fmx switch`). Only the whole `sites/` directory is bound in from the workspace, plus `logs` and `config`; built assets and installed apps live in the image itself.

The topology below is identical in both runtimes; only where the app code comes from differs. See the [Deployment guide](../../deploy/index.md).

!!! tip "Quick navigation"
    Jump to: [The request path](request-path.md) · [Workspace layout](workspace.md) · [Global services](services.md) · [Per-bench services](services.md#per-bench-services) · [Networks](docker.md) · [Volumes](docker.md#volumes)

### Service architecture diagram

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 50}}}%%
flowchart TB
    Edge([client, or a CDN in front]) -->|80/443| Proxy
    subgraph global["shared services"]
        direction TB
        Proxy["nginx-proxy<br/>routes by VIRTUAL_HOST"]
        DB[("mariadb<br/>one schema per site")]
    end
    Proxy -->|"frontend network<br/>sets X-Real-IP"| BN
    subgraph bench["one bench"]
        direction TB
        BN["nginx<br/>static files, real-ip"] -->|dynamic requests| BF["frappe<br/>dev: bench serve + watch<br/>prod: gunicorn"]
        BN -->|/socket.io| BS[socketio]
        BF -->|cache| RC[(redis-cache)]
        BF -->|enqueue| RQ[(redis-queue)]
        SCH[schedule] -->|enqueue due jobs| RQ
        RQ --> W1[short-worker]
        RQ --> W2[long-worker]
    end
    BF -.->|SQL| DB
    SCH -.->|SQL| DB
```

Only the `frappe` container differs between environments:

- **dev:** `bench serve` (Werkzeug, one process with a thread per request, no worker pool) plus `bench watch` for asset hot-reload.
- **prod:** gunicorn with `gthread` workers, sized automatically. See [Web serving and concurrency](../../concepts/web-serving.md#gunicorn-workers-and-threads).

---

## The request path {#request-path}

## The rest of this section

<div class="grid cards" markdown>

-   **[The request path](request-path.md)**

    ---

    Port 80 to your Python: both nginx hops, who sets `X-Real-IP`, and where TLS ends.

-   **[Workspace layout](workspace.md)**

    ---

    The annotated tree under `~/frappe/`: what fmx owns, what you may edit, what a migration rewrites.

-   **[Services](services.md)**

    ---

    Every container fmx runs, shared and per-bench, and when each one starts.

-   **[Docker networks, volumes and compose files](docker.md)**

    ---

    The two networks, the named volumes, and how the compose files are layered.

-   **[Processes and logging](processes.md)**

    ---

    The supervisord tree inside each container, and where every log lands.

</div>

## See also

- [Configuration files](../configuration.md): every key in `fm_config.toml` and `bench_config.toml`
- [Web serving and concurrency](../../concepts/web-serving.md): how requests are served and sized
- [Background jobs and workers](../../concepts/background-jobs.md): queues and worker configuration
- [Environments](../../concepts/environments.md): what changes between `dev` and `prod`
