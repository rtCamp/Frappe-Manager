# Upgrades and migrations (/understand/upgrades-and-migrations)

Updating the `fmx` CLI does not update what it manages. The CLI, the shared services on disk, and each bench's own files can all be at different versions at once, and fmx tracks each one separately rather than assuming they match.

## Why the upgrade is two tiers, not one [#why-two-tiers]

Global services and configuration (the shared databases, the proxy, fmx's own top-level config) migrate separately from benches, because a services-tier change can be a host-wide cutover, for example renaming the addresses every bench on the host dials to reach its database, where every bench needs to agree on the new shape at once. A single bench's migration is comparatively self-contained: it only rewrites that bench's own files.

That difference in blast radius is why they're two commands instead of one. Running the services migration never touches a bench's own version, and running a bench's migration never reaches for the services tier on its own.

## Why `fmx migrate` refuses instead of migrating services for you [#why-migrate-refuses]

Once the services tier is behind, every bench command that would normally offer to migrate inline refuses outright instead, naming the services migration as the fix. The reasoning is in what a services cutover can do: it can take every bench down and rewrite the addresses they all depend on, which is too large a side effect to trigger as a side door off a single bench's update. Migrating a bench meaningfully assumes the shared foundation under it is already current, not that a bench command will notice and fix that foundation for you.

That refusal doesn't trust the version ledger alone: `fmx migrate` also reads the services compose file directly, and refuses the same way if it still names the pre-rename `global-db` service, whatever version `fm_config.toml` claims: "fmx's global services & configuration are still on the old shape (the compose file has 'global-db', not 'mariadb') whatever vX.Y.Z claims. Run 'fmx services migrate' first." A ledger that claims current while the compose file disagrees is exactly the state that would otherwise let a bench migration rewrite `db_host: global-db` to `mariadb` in every site's config against a database still literally named `global-db`.

## Why most commands refuse against a bench that's behind [#why-commands-refuse-on-a-behind-bench]

A command that reads or changes a bench assumes its on-disk shape, the compose files, the generated config, matches what the running CLI understands. A bench left behind one or more migrations doesn't make that assumption safe: acting on it blind risks misreading old config as current, or writing a new shape on top of an old one that was never updated to receive it. Refusing and naming the fix is the alternative to guessing, and guessing wrong here means corrupting a bench rather than merely failing a command.

That's also why an unrecognized version refuses rather than falling back to a default: fmx would otherwise have to guess which, if any, migrations already applied, and a wrong guess means either skipping real schema changes or re-running ones that already happened against state that's no longer what they expect. See [the version-tracking reference](/lookup/migrations) for exactly where each version is recorded.

A handful of commands stay reachable regardless, on purpose: pruning old backups and images has to keep working precisely when a bench is in the worst shape to migrate, a full disk, since pruning only deletes files the migrations themselves don't manage and can't make the situation worse.

## Why a lock exists at all [#why-a-lock-exists]

Two fmx processes acting on the same host, or the same bench, without knowing about each other is exactly how a host or a bench ends up corrupted: one process rewriting state the other assumed was stable underneath it. Locking exists to turn that collision into a clear refusal for one side instead of a corrupted result for both.

The lock is scoped at two levels for the same reason the migration tiers are split: a host-wide lock protects against a migration starting while anything else runs anywhere, since a migration can take every bench down at once, while a per-bench lock keeps one bench's mutation from colliding with another bench's, without needlessly blocking unrelated benches from working at the same time.

Within a bench, only operations that actually change it take an exclusive hold; commands that only read, logs, info, a shell, take none, which is deliberate: fencing a read would only add noise, never prevent a real collision. Observation commands (listing benches, checking status) hold nothing at either level, which is exactly what makes them usable to see what's happening *during* a migration or any other locked operation, rather than going dark at the one moment you'd want to check.

The lock itself is a plain OS file lock, chosen because it needs nothing to clean up after a crash and never makes the losing side wait: see [Process locks](/lookup/locks) for exactly what that means in practice.

## See also [#see-also]

<Cards>
<Card title="How the pieces fit together" href="/understand/architecture">
The shared-vs-per-bench split this page's two migration tiers follow.
</Card>

<Card title="Every lock and gate-skip list" href="/lookup/locks">
Exactly which commands take which hold, and which skip the migration gate entirely.
</Card>

<Card title="Version tracking and backups" href="/lookup/migrations">
Where each version is recorded, the minimum supported version, and the backup/rollback flags.
</Card>
</Cards>