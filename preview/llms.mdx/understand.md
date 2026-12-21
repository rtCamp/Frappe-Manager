# How fmx works (/understand)

A **bench** is a set of containers, not a single website: a web process, its own nginx, background workers, a scheduler, socketio, and a cache and a queue Redis. It holds one or more Frappe sites.

## Bench, site, domain [#bench-site-domain]

A bench holds one or more Frappe sites, each with its own database, its own domain, and optionally its own login, upload limit, and admin-tools routing. A bench's first site is always named after the bench itself; a second site added to the same bench shares its containers and workers but keeps its own schema.

A domain is a hostname a site answers to. A site's own name is its canonical domain; alias domains reach the same site and inherit its auth and routing by default.

Most commands take a bare bench name and need to know which site that means: the **primary site**. fmx reads Frappe's own `default_site` first, falls back to a site named after the bench, and finally to the bench's only site if it has just one. A bench with several sites and none matching any of those has no primary, and such a command needs the site named explicitly, because guessing wrong would act on the wrong database.

`all` is a reserved address, not a flag: as the site half of an address it means every site the bench serves, and as a whole address on its own it means every bench fmx manages.

## Two independent axes [#two-independent-axes]

Every bench is described by two choices that don't interact with each other:

| Axis | Question it answers | Values |
|---|---|---|
| [Runtime](/understand/runtimes) | Where does the code live? | `mount`: an editable workspace on disk. `image`: an immutable, pre-built Docker image |
| [Environment](/understand/environments) | How does the web process run? | `dev`: auto-reloading dev server. `prod`: Gunicorn, restart on crash |

They combine freely, and all four combinations are useful:

| Runtime | `dev` | `prod` |
|---|---|---|
| **`mount`** | The daily development loop: edit code, see it live | Simple production: editable code, production web server |
| **`image`** | Testing a release image locally | Immutable production: deploys, rollbacks, rolling swaps |

Most other questions about a bench, can you edit code in place, does a change need a rebuild, how does a restart behave, come down to these two axes.

## What is shared and what is not [#what-is-shared-and-what-is-not]

One machine runs many benches, and they are not fully isolated from each other: a MariaDB server and a Postgres server each hold every bench's databases on that engine, rather than one database server per bench, and one nginx proxy on ports 80 and 443 routes every request to the right bench by domain. A bench can opt out of the shared database at create time by pointing at an external server instead.

Two Docker networks carry this sharing: one that is the only route into any bench's nginx, and one that reaches the database servers. Sharing is why a bench can't be fully network-isolated from its neighbours on the same host; see [How the pieces fit together](/understand/architecture) for the diagram and [the exact network table](/lookup/docker) for who is on which network.

## How a release moves [#how-a-release-moves]

An `image` bench never changes in place: a bake produces an immutable image, a switch makes one of those the running release, and every past release stays addressable until something prunes it.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 50}}}%%
flowchart LR
    W[bench workspace<br/>or app repos] -->|bake| I["immutable image"]
    I -->|switch IMAGE| R([the running release])
    R -->|switch --previous| P[previous release]
    R -->|"prune, or --keep N"| H["trimmed history,<br/>dumps and images"]
```

[Baking an image](/understand/bake-pipeline), [deploying one](/understand/deploy-pipeline) and [going back](/understand/rollback-and-parking) each have their own page.

<Cards>
<Card title="Runtimes: mount vs image" href="/understand/runtimes">
The fundamental choice: editable workspace or immutable image, and why it can't change after create.
</Card>

<Card title="Environments: dev vs prod" href="/understand/environments">
The web-process mode: auto-reloading dev server vs Gunicorn, and why they carry different defaults.
</Card>

<Card title="How the pieces fit together" href="/understand/architecture">
The two-tier container model and the full request path, in one diagram.
</Card>
</Cards>