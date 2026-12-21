# How a switch works (/understand/deploy-pipeline)

A deploy and a rollback are the *same pipeline*, pointed at different images. Understanding the pipeline once explains both.

## The two phases [#the-two-phases]

**Before anything is swapped**, the switch gets the target image onto the host, pins the bench's compose files to it, and takes a database backup. Everything up to here is reversible: failing anywhere in this phase puts the bench back exactly as it was.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}}}%%
flowchart LR
    F([fetch image pair]) --> PRE["boot check<br/>snapshot, re-pin"]
    PRE --> MAINT["maintenance page<br/>if this run migrates"]
    MAINT --> DRAIN[drain workers] --> BK["DB dump"]
```

**Then the schema and the traffic move**, and from the first site's migrate onward, failure stops being something the pipeline can simply undo:

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 52}}}%%
flowchart LR
    MIG{migrate?} -->|fails| PARKED(["parked"])
    MIG -->|ok, or skipped| SWAP["swap<br/>rolling or recreate"]
    SWAP --> GATE{health gate}
    GATE -->|healthy| FIN(["deployed"])
    GATE -->|schema moved| PARKED
    GATE -->|nothing migrated| RB(["rolled back"])
```

The asymmetry is deliberate: once a site's schema has actually changed, there's no code left to go back to that still matches the data, so a failure past that point leaves the bench **parked** rather than pretending to undo it. See [What "parked" means](/understand/rollback-and-parking).

## Why there's a maintenance window at all [#why-theres-a-maintenance-window-at-all]

The page does two jobs, not one: it stops writes landing after the backup was taken, which a restore would otherwise silently discard, and it stops the queue filling with work the old code asked for, which would then run against the new schema once workers resume. It only matters when this run actually touches the schema, a migrate or a database restore; a run that does neither never raises it.

*Where* that window sits relative to the backup and the migrate is itself a choice, because drain time and migrate time aren't the same cost:

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 22, "rankSpacing": 40}}}%%
flowchart TB
    subgraph D["drain (default)"]
        direction LR
        D1[page UP] --> D2[drain] --> D3[dump] --> D4[migrate] --> D5[swap] --> D6[page DOWN]
    end
    subgraph M["migrate"]
        direction LR
        M1["drain<br/>site still serving"] --> M2[page UP] --> M3[dump] --> M4[migrate] --> M5[swap] --> M6[page DOWN]
    end
    subgraph N["never"]
        direction LR
        N1[drain] --> N2[dump] --> N3[migrate] --> N4["rolling swap<br/>no page at any point"]
    end
    D ~~~ M ~~~ N
```

`drain` pages the site for the whole risky stretch, and is the right default for a migration that isn't obviously safe. `migrate` suits a bench where draining in-flight jobs is the slow part: the site keeps serving through that wait, and only pages right before the backup. `never` is an assertion that this migration only adds things, never changes or removes them, which fmx cannot verify on your behalf, it only checks that you said so; `never` is also the only mode that makes a deploy eligible for a swap with no visible downtime at all.

## The rolling web swap [#the-rolling-web-swap]

When the old and new code are safe to run side by side even briefly, fmx runs both web tiers at once and drains the old one before removing it, rather than recreating the whole tier in one blip:

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 280, "nodeSpacing": 24, "rankSpacing": 46}}}%%
flowchart LR
    A(["old stack serving"]) --> B["new replicas up<br/>frappe, then nginx"]
    B --> C["both versions serve<br/>skew possible"]
    C --> D["old replicas stopped<br/>a reload after each"]
    D --> E(["survivors renamed"])
```

That overlap is only safe to offer when nothing requires it not to exist: no migrate and no restore at all, or a migrate/restore that already ran under a maintenance page (so by the time traffic moves, both versions agree on the schema), or an explicit assertion that this migration is additive. A migration that changes or removes something never qualifies, because the old code would misbehave against the new schema for as long as the overlap lasts.

Rolling **minimises** downtime; it doesn't close it to zero. A request can still land on an address the swap just removed, for as long as the shared proxy takes to notice, typically about one request per swap under continuous load. Nor is it zero-skew: during the overlap a request may see old assets served alongside new code, or the reverse. Eligibility only guarantees the two versions can't corrupt data together, not that every request sees a consistent version. A deploy that needs zero request loss trades the overlap away for a maintenance window instead.

A kill between the new replicas coming up and the survivors being renamed leaves both old and new containers running, under docker compose's own auto-generated names rather than the canonical ones fmx, the bench's own nginx and `fmx shell` expect, since that rename never happened. `fmx start` detects the stuck shape and heals it: it scales the web tier back down to one container per service, removing the pre-swap replica itself first so the two containers' claims on the same canonical name can't race each other during the recreate.

The old frappe replica is stopped with `docker stop --signal SIGKILL`, and both halves of that matter. A catchable signal lets the departing container's supervisord run its own shutdown, which unlinks a control socket the surviving replica is using, so the reload after each swap silently did nothing and a later go-back with `--restore-db` refused. A plain `docker kill` is not a substitute: Docker reads it as a crash and the restart policy revives the container. Only `stop --signal SIGKILL` is both an uncatchable kill and a manual stop that suppresses the restart policy.

## See also [#see-also]

<Cards>
<Card title="What 'parked' means, and rolling back" href="/understand/rollback-and-parking">
What happens when a switch fails after the schema already moved.
</Card>

<Card title="How a bake works" href="/understand/bake-pipeline">
Where the image pair this pipeline deploys comes from.
</Card>

<Card title="Deploy an image" href="/tasks/deploy-an-image">
The commands: picking an image, choosing a maintenance mode, running the switch, every way it can end.
</Card>
</Cards>