---
hide:
  - navigation
---

# Frappe Manager

`fmx` runs Frappe and ERPNext benches on Docker. A [bench](concepts/index.md#bench-site-domain) is one Frappe installation with its own apps, database and sites; one command builds one, starts its containers, and prints the URL and login. The same tool takes that bench to a server, gives it a real domain and a Let's Encrypt certificate, and ships it as an immutable image.

It replaces the stack most Frappe developers end up hand-rolling: a bench directory, MariaDB, Redis, a supervisor config, an nginx vhost, and a pile of shell aliases.

<div class="grid cards" markdown>

-   :lucide-rocket:{ .lg .middle } &nbsp; **[Up and running in minutes](getting-started/quick-start.md)**

    ---

    One command creates a Frappe bench and starts it: containers, database, workers, and web server. You bring Docker; fmx does the rest.

-   :lucide-layers:{ .lg .middle } &nbsp; **[One model, two axes](concepts/index.md)**

    ---

    Every bench is described by its runtime (editable workspace or immutable image) and environment (dev or prod). Run as many as you need, side by side.

-   :lucide-shield-check:{ .lg .middle } &nbsp; **[HTTPS in one command](guides/ssl.md)**

    ---

    Any bench domain gets a real Let's Encrypt certificate, including wildcards over DNS-01 when port 80 is closed. Certificates you already hold work too, and renewal is one scheduled command.

-   :lucide-code-2:{ .lg .middle } &nbsp; **[Built for developers](guides/vscode.md)**

    ---

    Open a bench in VS Code already attached to its running container, with the Frappe debugger configured. fmx installs the extensions you need, debugpy, Ruff, ESLint and Prettier, automatically.

-   :lucide-puzzle:{ .lg .middle } &nbsp; **[Install any Frappe app](guides/app-management.md)**

    ---

    ERPNext, HRMS or your own app, added when you create a bench or later on a running one. Every app is pinned to the branch, tag or commit you name.

-   :lucide-wrench:{ .lg .middle } &nbsp; **[Admin tools, on request](guides/admin-tools.md)**

    ---

    Read outgoing mail in Mailpit and browse the database in Adminer, served under the bench's own URL. Both are off until you ask for them, and carry their own password.

-   :lucide-ship:{ .lg .middle } &nbsp; **[Ship immutable deploys](deploy/index.md)**

    ---

    Bake a bench into a Docker image and roll it out with a swap that keeps the site answering, or behind a maintenance page when a migration demands one. A bad release goes back in one command, database included if you want it.

</div>

## Requirements

Docker, Python 3.13 or 3.14, Git, and ports 80 and 443 free. Full checklist: [Before you install](getting-started/installation.md#before-you-install).

fmx talks to the Docker daemon on every command. If Docker is not running, it exits before it does anything.

## Install

```bash
uv tool install --python 3.13 frappe-manager
```

Then check it:

```bash
fmx --version
```

Other installers and how to upgrade: [Installation](getting-started/installation.md).

## Create a bench

```bash
fmx create mybench
```

Answers on `http://mybench.localhost`. Walk through the rest, including ERPNext and the admin login, in [Your first bench](getting-started/quick-start.md).

## Where to go next

<div class="grid" markdown>

!!! info "New to Frappe Manager?"

    Start with [Installation](getting-started/installation.md), then follow [Your first bench](getting-started/quick-start.md).

!!! example "Already installed?"

    Learn the model in [How fmx works](concepts/index.md), work the daily loop in the [Guides](guides/index.md), and ship with the [Deployment guide](deploy/index.md).

</div>
