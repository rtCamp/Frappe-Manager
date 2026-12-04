# When fmx writes to your files

Most fmx commands write more than the thing you asked for. A `fmx start` refreshes nginx overlays, a `fmx create` mints secrets and picks a subnet, a `fmx services start` rebuilds vhosts. That is by design: fmx owns a set of generated artifacts and keeps them current so the operation you ran can actually succeed.

This page says when a change reaches an install that already exists. [Reconcile vs migration](../concepts/reconcile-vs-migration.md) explains the two mechanisms behind that and the rule contributors apply when deciding where a new write belongs; [Workspace layout](../machine/workspace.md#ownership) has which files fmx owns outright, which it shares with you, and which are durable state.

## Writes outside `~/frappe`

One command reaches past fmx's own directory tree entirely: `fmx ssl ca install` adds fmx's dev CA to the host OS trust store, best-effort and reversed by `fmx ssl ca remove`.

- **macOS**: the login keychain, `~/Library/Keychains/login.keychain-db`.
- **Linux**: `/usr/local/share/ca-certificates/fm-dev-ca.crt` (Debian/Ubuntu) or `/etc/pki/ca-trust/source/anchors/fm-dev-ca.crt` (RHEL/Fedora), both via `sudo`.
- **Every NSS database found**: Firefox and Chrome keep their own certificate stores separate from the OS, and fmx writes to each profile's database too.

A locked keychain or a non-interactive run with no `sudo` skips the write rather than failing the certificate issue, and prints the manual command to finish it by hand. This is the single most invasive write fmx performs on a host; everything else in this page stays under `~/frappe` or inside a container.

## Reading the effect of a change

Where a change lands is not the same as when it takes effect.

| written to | applied by |
|---|---|
| a proxy `conf.d` or `vhost.d` file | an nginx reload, which the writing command performs |
| a bench nginx `custom/` file | bench nginx starting, so the next `fmx start` |
| a supervisor program's `command=` line, such as the gunicorn wrapper | `fmx restart BENCH`, which re-executes it from disk |
| a container's environment or published ports | recreating that container, not restarting it |
| a bind mount | recreating that container |

The last two are why `fmx services ports` recreates the proxy rather than restarting it, and why `fmx restart` is the command that applies a changed gunicorn wrapper: nothing can reach an already-running supervisor program's in-memory command line except re-executing it.

## Commands that write nothing

`fmx list`, `fmx info`, `fmx logs` and the rest of the observer commands hold no lock and write nothing; see [Observers are never fenced](locks.md#observers) for the full list and the one exception.
