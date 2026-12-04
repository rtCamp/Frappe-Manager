# Running a server

For whoever is responsible for a bench once it leaves your laptop: the domain it answers on, its certificate, its database, and keeping its data safe. If you're after the day-to-day of editing a bench on your own machine instead, see [On your machine](../develop/index.md).

<div class="grid cards" markdown>

-   :lucide-server:{ .lg .middle } &nbsp; **[Hosting on a server](hosting.md)**

    ---

    The end-to-end runbook: fresh server to HTTPS-served production benches, one domain per client.

-   :lucide-globe-2:{ .lg .middle } &nbsp; **[Domains and remote access](domains.md)**

    ---

    How routing works, serving a bench on multiple domains, and tunneling a local bench to the internet.

-   :lucide-shield-check:{ .lg .middle } &nbsp; **[HTTPS certificates](https/index.md)**

    ---

    Let's Encrypt over HTTP-01 or Cloudflare DNS-01, fmx's own CA for locally trusted development certificates, a certificate you bring yourself, renewals, and where TLS terminates.

-   :lucide-key:{ .lg .middle } &nbsp; **[Password-protecting a bench](auth.md)**

    ---

    The `fmx auth` basic auth prompt that can front the whole site, one site among several, or just the admin tools.

-   :lucide-archive:{ .lg .middle } &nbsp; **[Backup and restore](backup-restore.md)**

    ---

    Three tools, three jobs: `bench` owns site data, fmx owns its own safety nets around migrations and deploys, the host filesystem gets copies off the machine. Which is which, and how to restore.

-   :lucide-database:{ .lg .middle } &nbsp; **[External database](external-database.md)**

    ---

    Point a site at your own MariaDB server instead of fmx's `mariadb`. Declared per site, not per bench.

-   :lucide-settings-2:{ .lg .middle } &nbsp; **[Customizing the bench's nginx](nginx-customization.md)**

    ---

    Add your own nginx directives, server blocks, or take over a domain completely, without fmx's own render overwriting what you wrote.

-   :lucide-activity:{ .lg .middle } &nbsp; **[Monitoring with New Relic](telemetry.md)**

    ---

    Report the production web process to New Relic APM: turning it on, rotating the ingest key, and tuning the agent's own config.

</div>

Reaching for [Admin tools](../develop/admin-tools.md)? Adminer answers unauthenticated, so on a bench reachable from outside the machine it is a real database console with no lock on the door until `fmx auth enable BENCH --tools` protects it.

## Elsewhere

A few tasks are documented where the thing they change lives:

| I want to | Page |
|---|---|
| Switch a bench between `dev` and `prod` | [Environments](../concepts/environments.md) |
| Raise the file upload limit | [`upload_limit` reference](../reference/configuration/bench-basics.md#upload-limit) |
