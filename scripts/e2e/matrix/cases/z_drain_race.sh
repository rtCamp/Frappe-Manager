#!/usr/bin/env bash
# Group Z -- the worker-registration race `fmx stop`'s drain message now NAMES (item 4: "N
# worker container(s) still starting, not yet registered") rather than silently mistaking for
# an empty queue. This proves the race itself is harmless: a worker container can be `Up` with
# its `rq worker` process still importing frappe and connecting to redis -- not yet counted by
# `get_rq_worker_status()` -- for a moment after `fmx start` returns. A job enqueued in exactly
# that window, immediately followed by `fmx stop` (default --drain), must never be left running
# inside a container the stop then tears down: it either finishes before the teardown (the
# worker grabbed it before `rq:suspended` was set), or it never starts at all until the next
# `fmx start` clears the flag (the worker saw `rq:suspended` first and left it queued). Both are
# fine; a job stuck mid-flight with its worker gone is not, and is what this proves cannot
# happen -- RQ's own job hash reports that as `status == "failed"`, which this never sees.
#
# Reuses u_update_restart.sh's `_u_enqueue_sleep_job`-style enqueue -- every case file is
# sourced into one process, so these names are already shared.

describe Z70 "fmx stop --drain racing a job enqueued the instant a bench starts: the job finishes, or never starts until the next fmx start -- never cut off mid-flight by a late-registering worker (mount-prod)"
case_Z70() {
    local bench jobid status waited=0

    snapshot_bench mount-prod || return
    bench="$SNAPSHOT_BENCH"
    expect_http_until "${bench}.localhost" 200

    # A fresh start, not the snapshot's already-warm one: a worker container takes a moment
    # after `fmx start` returns to connect to redis and register with RQ, and THAT gap -- not a
    # long-running one -- is the race this case has to hit.
    fmx stop "$bench"
    expect_rc 0 "stop before opening the race" || return
    fmx start "$bench"
    expect_rc 0 "start" || return

    # Enqueued in the same breath as the `fmx stop` below, before any worker can plausibly have
    # registered yet. frappe.enqueue resolves `method` by importing everything before the last
    # dot as a MODULE, so this has to be a real importable path -- frappe.db.sql fails that
    # (frappe.db is a runtime attribute, not a module) -- and
    # frappe.utils.background_jobs.test_job(s=...) is frappe's own dummy job for exactly this.
    fmx shell "$bench" --bench-console -c \
        "import frappe; job = frappe.enqueue('frappe.utils.background_jobs.test_job', s=20, queue='default', timeout=50); print('Z70_JOBID=' + job.id)"
    expect_rc 0 "enqueue the race job" || return
    jobid="$(grep -o 'Z70_JOBID=[^ ]*' <<<"$FM_OUT" | tail -1)"
    jobid="${jobid#Z70_JOBID=}"
    [[ -n "$jobid" ]] || { fail "could not read the enqueued job id back from bench console"; return; }

    fmx stop "$bench"
    expect_rc 0 "stop (default --drain) racing a job enqueued the instant the bench came up"

    fmx start "$bench"
    expect_rc 0 "start again, so a job left queued through the race gets a worker to run it"

    # The job must land on "finished" -- whether the drain waited for it to actually complete
    # before the teardown, or it sat queued through the whole stop/start round trip and only
    # ran after this restart. It must NEVER report "failed": RQ's own mark for a job whose
    # worker died out from under it mid-execution, the exact cut-off this proves cannot happen.
    while ((waited < 90)); do
        status="$(docker exec "fm__${bench}__redis-queue" redis-cli HGET "rq:job:$jobid" status 2>/dev/null | tr -d '[:space:]')"
        if [[ "$status" == "failed" ]]; then
            fail "job $jobid was cut off mid-flight by the race (RQ status: failed)"
            return
        fi
        [[ "$status" == "finished" ]] && break
        sleep 2
        waited=$((waited + 2))
    done
    [[ "$status" == "finished" ]] || fail "job $jobid never reached 'finished' within 90s of the bench coming back up (last status: ${status:-unknown})"
}
