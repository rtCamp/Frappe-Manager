# Reference

Lookup, not learning. These pages are written to be searched and deep-linked rather than read front to back. For the mental model start at [How fmx works](../concepts/index.md); for workflows see [On your machine](../develop/index.md), [Running a server](../server/index.md) and [Deployment](../deploy/index.md).

<div class="grid cards" markdown>

-   :material-cog:{ .lg .middle } **[Configuration files](configuration/index.md)**

    ---

    Every key in `fm_config.toml` and `bench_config.toml`: default, type, the environment variable that overrides it, and the command that changes it. One named anchor per key, for example [`restart_policy`](configuration/bench-basics.md#restart-policy) and [`[workers]`](configuration/deploy.md#workers).

-   :material-text-box-search:{ .lg .middle } **[Logs and debugging](logs.md)**

    ---

    Where every log lives, what `fm.log` and `fmx logs` each show you, the JSON access log both nginx hops share, the console verbosity flags, and how to rotate the logs nothing rotates for you.

-   :material-database-arrow-up:{ .lg .middle } **[Migrations](migrations.md)**

    ---

    How the two migration tiers behave: why `fmx migrate` refuses a stale services tier, why a stale bench is refused rather than used, what `--on-failure` decides, and which backups can be skipped.

-   :material-history:{ .lg .middle } **[Migration history](migration-history.md)**

    ---

    What each shipped migration actually changed, version by version, plus the extra backup artifacts individual versions take. The archaeology page for installs that sat out several releases.

-   :material-archive:{ .lg .middle } **[fmx's own backups](backups.md)**

    ---

    The configuration and database snapshots fmx takes before a migration, services migration, or a schema-changing deploy, so fmx can undo fmx. Where they land, restoring one by hand, and what each `--on-failure`/`--skip-backup` flag changes.

-   :material-lock:{ .lg .middle } **[Process locks](locks.md)**

    ---

    How fmx processes on one host keep out of each other's way: the host-wide migration lock, the per-bench lock behind `switch` and `bake` refusals, and why observation commands are never fenced.

-   :material-file-edit:{ .lg .middle } **[What fmx writes](state-changes.md)**

    ---

    Which files fmx regenerates without asking, which ones it shares with you through markers, and which are yours. Also when a write actually takes effect, since a reload, a restart and a recreate apply different things.

-   :material-sitemap:{ .lg .middle } **[Architecture](architecture/index.md)**

    ---

    The runtime topology: which containers exist in each tier, the shared networks and volumes, the on-disk layout of a bench, and which process serves what inside the bench container.

-   :lucide-cpu:{ .lg .middle } **[Inside the bench container](bench-container.md)**

    ---

    The second program also called `fmx`: the service manager that runs inside a bench container. Restart one process, drain jobs before a migration, or debug a stuck service without touching the rest of the bench.

-   :material-console-line:{ .lg .middle } **[Driving fmx from a script](scripting.md)**

    ---

    The machine-readable surface: `--help --json` to discover commands, a command's own `--json` for its result, `--events json` to watch a run live, addresses, exit codes, and what still isn't scriptable.

</div>

Command flags are documented per command under [Commands](../commands/index.md).
