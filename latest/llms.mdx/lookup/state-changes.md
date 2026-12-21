# When fmx writes to your files (/lookup/state-changes)

Most fmx commands write more than the thing you asked for: a `fmx start` refreshes nginx overlays, a `fmx create` mints secrets and picks a subnet, a `fmx services start` rebuilds vhosts. [Workspace layout](/lookup/workspace#ownership) has the full table of which files fmx owns outright, shares with you, or leaves as durable state.

## Writes outside `~/frappe` [#writes-outside-frappe]

One command only: `fmx ssl ca install` adds fmx's dev CA to the host OS trust store (reversed by `fmx ssl ca remove`).

| Platform | Location |
|---|---|
| macOS | login keychain, `~/Library/Keychains/login.keychain-db` |
| Linux (Debian/Ubuntu) | `/usr/local/share/ca-certificates/fm-dev-ca.crt`, via `sudo` |
| Linux (RHEL/Fedora) | `/etc/pki/ca-trust/source/anchors/fm-dev-ca.crt`, via `sudo` |
| Every NSS database found | Firefox and Chrome profiles, each with their own cert store |

A locked keychain or a non-interactive run with no `sudo` skips the write rather than failing the issue, and prints the manual command to finish it by hand.

## Why a change writes immediately or waits for a migration [#why-some-changes-happen-on-their-own]

| Files | Rewritten | When |
|---|---|---|
| nginx overlays, trusted proxy ranges, bench auth config (fmx-owned outright) | every run, whenever derived state differs from disk | immediately; delete one by hand and the next command restores it |
| `docker-compose.yml`, `bench_config.toml`, `fm_config.toml`, `site_config.json` (hold your choices too) | only by `fmx services migrate` / `fmx migrate` | versioned, backed up first, allowed to stop things; see [Migrations](/lookup/migrations) |

## Where a change lands vs. when it takes effect [#reading-the-effect-of-a-change]

| Written to | Applied by |
|---|---|
| a proxy `conf.d` or `vhost.d` file | an nginx reload, performed by the writing command |
| a bench nginx `custom/` file | bench nginx starting, i.e. the next `fmx start` |
| a supervisor program's `command=` line (e.g. the gunicorn wrapper) | `fmx restart BENCH`, which re-executes it from disk |
| a container's environment or published ports | recreating that container, not restarting it |
| a bind mount | recreating that container |

<Callout type="info" title="Why ports and env vars need a recreate, not a restart">
Nothing can reach an already-running supervisor program's in-memory command line except re-executing it. That is why `fmx services ports` recreates the proxy rather than restarting it, and why `fmx restart` (not `fmx start`) applies a changed gunicorn wrapper.
</Callout>

## Commands that write nothing [#commands-that-write-nothing]

`fmx list`, `fmx info`, `fmx logs` and the rest of the observer commands hold no lock and write nothing; full list and the one exception: [Observers are never fenced](/lookup/locks#observers).