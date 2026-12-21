# Process locks (/lookup/locks)

fmx processes on one host coordinate through lock files under `~/frappe/locks/`, using the OS's `flock`: a hold vanishes the instant its process exits, however it dies, provided nothing it started still has the lock file open. fmx opens every handle non-inheritable for exactly that reason, so a child it execs or forks can never keep a grip alive under a pid nothing remembers. Acquisition never waits and the losing side is refused instantly, naming what was last recorded as running, except the one exclusive hold below, which waits briefly first.

## The host lock: `migration.lock` [#host]

One file for the whole host, held two ways:

| Holder | Hold type | Meaning |
|---|---|---|
| any ordinary command | shared | don't rewrite shared state under me |
| `fmx services migrate` (and the gate's inline "Update now") | exclusive, waits up to 5s for a moments-ago holder to clear | rewriting fmx's shared state; everyone out |
| `fmx migrate BENCH`/`all` (and the gate's inline run of it) | shared, same as an ordinary command | touches only the benches it targets, so it neither refuses nor is refused by anything outside them |

Shared holds never contend with each other, so any number of ordinary commands, and any number of bench migrations, run together exactly as before. The refusals below appear only around a **services** migration, the one holder that takes the grip exclusive:

```
⛔ fmx is busy: bake (pid 4242) is running on this host. Waited 5s for it to finish; let it finish, then re-run.
   # services migrate started during an ordinary command
⛔ migration (pid 4242) is in progress on this host; wait for it to finish and retry.
   # any ordinary command started during a services migration
⛔ fmx is busy: a services migration is migrating fmx's global services & configuration on this host. Let it finish, then re-run.
   # a bench migration started while a services migration holds the host
⛔ fmx is busy: migration (pid 4242) is recorded as the holder, but that process is not
   running -- the name may be stale (a lock a child inherits stays held after the process
   that claimed it exits). Check what is still using ~/frappe/locks/migration.lock, then
   clear the file by hand once you are sure nothing is.
   # that pid is gone, but something still has the lock open -- look, don't wait
```

A services migration can take every bench down and rebuild shared networks, which is why *starting one mid-anything* and *starting anything mid-services-migration* are both refused rather than interleaved. A bench migration carries no such risk to the rest of the host, so it takes the host lock shared, same as any command; what actually fences it is the per-bench lock below, taken exclusively for each bench it targets. A bench already busy with something else is simply dropped from that run (`migrate all` still migrates every other one) rather than refusing the whole batch.

## The bench lock: `bench-<name>.lock` [#bench]

One file per bench; bench A's operations never contend with bench B's.

| Holder | Hold type |
|---|---|
| `fmx bake BENCH` | shared |
| `switch`, `restart`, `delete`, `reset`, `update`, `create`, `prune`, `start`, `stop`, `apps add`, `migrate`, `jobs pause`/`jobs resume`, `telemetry enable`/`disable`, `ssl add`/`remove` | exclusive |
| `logs`, `info`, `shell`, other quick reads | none |

```
⛔ Bench mybench is busy: switch (pid 4242) is running on it. Let it finish, then re-run.
⛔ Bench mybench is busy: migration (pid 4242) is recorded as the holder, but that process
   is not running -- the name may be stale. Check what is still using
   ~/frappe/locks/bench-mybench.lock, then clear the file by hand once you are sure
   nothing is.
```

`fmx migrate` is the one exclusive holder that does not refuse the whole command when a target bench is busy: it drops that bench from the run instead (`Skipping it this run`, not `Let it finish, then re-run`), so `migrate all` still migrates everything else.

Two `fmx bake` runs on one bench may overlap (shared holds coexist); a standalone bake (`--apps`/`--config`, no bench) takes no bench lock at all.

## Commands that never fence [#observers]

`list`, `info`, `logs`, `services info`, `ssl list`, `apps list`, `domain list`, `tools status` hold no lock at either tier, including mid-migration. One exception: on a host with no services directory at all, any command, including an observer, creates the shared services, since there is nothing to observe until they exist.

## Limits [#limits]

| Limit | Detail |
|---|---|
| Scope | fmx-vs-fmx on this one host only; not other machines, not hand-run `docker` commands |
| Diagnostic name, never proof | with several *shared* holders the printed name is only the most recent one; a pid no longer running does NOT mean the lock is free, since whatever still holds it simply left no name of its own. fmx never clears a lock because its recorded pid looks dead; the refusal says so plainly and names the lock file instead, since "wait for it to finish" is a guess it cannot make at that point |
| `fmx shell` / `fmx compose` | release their hold once they hand off to docker (the fmx process is replaced), so an idle shell left open overnight never blocks a migration, but the interactive session itself is unprotected |

**See also:** [Migrations](/lookup/migrations), [What is on the machine](/understand), [What fmx writes](/lookup/state-changes)