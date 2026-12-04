# On your machine

For the bench on your own laptop: the apps, toolchains, editor and admin tools you reach for while you work. If you're setting up or looking after a bench on a server instead, see [Running a server](../server/index.md).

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

</div>

Before a risky migration, take your own copy of the site data with `bench backup`: covered on the server side, in [Backup and restore](../server/backup-restore.md).

## Elsewhere

A few tasks are documented where the thing they change lives:

| I want to | Page |
|---|---|
| Run fmx on Windows | [Installation](../getting-started/installation.md#windows) |
| Run bench commands, or get a shell in a bench | [`fmx shell` command](../commands/shell.md) |
| Restart or drain a single process without touching the whole bench | [Inside the bench container](../reference/bench-container.md) |
