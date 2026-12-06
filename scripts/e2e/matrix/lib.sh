#!/usr/bin/env bash
# Assertions and bookkeeping shared by every matrix case.
#
# A case is a bash function `case_<ID>`. It never calls `exit`: a failed assertion marks the
# case and returns, so a run of 70 cases reports 70 results instead of stopping at the first.

# Default to the venv of the checkout these cases live in, NOT a fixed path: a run launched from
# a second checkout silently exercised ~/fm-src and reported a whole pass against code that did
# not contain the fixes under test.
FM_BIN="${FM_BIN:-$(cd "${BASH_SOURCE[0]%/*}/../../.." && pwd)/.venv/bin/fmx}"
E2E_RUN_DIR="${E2E_RUN_DIR:-$HOME/fm-e2e}"
E2E_REPORT="${E2E_REPORT:-$E2E_RUN_DIR/report.tsv}"
# The durable record: never truncated, grows across every run forever. report.tsv is REBUILT
# from this file's own tail after each case (see rebuild_report), never appended to separately --
# two independent appends is how a disk that goes full mid-case used to leave a PASS in one file
# and nothing in the other, with the summary counting the file that lost the race.
E2E_HISTORY="${E2E_HISTORY:-$HOME/fm-e2e-history.tsv}"

declare -a CASE_IDS=()
declare -A CASE_DESC=()
declare -a CASE_CLEANUP=()
# Per-id override for report.tsv's free-text column, used only by the disk-floor abort below --
# every ordinary case's row uses CASE_DESC instead.
declare -A CASE_REPORT_NOTE=()
# Where in E2E_HISTORY this run's own rows start; set by run.sh before the first case runs.
E2E_HIST_START=0
# run.sh's summary and exit code read these, never report.tsv: a file write can fail on a full
# disk, a counter assignment cannot.
E2E_PASSED=0
E2E_FAILED=0
E2E_ERRORED=0
E2E_SKIPPED=0
declare -a E2E_FAILED_LIST=()  # "id<TAB>description", for run.sh's failed: listing
declare -a E2E_ERRORED_LIST=()  # same shape, for run.sh's errored: listing
CURRENT_LOG=""
CASE_FAILURES=0

c_red() { printf '\033[31m%s\033[0m' "$*"; }
c_green() { printf '\033[32m%s\033[0m' "$*"; }
c_yellow() { printf '\033[33m%s\033[0m' "$*"; }
c_dim() { printf '\033[2m%s\033[0m' "$*"; }

# describe <ID> <one-line description>
describe() {
    CASE_IDS+=("$1")
    CASE_DESC["$1"]="$2"
}

log() { printf '%s\n' "$*" | tee -a "$CURRENT_LOG" >&2; }

fail() {
    CASE_FAILURES=$((CASE_FAILURES + 1))
    log "  $(c_red FAIL) $*"
    return 1
}

pass() { log "  $(c_green ok) $*"; }

# Everything fmx does in a case goes through here. The streams are kept APART: a `--json`
# answer must be alone on stdout, while the spinner and every status line go to stderr, so a
# merged capture would fail the JSON contract on output that honours it.
#   FM_OUT    both, in the order a human saw them  -> expect_out
#   FM_STDOUT stdout only                          -> expect_json / expect_jv
#   FM_STDERR stderr only
FM_OUT=""
FM_STDOUT=""
FM_STDERR=""
FM_RC=0

_fmx_capture() {
    local out err
    out="$(mktemp)"
    err="$(mktemp)"
    COLUMNS=500 "$@" >"$out" 2>"$err"
    FM_RC=$?
    FM_STDOUT="$(cat "$out")"
    FM_STDERR="$(cat "$err")"
    FM_OUT="$FM_STDOUT"
    [[ -n "$FM_STDERR" ]] && FM_OUT="${FM_OUT:+$FM_OUT$'\n'}$FM_STDERR"
    rm -f "$out" "$err"
    printf '%s\n' "$FM_OUT" >>"$CURRENT_LOG"
}

fmx() {
    log "  $(c_dim "\$ fmx $*")"
    _fmx_capture "$FM_BIN" --non-interactive "$@"
    return 0
}

# Same, with a timeout, for commands that can block on a prompt that should not exist.
fmx_t() {
    local secs="$1"
    shift
    log "  $(c_dim "\$ timeout ${secs}s fmx $*")"
    _fmx_capture timeout "$secs" "$FM_BIN" --non-interactive "$@"
    [[ $FM_RC -eq 124 ]] && fail "fmx $* blocked for ${secs}s (a prompt that should not exist?)"
    return 0
}

# fmx_answer <reply> <args...> -- run fmx INTERACTIVELY and type <reply> at its prompt.
# A pty is required, not a pipe: fmx treats a non-tty (and CI) as non-interactive and refuses
# a prompt instead of asking, so piping an answer would measure the refusal, not the answer.
# `--non-interactive` is deliberately NOT passed here.
fmx_answer() {
    local reply="$1"
    shift
    log "  $(c_dim "\$ fmx $* <<< '$reply'")"
    _fmx_capture python3 -c '
import os, pty, re, select, sys, time

# fmx asks in three shapes and none is a plain "[y/N]?": a confirm, a typed-name confirmation
# ("Type the bench name to confirm deletion"), and a questionary SELECT already sitting on "no".
PROMPT = re.compile(rb"\[y/N\]|\[Y/n\]|Type the bench name|\xe2\x9d\xaf|Do you want to", re.I)

# A select menu takes over the terminal AFTER printing its question, so an answer typed on
# first sight is swallowed. Retry while the child is silent -- which pty.spawn cannot do,
# since its callback only fires when output arrives.
RETRY, DEADLINE = 1.5, 120.0

# Carriage return, not newline: the select menu runs the terminal in raw mode, where Enter
# is \r and a \n is ignored outright. In canonical mode ICRNL translates it, so \r serves both.
reply = sys.argv[1].encode() + b"\r"
pid, fd = pty.fork()
if pid == 0:
    os.execvp(sys.argv[2], sys.argv[2:])

seen, last, start = False, 0.0, time.monotonic()
while True:
    if time.monotonic() - start > DEADLINE:
        os.kill(pid, 9)
        sys.stderr.write("fmx_answer: timed out, prompt never accepted the answer\n")
        sys.exit(97)
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        os.write(1, data)
        if PROMPT.search(data):
            seen = True
    if seen and time.monotonic() - last > RETRY:
        try:
            os.write(fd, reply)
        except OSError:
            break
        last = time.monotonic()

rc = os.waitpid(pid, 0)[1]
if not seen:
    sys.stderr.write("fmx_answer: no prompt appeared, nothing was typed\n")
    sys.exit(97)
sys.exit(os.waitstatus_to_exitcode(rc) or 0)
' "$reply" "$FM_BIN" "$@"
    [[ $FM_RC -eq 97 ]] && fail "fmx $* never accepted an answer at its prompt"
    return 0
}

expect_rc() {
    local want="$1" what="${2:-last command}"
    [[ $FM_RC -eq $want ]] || fail "$what: exit $FM_RC, wanted $want"
}

expect_out() {
    local pattern="$1"
    grep -Eq -- "$pattern" <<<"$FM_OUT" || fail "output does not match /$pattern/"
}

expect_not_out() {
    local pattern="$1"
    grep -Eq -- "$pattern" <<<"$FM_OUT" && fail "output unexpectedly matches /$pattern/"
    return 0
}

# jq is not installable on every host this must run on (the throwaway box has no passwordless
# sudo); python3 is already there, because fmx runs on it.
# json_get <dotted.path>  -- reads the document on stdin; `.` descends dicts, an integer
# indexes a list. Prints `<missing>` for a path that is not there, never an error.
json_get() {
    python3 -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except Exception:
    print("<unparseable>")
    sys.exit(0)
for key in sys.argv[1].split("."):
    if not key:
        continue
    if key.isdigit() and isinstance(doc, list) and int(key) < len(doc):
        doc = doc[int(key)]
    elif isinstance(doc, dict) and key in doc:
        doc = doc[key]
    else:
        print("<missing>")
        sys.exit(0)
if isinstance(doc, bool):
    print("true" if doc else "false")
elif isinstance(doc, (dict, list)):
    print(json.dumps(doc))
else:
    print(doc)
' "$1" 2>/dev/null
}

json_valid() { python3 -c 'import json,sys; json.load(sys.stdin)' >/dev/null 2>&1; }

expect_json() {
    json_valid <<<"$FM_STDOUT" || fail "stdout is not one parseable JSON document"
}

expect_jv() {
    local path="$1" want="$2" got
    got="$(json_get "$path" <<<"$FM_STDOUT")"
    [[ "$got" == "$want" ]] || fail "$path: got '$got', wanted '$want'"
}

# Every --json answer is the envelope {v, ok, result, error, subject, path, next}. `expect_jv`
# reads the envelope; these two read the PAYLOAD, which is what a case almost always wants.
json_res() { json_get "result${1:+.$1}" <<<"$FM_STDOUT"; }

expect_res() {
    local path="$1" want="$2" got
    got="$(json_res "$path")"
    [[ "$got" == "$want" ]] || fail "result.$path: got '$got', wanted '$want'"
}

expect_file() {
    [[ -f "$1" ]] || fail "$1 is not a regular file"
}

expect_dir() {
    [[ -d "$1" ]] || fail "$1 is not a directory"
}

expect_absent() {
    [[ -e "$1" ]] && fail "$1 still exists"
    return 0
}

# expect_http <host-header> <expected-code> [path]
expect_http() {
    local host="$1" want="$2" path="${3:-/}" code
    code="$(_http_code "$host" "$path")"
    [[ "$code" == "$want" ]] || fail "http://$host$path returned $code, wanted $want"
}

_http_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Host: $1" "http://127.0.0.1${2:-/}"
}

# expect_http_until <host> <code> [path] [deadline-seconds]
# nginx reload is asynchronous and docker-gen's re-render is debounced, so a single request
# fired the instant fmx says "reloaded" can still be answered by the old workers.
expect_http_until() {
    local host="$1" want="$2" path="${3:-/}" deadline="${4:-30}" code="" waited=0
    while ((waited < deadline)); do
        code="$(_http_code "$host" "$path")"
        [[ "$code" == "$want" ]] && return 0
        sleep 2
        waited=$((waited + 2))
    done
    fail "http://$host$path was $code after ${deadline}s, wanted $want"
}

# expect_served_by <host-header> <bench> <site>
# "Something answered 200" is NOT "this site answered". A bench whose second hostname is
# served by its FIRST site returns 200 on every reachability probe while handing out another
# site's data; that defect sat undetected behind `expect_http` until a login refused the
# password it had just been given. This drops a marker into the site's own public files and
# reads it back through the proxy, so the answer names the site that produced it.
expect_served_by() {
    local host="$1" bench="$2" site="$3"
    local root="${FRAPPE_MANAGER_HOME:-$HOME/frappe}/sites/$bench/workspace/frappe-bench/sites/$site"
    local marker="$root/public/files/fm-e2e-whoami.txt" body
    mkdir -p "$(dirname "$marker")" 2>/dev/null
    printf '%s' "$site" >"$marker" 2>/dev/null || {
        fail "could not write the site marker at $marker"
        return
    }
    body="$(curl -s --max-time 20 -H "Host: $host" "http://127.0.0.1/files/fm-e2e-whoami.txt")"
    [[ "$body" == "$site" ]] || fail "http://$host is served by '$body', not '$site'"
    rm -f "$marker"
}

expect_container_running() {
    local name="$1"
    [[ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" == "true" ]] ||
        fail "container $name is not running"
}

# Benches registered here are deleted when the case ends, pass or fail, so one broken case
# does not poison every later one.
# The ledger survives a killed run, which CASE_CLEANUP does not: `lane.sh release` reads it,
# so a bench whose name carries no lane prefix is still deleted with the lane that made it.
cleanup_bench() {
    CASE_CLEANUP+=("$1")
    [[ -n "${E2E_RUN_DIR:-}" ]] && printf '%s\n' "$1" >>"$E2E_RUN_DIR/benches"
}

_run_cleanup() {
    local b root
    root="${FRAPPE_MANAGER_HOME:-$HOME/frappe}/sites"
    for b in "${CASE_CLEANUP[@]}"; do
        # A case registers its bench BEFORE the create can fail, so a missing directory means
        # there is nothing to remove -- not a leak, and reporting one trains the reader to
        # ignore the word.
        [[ -d "$root/$b" ]] || continue
        log "  $(c_dim "cleanup: fmx delete $b")"
        # Without --all-sites a bench serving more than one site refuses, and survives the
        # case that made it: on a 3.7 GB host that is what breaks every later case.
        if ! "$FM_BIN" --non-interactive delete "$b" --yes --all-sites --delete-fm-managed-db \
            >>"$CURRENT_LOG" 2>&1; then
            log "  $(c_red 'LEAK') cleanup could not delete $b -- later cases may fail"
        fi
    done
    CASE_CLEANUP=()
    # A bake leaves its build cache behind, and that cache is what actually fills the disk:
    # the kept fixture images are a few GB, the cache is tens. Dangling layers only -- the
    # tagged fixtures are deliberately kept so the next run does not re-bake.
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -f >/dev/null 2>&1 || true
}

# A full disk does not fail one case, it fails every case after it, and the report then reads
# like fmx regressed. Measured twice: a batch filled 75 GB and every verdict after that point
# was junk. The floor is 25 GB because ONE image case can consume 20 GB on its own -- a 10 GB
# floor passed its check and then filled the disk inside the very case it had just cleared.
E2E_MIN_FREE_GB="${E2E_MIN_FREE_GB:-25}"

free_gb() { df -BG --output=avail / | tail -1 | tr -dc '0-9'; }

skip_case() {
    CASE_SKIP="$1"
    log "skipping: $1"
}

# setup_error <reason> -- marks the row ERROR instead of FAIL: fixture scaffolding (an OLD
# release this harness only runs to get a pre-upgrade bench on disk, never the subject of any
# case) broke before the case reached what it actually tests. Call sites MUST `return 1`
# themselves right after, same as `fail`/`skip_case` -- this only sets the verdict, it does not
# stop the case, and a later real assertion firing would wrongly promote the row back to FAIL.
setup_error() {
    CASE_SETUP_ERROR="$1"
    log "  $(c_red ERROR) $1"
}

# report.tsv is a VIEW over history, not a second write. Rebuilding it from the slice this run
# appended (E2E_HIST_START marks where that begins) means a case's result can never show up in
# one file and not the other -- there is only one write to go wrong. The summary and exit code
# never read this file back (see run.sh); it exists for a human or CI artifact step to read.
rebuild_report() {
    tail -n "+$((E2E_HIST_START + 1))" "$E2E_HISTORY" 2>/dev/null |
        while IFS=$'\t' read -r _ rid status secs _; do
            printf '%s\t%s\t%s\t%s\n' "$rid" "$status" "$secs" "${CASE_REPORT_NOTE[$rid]:-${CASE_DESC[$rid]}}"
        done >"$E2E_REPORT" ||
        echo "WARNING: could not write $E2E_REPORT -- the run's own counts are unaffected (held in memory), but the artifact is stale or missing" >&2
}

# `just sync`'s rsync excludes .git (see justfile), so a synced checkout can never answer
# `git rev-parse` itself -- FM_GIT_REV lets the sync side (or an operator's .env, see
# .env.example) name the commit it pushed, falling back to git only where a real .git exists.
commit_rev() {
    printf '%s' "${FM_GIT_REV:-$(cd "$HERE/../../.." 2>/dev/null && git rev-parse --short HEAD 2>/dev/null)}"
}

# The only write a case's result makes. A write failure here (full disk, read-only history)
# must stop the run rather than leave a result nowhere durable at all -- continuing past a
# failed append is exactly how a PASS reached history and never reached report.tsv before this
# function existed to make that the ONLY place a result is recorded.
append_history() {
    printf '%s\t%s\t%s\t%s\t%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" "$3" "$(commit_rev)" \
        >>"$E2E_HISTORY" ||
        { echo "FATAL: could not record $1's result in $E2E_HISTORY -- stopping rather than report a result the history can't confirm" >&2; exit 4; }
}

run_case() {
    local id="$1" start end secs status avail rc
    avail="$(free_gb)"
    if [[ -n "$avail" && "$avail" -lt "$E2E_MIN_FREE_GB" ]]; then
        printf '%s %sG free, floor is %sG. Stopping before %s rather than reporting junk.\n' \
            "$(c_red 'DISK')" "$avail" "$E2E_MIN_FREE_GB" "$id" >&2
        printf 'Reclaim with: ./scripts/e2e/matrix/run.sh --clean-images && docker image prune -af\n' >&2
        # Marked IN the artifact, not just the exit code: without this row report.tsv ends on
        # an unbroken run of green cases and a later reader cannot tell a cutoff from a clean
        # short run. The note lives in CASE_REPORT_NOTE and rides along when rebuild_report
        # turns history into report.tsv below.
        CASE_REPORT_NOTE[$id]="disk floor hit (${avail}G free, ${E2E_MIN_FREE_GB}G floor) before this case ran"
        append_history "$id" ABORT 0
        rebuild_report
        exit 3
    fi
    CURRENT_LOG="$E2E_RUN_DIR/logs/$id.log"
    CASE_FAILURES=0
    CASE_SKIP=""
    CASE_SETUP_ERROR=""
    CASE_CLEANUP=()
    mkdir -p "$(dirname "$CURRENT_LOG")"
    : >"$CURRENT_LOG"

    printf '%s %s %s\n' "$(c_yellow "▶ $id")" "${CASE_DESC[$id]}" "" >&2
    start=$(date +%s)
    "case_$id"
    rc=$?
    _run_cleanup
    # `fail` already counts itself; only count the function's own return when nothing was
    # recorded, i.e. a bare command left as the case's last statement failed silently.
    # Counting unconditionally double-counted every case whose own last assertion was the
    # failure: one `fail` call plus this, for a single logged FAIL line. A case that called
    # skip_case and returned 1 to stop is not that bug -- CASE_SKIP being set means the non-zero
    # return was the deliberate way to abort a skip, not a silently swallowed failure. Same for
    # setup_error: a fixture-setup `return 1` is the deliberate way THAT verdict stops the case.
    if [[ $rc -ne 0 && $CASE_FAILURES -eq 0 && -z "$CASE_SKIP" && -z "$CASE_SETUP_ERROR" ]]; then
        CASE_FAILURES=1
        log "  $(c_red FAIL) case_$id returned $rc with no assertion recorded"
    fi
    end=$(date +%s)
    secs=$((end - start))

    # A case that never ran is NOT a pass. Reporting one as PASS once told a whole M group
    # "18 passed, 0 failed" having tested nothing, which is the exact false green this harness
    # exists to prevent. Checked before ERROR and SKIP: a case that recorded a real failure and
    # only later errored/skipped must not have that erase it from the count. ERROR outranks
    # SKIP for the same reason FAIL outranks both -- it is evidence the case actually tried.
    if [[ $CASE_FAILURES -gt 0 ]]; then
        status=FAIL
        E2E_FAILED=$((E2E_FAILED + 1))
        E2E_FAILED_LIST+=("$id"$'\t'"${CASE_DESC[$id]}")
        printf '%s %s (%ss, %s failed assertions) -- %s\n' \
            "$(c_red '  FAIL')" "$id" "$secs" "$CASE_FAILURES" "$CURRENT_LOG" >&2
    elif [[ -n "$CASE_SETUP_ERROR" ]]; then
        status=ERROR
        E2E_ERRORED=$((E2E_ERRORED + 1))
        E2E_ERRORED_LIST+=("$id"$'\t'"${CASE_DESC[$id]}")
        printf '%s %s -- %s\n' "$(c_red '  ERROR')" "$id" "$CASE_SETUP_ERROR" >&2
    elif [[ -n "$CASE_SKIP" ]]; then
        status=SKIP
        E2E_SKIPPED=$((E2E_SKIPPED + 1))
        printf '%s %s -- %s\n' "$(c_dim '  SKIP')" "$id" "$CASE_SKIP" >&2
    else
        status=PASS
        E2E_PASSED=$((E2E_PASSED + 1))
        printf '%s %s (%ss)\n' "$(c_green '  PASS')" "$id" "$secs" >&2
    fi
    append_history "$id" "$status" "$secs"
    # The report is truncated at the start of every run, so without this nothing on the host
    # remembers what a case cost last week -- and a case that doubles in time is the cheapest
    # early sign that something now retries, waits, or rebuilds when it used to not.
    rebuild_report
}
