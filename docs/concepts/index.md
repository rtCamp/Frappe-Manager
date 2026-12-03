# How fmx works

A **bench** is a set of containers, not a single website: the web process, an nginx in front of it, background workers, a scheduler, socketio, and a cache and a queue Redis. It holds one or more Frappe sites; see [Bench, site, domain](#bench-site-domain) below for how they fit together.

## Bench, site, domain

A bench holds one or more Frappe sites, each with its own database, its own domain, and optionally its own login, upload limit, and admin-tools routing. `fmx create mybench` makes a bench with one site, named after the bench itself (`mybench.localhost`). `fmx create mybench/shop.example.com` adds a second site to that same bench, sharing its containers and workers but keeping its own schema.

A domain is a hostname a site answers to. A site's own name is its canonical domain; `fmx domain add` attaches extra hostnames, alias domains, that reach the same site. Auth, upload limit and admin-tools routing follow the bench by default, and the `BENCH/SITE` form of a command sets one just for that site.

Most commands take a bare bench name and need to know which site that means: the primary site. fmx reads Frappe's own `default_site` first, falls back to a site named after the bench, and finally to the bench's only site if it has just one. A bench with several sites and none matching any of those has no primary, and such a command needs the site named explicitly.

`all` is a reserved address, not a flag. As the site half of an address, `mybench/all` means every site the bench serves; `fmx apps add` and `fmx tools enable` take it that way. As a whole address on its own, `all` means every bench fmx manages, which is what `fmx migrate all` acts on.

Two independent axes describe every bench.

| Axis | Question it answers | Values |
|---|---|---|
| [Runtime](runtimes.md) | Where does the code live? | `mount`: an editable workspace on your disk. `image`: an immutable, pre-built Docker image |
| [Environment](environments.md) | How does the web process run? | `dev`: auto-reloading dev server. `prod`: Gunicorn, restart on crash |

They combine freely, and all four combinations are useful:

| Runtime | `dev` | `prod` |
|---|---|---|
| **`mount`** | The daily development loop: edit code, see it live | Simple production: editable code, production web server |
| **`image`** | Testing a release image locally | Immutable production: deploys, rollbacks, rolling swaps |

Most other questions about a bench, can you edit code in place, does a change need a rebuild, how does a restart behave, come down to these two axes.

<div class="grid cards" markdown>

-   :lucide-box:{ .lg .middle } &nbsp; **[Runtimes: mount vs image](runtimes.md)**

    ---

    The fundamental choice: editable workspace or immutable image. What each can do, and how to move between them.

-   :lucide-toggle-left:{ .lg .middle } &nbsp; **[Environments: dev vs prod](environments.md)**

    ---

    The web-process mode: auto-reloading dev server vs Gunicorn, and the defaults that come with each.

</div>

## What is shared and what is not

One machine runs many benches. They share:

- **A MariaDB server and a Postgres server**, each holding every bench's databases on that engine. Each one starts only once some bench on the host actually uses it, and stops again if nothing does, so a host with no Postgres site never runs a Postgres container.
- **One nginx proxy** on ports 80 and 443, routing each request to the right bench by domain.

`fmx services` manages all three. Everything else belongs to a single bench.

Two Docker networks underlie all of this, shared across every bench rather than private to one: `fm-frontend-network`, the only route into any bench's nginx, and `fm-backend-network`, which reaches the database servers. See [Architecture: Docker networks](../reference/architecture/docker.md).

A bench can skip the shared database at create time by pointing at an external server; after that, only the CA is editable, with `fmx update --db-ca`.

Redis is more flexible: either side, cache or queue, can move to an external server at create time or later, and back again. See [External redis](../guides/external-database.md#external-redis) for the commands.

## How a bench actually runs

<div class="grid cards" markdown>

-   :lucide-globe:{ .lg .middle } &nbsp; **[Web serving and concurrency](web-serving.md)**

    ---

    The request path and the web process: dev server vs Gunicorn, workers and threads, when to tune.

-   :lucide-list-checks:{ .lg .middle } &nbsp; **[Background jobs and workers](background-jobs.md)**

    ---

    RQ queues, the worker containers, the scheduler, and what happens to queued jobs when a bench stops.

-   :lucide-pause:{ .lg .middle } &nbsp; **[Draining and pausing jobs](draining-and-pausing-jobs.md)**

    ---

    How fmx stops job processing without losing a job: the drain budget, what aborts, and `fmx jobs pause`.

-   :lucide-network:{ .lg .middle } &nbsp; **[Architecture](../reference/architecture/index.md)**

    ---

    What is actually running: containers per bench, shared global services, networks, and volumes.

</div>
