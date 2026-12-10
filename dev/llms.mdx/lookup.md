# Reference (/lookup)

For the mental model start at [How fmx works](/understand); for jobs to do see [Guides](/tasks).

<Cards>
<Card title="Commands" href="/lookup/commands">
Every `fmx` command and flag, generated straight from the live CLI.
</Card>

<Card title="Configuration files" href="/lookup/configuration">
Every key in `fm_config.toml` and `bench_config.toml`: default, type, the environment variable that overrides it, and the command that changes it.
</Card>

<Card title="Workspace layout" href="/lookup/workspace">
The on-disk tree under `~/frappe/`: where each config file sits, and which files fmx rewrites under you.
</Card>

<Card title="Docker networks, volumes and compose files" href="/lookup/docker">
The Docker objects fmx creates, who may reach whom, and where the state lives.
</Card>

<Card title="Services" href="/lookup/services">
The containers fmx runs: shared once per machine, and one stack per bench.
</Card>

<Card title="Processes and logging" href="/lookup/processes">
What runs inside each container, and where each log lands.
</Card>

<Card title="Logs and debugging" href="/lookup/logs">
Where every log lives, what `fm.log` and `fmx logs` each show you, the JSON access log, console verbosity flags, rotation.
</Card>

<Card title="Migrations" href="/lookup/migrations">
How the two migration tiers behave: why `fmx migrate` refuses a stale services tier, what happens when a migration step fails partway, and which backups it skips automatically.
</Card>

<Card title="Migration history" href="/lookup/migration-history">
What each shipped migration actually changed, version by version, plus the extra backup artifacts individual versions take.
</Card>

<Card title="fmx's own backups" href="/lookup/backups">
The configuration and database snapshots fmx takes before a migration, services migration, or a schema-changing deploy. Where they land, restoring one by hand, what each flag changes.
</Card>

<Card title="Process locks" href="/lookup/locks">
How fmx processes on one host keep out of each other's way: the host-wide migration lock, the per-bench lock, and why observation commands are never fenced.
</Card>

<Card title="What fmx writes" href="/lookup/state-changes">
Which files fmx regenerates without asking, which it shares with you through markers, which are yours, and when a write actually takes effect.
</Card>

<Card title="Inside the bench container" href="/lookup/bench-container">
The second program also called `fmx`: the service manager that runs inside a bench container.
</Card>

<Card title="Driving fmx from a script" href="/lookup/scripting">
The machine-readable surface: structured output for any command, a live event stream, parseable addresses, and exit codes a script can branch on.
</Card>

<Card title="Certificate files and credential security" href="/lookup/ssl-certificate-files">
Where every certificate, key and DNS credential lives on disk, and what protects them.
</Card>

<Card title="Quick answers" href="/lookup/faq">
Short answers that cross more than one page. Something broken? See [Troubleshooting](/troubleshoot) instead.
</Card>

<Card title="Changelog" href="/changelog">
Every notable change, release by release.
</Card>
</Cards>