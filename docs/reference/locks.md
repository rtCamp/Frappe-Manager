# Process locks

fmx processes on one host coordinate through lock files under `~/frappe/locks/`, so two of them can no longer corrupt a host or a bench by running blind to each other. The mechanism is the operating system's `flock`: a hold vanishes the instant its process exits or dies, however it dies, PROVIDED nothing it started still has the lock file open. fmx opens it non-inheritable itself for exactly that reason, so a child it execs or forks can never keep a grip alive under a pid nothing remembers. Acquisition never waits, so the losing side is refused instantly with a sentence naming what was last recorded as running.

Day to day you will not notice any of this. Locks only speak up when two operations genuinely collide, and then one of them gets a message instead of both getting a corrupted state.

## The host lock: `migration.lock` {#host}

One file for the whole host, held two ways:

| Who | Hold | Meaning |
|---|---|---|
| every ordinary command | shared | "don't migrate under me while I run" |
| `fmx migrate`, `fmx services migrate`, the gate's inline "Update now" | exclusive | "I am rewriting fmx's state; everyone out" |

Shared holds never contend with each other, so any number of ordinary commands run together exactly as before. The refusals appear only around migrations:

```
⛔ fmx is busy: bake (pid 4242) is running on this host. Let it finish, then re-run.        # migration during a bake
⛔ migration (pid 4242) is in progress on this host; wait for it to finish and retry.      # any command during a migration
⛔ fmx is busy: migration (pid 4242) is recorded as the holder, but that process is not     # that pid is gone, but something
   running -- the name may be stale (a lock a child inherits stays held after the process   # still has the lock -- look, don't wait
   that claimed it exits). Check what is still using ~/frappe/locks/migration.lock, then
   clear the file by hand once you are sure nothing is.
```

A migration can take every bench down and rebuild shared networks, which is why *starting one mid-anything* and *starting anything mid-migration* are both refused rather than interleaved.

## The bench lock: `bench-<name>.lock` {#bench}

One file per bench, so bench A's operations never affect bench B:

| Who | Hold | Meaning |
|---|---|---|
| `fmx bake BENCH` | shared | "long read in progress; don't mutate this bench under me" |
| `switch`, `restart`, `delete`, `reset`, `update`, `create`, `prune`, `start`, `stop`, `apps add`, `telemetry enable`/`disable`, `ssl add`/`remove` | exclusive | "mutating this bench; everyone out" |
| `logs`, `info`, `shell`, other quick reads | none | fencing them would be noise |

So a `delete` cannot remove a workspace mid-`bake`, two `switch`es cannot race the `[deployments]` rollback ledger, and a second mutator is refused naming the first:

```
⛔ Bench mybench is busy: switch (pid 4242) is running on it. Let it finish, then re-run.
⛔ Bench mybench is busy: switch (pid 4242) is recorded as the holder, but that process is
   not running -- the name may be stale. Check what is still using the bench's lock file,
   then clear it by hand once you are sure nothing is.
```

Two bakes on one bench may overlap (shared holds coexist), and a standalone bake (`--apps`/`--config`) touches no bench and takes no bench lock.

## Observers are never fenced {#observers}

The observation commands (`list`, `info`, `logs`, `services info`, `ssl list`, `apps list`, `domain list`, `tools status`) hold nothing at either tier and keep working even mid-migration, which is exactly when you want to peek at what is happening. For the same reason they never auto-start a stopped global stack: an observer reports the stack as it finds it.

## Limits, stated plainly

- The locks cover **fmx-vs-fmx on this host**: not other machines, and not hand-run `docker` commands.
- The name written into a lock file is diagnostic, never proof of who currently holds it: with several *shared* holders it carries only the most recent one, and a pid that is no longer running does NOT mean the lock is free; whatever still holds it simply left no name of its own. fmx never clears a lock because its recorded pid looks dead; the refusal instead says so plainly and names the lock file, since "wait for it to finish" is a guess it cannot make at that point.
- `fmx shell` and `fmx compose` release their hold when they hand off to docker (the fmx process is replaced), so an idle shell left open overnight never blocks a migration; the flip side is that the interactive session itself is not protected from one.

**See also:** [Migrations reference](migrations.md), [Architecture reference](architecture.md)
