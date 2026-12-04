---
hide:
  - navigation
---

# Frappe Manager

`fmx` runs Frappe and ERPNext benches on Docker. A [bench](concepts/index.md#bench-site-domain) is one Frappe installation with its own apps, database and sites; `fmx create` builds one, starts it, and prints the URL and the login. The same tool then takes that bench to a server, gives it a real domain with a Let's Encrypt certificate, and ships it as an immutable image you can roll back.

It is for Frappe developers who would otherwise hand-roll the same stack again: a bench directory, MariaDB, Redis, a supervisor config, an nginx vhost, and a pile of shell aliases. You bring Docker; fmx owns the rest, and every bench on a machine shares one database server and one proxy instead of each carrying its own.

<div class="grid cards" markdown>

-   :lucide-rocket:{ .lg .middle } &nbsp; **[One command to a running bench](getting-started/quick-start.md)**

    ---

    Containers, database, workers, scheduler and web server come up together, and the site answers on a name that works without touching `/etc/hosts`.

-   :lucide-layers:{ .lg .middle } &nbsp; **[One model, two axes](concepts/index.md)**

    ---

    A bench is its runtime (editable workspace or immutable image) and its environment (dev or prod). Those two choices explain everything else fmx does, and benches of every combination run side by side on one host.

-   :lucide-shield-check:{ .lg .middle } &nbsp; **[A real domain, with HTTPS](server/https/ssl.md)**

    ---

    Point a domain at the host and fmx issues a Let's Encrypt certificate for it, wildcards included when port 80 is closed to you. Certificates you already hold work too.

-   :lucide-ship:{ .lg .middle } &nbsp; **[Deploys you can undo](deploy/index.md)**

    ---

    Bake a bench into an image, roll it out with a swap that keeps the site answering, and put a bad release back with one command, database included if the migration needs it.

</div>

## Try it

Docker has to be running, and ports 80 and 443 free; the [full checklist](getting-started/installation.md#before-you-install) is on the installation page.

```bash
uv tool install --python 3.13 frappe-manager
fmx create mybench
```

The bench answers on `http://mybench.localhost`, and fmx prints the administrator password when it finishes. [Your first bench](getting-started/quick-start.md) takes it from there: adding ERPNext, the commands you will use daily, and what to do when a create fails halfway.

## Where to go next

<div class="grid" markdown>

!!! info "New here"

    [Install fmx](getting-started/installation.md), then [create your first bench](getting-started/quick-start.md).

!!! example "Already running one"

    [How fmx works](concepts/index.md) for the model, [On your machine](develop/index.md) for the daily loop, [Running a server](server/index.md) for hosting one, [Deployment](deploy/index.md) to ship it.

</div>
