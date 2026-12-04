# Reconcile vs migration

fmx changes an existing host in exactly two ways. This is the rule contributors apply when deciding where a new write belongs.

## Reconcile on use

Re-derive an artifact fmx wholly owns, on every run, and write only when the content differs. Cheap, silent, self-healing: a file deleted by hand, lost with a recreated container or never written by an older fmx comes back on the next command.

This is correct only when all three hold:

- the artifact is fmx-generated and disposable, so regenerating it costs nothing;
- its absence or staleness breaks the very operation about to run;
- the content is derived from **runtime state**, such as the live network subnet, which database engines have sites, or which proxy ranges are trusted.

`ensure_fm_nginx_confs` is the model. It writes the bench's real-ip, upload-limit and auth overlays from the live subnet and the bench's own config, compares content before writing, touches only blocks carrying an fmx marker, reloads nginx once if anything changed, and refuses to leave a config nginx rejects.

## Migration

`fmx services migrate` for the shared services tier, `fmx migrate` for benches. Versioned, one-shot, backed up, and allowed to stop things.

This is correct when the change is tied to **fmx's version** rather than to runtime state, and especially when it rewrites a durable file you can edit: `docker-compose.yml`, `bench_config.toml`, `site_config.json`, `fm_config.toml`.

## The line

The question that separates them is not "is this a file write" but **"what decides the content?"**

If the answer is *the state of this host right now*, it belongs in a reconcile. If the answer is *which version of fmx is installed*, it belongs in a migration.

Getting that backwards produces a specific, recognisable failure: a command you ran for one reason silently edits a file you own, at a moment you did not choose, and the edit does not take effect when it is made. The file on disk and the process actually running then disagree indefinitely, with nothing said.

A deferred effect is the tell: if the code has to print "applies on the next recreate", the change wanted a migration.

Two properties decide whether a version-derived reconcile is survivable:

| | safe | not safe |
|---|---|---|
| artifact | fmx-generated, disposable, regenerated from scratch | durable state you may have edited |
| effect | immediate, or on a reload the same command performs | deferred to a later recreate or restart |

`fm_headers.conf` is rewritten whenever fmx ships different content for it, which is version-derived, and that is fine: it is a file fmx wholly owns and the worst case is one stale header until the next reload.

The same treatment applied to a compose file would not be fine. A compose file carries the host's subnets, ports and secret paths, and its environment is read once, at container creation.

**See also:** [When fmx writes to your files](../reference/state-changes.md): which files fall into which category, and when a change reaches an existing install.
