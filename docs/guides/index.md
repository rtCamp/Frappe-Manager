# Guides

Your bench already exists, dev or prod, laptop or server. These pages are task-shaped: pick the thing you're trying to do. If you haven't read [How fmx works](../concepts/index.md) yet, start there instead: most of what follows assumes you already know what a runtime and an environment are.

For immutable releases and rolling swaps, see [Deployment](../deploy/index.md) instead.

## The daily loop

<div class="grid cards" markdown>

-   :lucide-puzzle:{ .lg .middle } &nbsp; **[App management](app-management.md)**

    ---

    Install, update and pin Frappe apps at create time or later with `fmx apps add`, private repos and monorepo subdirectories included.

-   :lucide-package:{ .lg .middle } &nbsp; **[Python and Node versions](python-node-versions.md)**

    ---

    Pin toolchain versions per bench, or let fmx auto-detect them from Frappe's requirements.

-   :lucide-code-2:{ .lg .middle } &nbsp; **[VS Code integration](vscode.md)**

    ---

    Attach VS Code to a bench's running container: fmx's extension set, and a Frappe debug config that steps into framework code.

-   :lucide-wrench:{ .lg .middle } &nbsp; **[Admin tools](admin-tools.md)**

    ---

    Mailpit for mail and Adminer for the database.

-   :lucide-key:{ .lg .middle } &nbsp; **[Password-protecting a bench](auth.md)**

    ---

    The `fmx auth` basic auth prompt that can front the whole site, one site among several, or just the admin tools.

</div>

## Domains, security and data

<div class="grid cards" markdown>

-   :lucide-globe-2:{ .lg .middle } &nbsp; **[Domains and remote access](domains.md)**

    ---

    How routing works, serving a bench on multiple domains, and tunneling a local bench to the internet.

-   :lucide-settings-2:{ .lg .middle } &nbsp; **[Customizing the bench's nginx](nginx-customization.md)**

    ---

    Add your own nginx directives, server blocks, or take over a domain completely, without fmx's own render overwriting what you wrote.

-   :lucide-shield-check:{ .lg .middle } &nbsp; **[HTTPS certificates](ssl.md)**

    ---

    Let's Encrypt over HTTP-01 or Cloudflare DNS-01, fmx's own CA for locally trusted development certificates, or a certificate you bring yourself.

-   :lucide-server:{ .lg .middle } &nbsp; **[Hosting on a server](hosting.md)**

    ---

    The end-to-end runbook: fresh server to HTTPS-served production benches, one domain per client.

-   :lucide-archive:{ .lg .middle } &nbsp; **[Backup and restore](backup-restore.md)**

    ---

    Three tools, three jobs: `bench` owns site data, fmx owns its own safety nets around migrations and deploys, the host filesystem gets copies off the machine. Which is which, and how to restore.

-   :lucide-database:{ .lg .middle } &nbsp; **[External database](external-database.md)**

    ---

    Point a site at your own MariaDB server instead of fmx's `mariadb`. Declared per site, not per bench.

</div>

## Elsewhere

A few tasks are documented where the thing they change lives:

| I want to | Page |
|---|---|
| Switch a bench between `dev` and `prod` | [Environments](../concepts/environments.md) |
| Raise the file upload limit | [`upload_limit` reference](../reference/configuration/bench-basics.md#upload-limit) |
| Run fmx on Windows | [Installation](../getting-started/installation.md#windows) |
| Run bench commands, or get a shell in a bench | [`fmx shell` command](../commands/shell.md) |
| Restart or drain a single process without touching the whole bench | [Inside the bench container](../reference/bench-container.md) |
