# How the pieces fit together (/understand/architecture)

fmx's containers split into two tiers, and almost everything about "what is running on this machine" follows from that split.

## Two tiers, two runtimes [#two-tiers-two-runtimes]

**Global services**, shared once per machine: a MariaDB server, a Postgres server, and one nginx proxy that owns ports 80 and 443. Many benches share one host, one set of database servers, and one proxy, rather than each bench getting its own.

**Per-bench services**, one stack per bench: the frappe web container, its own nginx, socketio, the scheduler, two Redis instances, the RQ worker containers and, optionally, admin tools.

Orthogonal to that split is [runtime](/understand/runtimes): a `mount` bench's app code lives on the host and is live-mounted into its containers; an `image` bench's code is baked into an immutable image instead, and deploying means switching which image the same containers run. The topology below is identical either way; only where the app code comes from differs.

### The whole picture [#service-architecture-diagram]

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

Only the `frappe` box differs between environments: `bench serve` plus an asset watcher in `dev`, Gunicorn with threaded workers in `prod`. See [Web serving and concurrency](/understand/web-serving).

## Why split this way [#why-split-this-way]

Putting the database servers and the proxy outside any one bench is what lets many benches share one host cheaply: a second bench doesn't mean a second MariaDB server, and every bench's domain is reachable through the same two ports. The cost of that sharing is that the two shared networks underneath aren't private to one bench; see [the exact membership table](/lookup/docker) if you need to reason about what a compromised container could reach.

Putting everything else, the web process, its nginx, its workers, inside a per-bench stack is what makes a bench the unit of start/stop/restart: there's nothing partially shared that one bench's downtime could take down for another.

## Go deeper [#go-deeper]

<Cards>
<Card title="The request path" href="/understand/request-path">
Both nginx hops, who terminates TLS, and how the real client address survives them.
</Card>

<Card title="Background jobs and workers" href="/understand/background-jobs">
Why RQ queues and the scheduler live in their own containers instead of the web process.
</Card>

<Card title="Every container, port and volume" href="/lookup/services">
The catalog: exact image tags, ports, volumes and compose layering.
</Card>
</Cards>