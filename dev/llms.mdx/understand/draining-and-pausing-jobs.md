# Draining and pausing jobs (/understand/draining-and-pausing-jobs)

Stopping, restarting, updating or deploying a bench can land in the middle of a job a worker is still running. This page is about that moment, the job in flight, not jobs still waiting in a queue; see [Background jobs and workers](/understand/background-jobs) for queues, worker containers and the scheduler.

## Why workers drain by default [#why-workers-drain-by-default]

Left alone, a restart would simply kill whatever a worker happened to be doing. fmx's default instead suspends workers through a flag, waits for every job already in flight to finish, and only then proceeds; a worker holding no job is treated as idle immediately rather than waited on, and one that's gone unresponsive past a budget is declared stale and skipped, so a single dead worker can't block every restart forever.

That default trades speed for never losing or corrupting a job mid-write. Two faster, lossier alternatives exist for when that trade isn't worth it: interrupting in-flight jobs outright, SIGINT to each worker, and a second SIGINT if it's still busy 15 seconds later (`[workers].kill_timeout`), escalating to a supervisor stop only if that doesn't end it either, with RQ marking the job failed or retried the next time a worker cleans up, within about 10 minutes, or killing everything immediately along with the rest of the bench. Which one is right depends on whether the job matters more than the time to restart.

Those budgets are enforced by the fmx inside the bench image, not by the fmx on your host, so a bench still running an image built before that ladder was fixed takes closer to a minute to interrupt its workers however current your CLI is. [Rebuilding or re-pulling the image](/lookup/docker) is what moves it.

**The gate is shared, not restart-specific.** Stop, update, adding an app and switching an image all suspend workers through the same mechanism and wait out the same budget before proceeding, rather than each reinventing when it's safe to touch a running job. `fmx stop` skips that ladder when it ends a job: it stops the containers outright, ten seconds' grace before Docker kills them, workers included, so a job still running when they go down stays recorded as running until the bench is started again, since no worker survives to run RQ's own cleanup in the meantime.

**Switch is the one exception that can't fall back to interrupting.** Everywhere else, failing to drain in time just means a slower or lossier restart. A switch that's about to migrate the schema can't make that trade: a job still running against the *old* schema when the migrate starts would corrupt data, so a switch that can't drain in time aborts instead of proceeding undrained. Its `--no-drain` differs from everyone else's too: elsewhere `--no-drain` skips the suspend outright, but switch suspends RQ immediately regardless, because that suspend has to survive until the migrate runs or the swap replaces the containers; it then interrupts whatever was already running, the same SIGINT ladder, right before `bench migrate` starts, or leaves the interrupt to the swap on a run that isn't migrating. See [How a switch works](/understand/deploy-pipeline).

<Callout type="warn" title="The budget is a backstop, not a redesign">
For the two built-in workers, the point at which fmx gives up waiting and kills the process outright sits deliberately past the queue's own job timeout, so a job that's simply slow hits Frappe's own timeout first, rather than being killed by the restart itself. A custom worker's own timeout decides the same thing for its own queue; set it above the longest job that queue runs. Exact budgets: [`[workers]`](/lookup/configuration/deploy#workers).
</Callout>

**The suspend outlives the command that raised it.** Draining suspends the queue through a flag that survives a crash, not just the local command's own lifetime, so a worker that comes back mid-drain comes back suspended too, and whatever raised the suspend resumes it at the end, even after an abort.

**An image too old to carry fmx's own drain logic can't be drained at all**, since the draining itself runs inside the frappe container. Commands other than switch treat that as a warning and proceed undrained rather than report a phantom timeout; switch alone aborts, for the same schema-safety reason above.

## A paused bench always says so [#a-paused-bench-always-says-so]

If something that suspended workers is killed before it resumes them, a crash, a forced kill, a Ctrl-C past the point of no return, the suspension doesn't just silently stay in place. The next command that touches the bench checks for it and reports it rather than quietly draining an already-suspended queue a second time, because the alternative is a bench that looks healthy while nothing processes a single email or scheduled job.

A pause raised deliberately is treated differently: it's recorded as yours, reported as a deliberate state rather than a leftover, and nothing warns about it until you lift it yourself. That's the same mechanism used to park workers around manual database work: suspend, do the work, resume, with the suspension surviving a stop and restart in between so the manual work is actually safe.

## See also [#see-also]

- [Background jobs and workers](/understand/background-jobs): queues, worker containers and the scheduler
- [How a switch works](/understand/deploy-pipeline): where draining fits into a deploy
- [Pausing jobs for manual work](/lookup/commands/jobs) and [Inside the bench container](/lookup/bench-container): the exact commands