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

# A case's own bench(es) are fixed names (e2eb1, e2ec4missing, ...), not lane-prefixed, so
# two lanes running the SAME case at once collide on the host -- not in either lane's own
# bookkeeping. Same defaults lane.sh itself uses, so this lines up with whatever lane.sh
# actually created without the two files needing to agree on anything by hand.
LANE_ROOT="${LANE_ROOT:-$HOME/fm-lanes}"
LANE_RUN_BASE="${LANE_RUN_BASE:-$HOME/fm-e2e}"

# Reuses lane.sh's OWN build-slot flock (acquire_build_slot/release_build_slot/capped/
# build_slot_held) in THIS process, rather than a second lock -- sourced, not exec'd, so the
# fd it opens stays live across every fmx() call in a run, and a case backgrounding $FM_BIN
# directly can inherit it into the child. $HERE is run.sh's, set before it sources this file.
# Harmless to source here: lane.sh's own CLI dispatch and `set -e` only run when it is
# executed directly, never when sourced like this (see the guards at its head and foot).
source "$HERE/../lane.sh"

# E2E_FRESH=1 (the pre-release full run) skips every snapshot: each "start" case still asks
# snapshot_bench for its kind, but gets a plain `fmx create`, every time, like its own bench.
E2E_FRESH="${E2E_FRESH:-}"

# Everything below needs associative arrays, which arrived in bash 4. macOS ships 3.2 as
# /bin/bash, and under it this file printed three "declare: -A: invalid option" lines, died on
# an unbound variable, and the CI step still reported SUCCESS -- a harness that cannot run must
# never read as a harness that found nothing wrong.
if [[ -z "${BASH_VERSINFO[0]:-}" || "${BASH_VERSINFO[0]}" -lt 4 ]]; then
    echo "e2e harness needs bash 4 or newer for associative arrays; this is ${BASH_VERSION:-unknown}." >&2
    echo "On macOS run it under Homebrew's bash (brew install bash), not /bin/bash." >&2
    exit 2
fi

declare -a CASE_IDS=()
declare -A CASE_DESC=()
declare -a CASE_CLEANUP=()
# Per-id override for report.tsv's free-text column, used only by the disk-floor abort below --
# every ordinary case's row uses CASE_DESC instead.
declare -A CASE_REPORT_NOTE=()
# Final verdict per id (PASS/FAIL/ERROR/SKIP), keyed the same as CASE_DESC -- run.sh reads
# this to tell a case that was explicitly NAMED on the command line and skipped (tested
# nothing it was asked to) from one that skipped as part of a bare group run (routine).
declare -A CASE_STATUS=()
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
CASE_ASSERTIONS=0

c_red() { printf '\033[31m%s\033[0m' "$*"; }
c_green() { printf '\033[32m%s\033[0m' "$*"; }
c_yellow() { printf '\033[33m%s\033[0m' "$*"; }
c_dim() { printf '\033[2m%s\033[0m' "$*"; }

# describe <ID> <one-line description>
describe() {
    CASE_IDS+=("$1")
    CASE_DESC["$1"]="$2"
}

log() { printf '%(%H:%M:%S)T %s\n' -1 "$*" | tee -a "$CURRENT_LOG" >&2; }

# Listeners and containers while the case's own containers are still up. The job-level bundle
# runs after every case has torn itself down, so its `docker ps` came back empty on exactly the
# failure worth diagnosing, and no listener was recorded at all. Written to the case log too,
# which is what gets echoed into the job output, so the answer needs no artifact download.
_snapshot_at_failure() {
    [[ -n "${E2E_RUN_DIR:-}" ]] || return 0
    local name
    name="$(basename "${CURRENT_LOG:-case}" .log)"
    mkdir -p "$E2E_RUN_DIR/debug-bundle/at-failure"
    {
        echo "=== listeners and containers at first failure ==="
        (sudo ss -lntp 2>/dev/null || ss -lnt) 2>&1
        echo "=== docker ps -a ==="
        docker ps -a 2>&1
    } | tee -a "${CURRENT_LOG:-/dev/null}" \
        >"$E2E_RUN_DIR/debug-bundle/at-failure/$name.txt" 2>&1
}

_CASE_FIRST_FAIL=""
fail() {
    CASE_FAILURES=$((CASE_FAILURES + 1))
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ -n "$_CASE_FIRST_FAIL" ]] || _CASE_FIRST_FAIL="$*"
    log "  $(c_red FAIL) $*"
    # On the FIRST failure of a case, while its containers are still up: the job-level bundle
    # runs after every case has torn itself down, so its `docker ps` came back empty on exactly
    # the failure worth diagnosing. A create that cannot bind 80/443 fails every later case in
    # the slice, and nothing recorded who held the port.
    [[ "$CASE_FAILURES" -eq 1 ]] && _snapshot_at_failure
    return 1
}

# E2E_CI-only: what a human debugging a stuck case next door would ask for first -- the
# process tree, Docker's own view, who (if anyone) holds each lane.sh lock/lease file, and
# the tail of fmx's own log -- written before anything gets killed, so a hang explains itself
# instead of costing a second run just to reproduce it.
_hang_diag() {
    [[ -n "${E2E_CI:-}" ]] || return 0
    local label="$1" f
    log "  -- hang diagnostics ($label) --"
    log "  $(ps -ef --forest 2>&1)"
    log "  $(docker ps -a --format '{{.Names}}\t{{.Status}}' 2>&1)"
    for f in "${LANE_ROOT:-$HOME/fm-lanes}"/*.lock "${LANE_ROOT:-$HOME/fm-lanes}"/*.lease "${LANE_ROOT:-$HOME/fm-lanes}"/*.run.lock; do
        [[ -e "$f" ]] || continue
        log "  $f held by: $(fuser "$f" 2>&1)"
    done
    log "  fmx log (tail):"
    log "  $(tail -n 50 "${FRAPPE_MANAGER_HOME:-$HOME/frappe}/logs/fm.log" 2>&1)"
}

# E2E_CI-only: lane.sh snapshot save/restore shells out to tar/docker/fmx itself with no
# bound of its own -- a stuck step there (measured: a whole-bench zstd archive on a
# CPU-starved runner, or a restore's own `fmx start` retrying forever against a server that
# never answers) used to cost the full job timeout in silence. 20 minutes, killed outright
# past it, with the same diagnostics a human would reach for first.
_snap_cmd() {
    if [[ -z "${E2E_CI:-}" ]]; then
        "$@"
        return $?
    fi
    timeout --kill-after=30 "${E2E_SNAP_TIMEOUT:-1200}" "$@"
    local rc=$?
    [[ $rc -eq 124 ]] && _hang_diag "timed out: $*"
    return $rc
}

pass() { CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1)); log "  $(c_green ok) $*"; }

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
    # The operator wants to watch the GitHub job itself, not only the uploaded artifact --
    # chunked per command rather than byte-by-byte (a `tee` on a live process substitution
    # races its own read-back here), but every fmx call's own output reaches the console the
    # moment that call finishes, inside the case's own collapsible group.
    [[ -n "${E2E_CI:-}" && -n "$FM_OUT" ]] && printf '%s\n' "$FM_OUT"
}

# Mirrors lane.sh's own build_heavy, but narrower: an `update`/`restart` only rebuilds when
# given --python/--node/--recreate-python-env (update) or --recreate (restart), so only THOSE
# spellings take a slot -- every other restart, migrate, info, delete, etc. must not queue up
# behind somebody else's build.
_fmx_build_heavy() {
    local sub="${1:-}" a
    case "$sub" in
        create | switch | bake) return 0 ;;
        update | restart)
            shift
            for a in "$@"; do
                case "$a" in
                    --python | --node | --recreate | --recreate-python-env) return 0 ;;
                esac
            done
            return 1
            ;;
        *) return 1 ;;
    esac
}

# bg_slot_wait_ready <mark-file> [budget-seconds=900] -- for the handful of cases that
# background $FM_BIN directly (never through fmx()/fmx_t()) and take their OWN build slot
# inside that subshell, right before it execs into fmx (see s_restart_deploy.sh): blocks
# until the child's acquire_build_slot has actually succeeded and it has touched <mark-file>,
# so a slot contended by another lane's 5-10 minute bake is waited out HERE, not against the
# case's own "fmx did X within Ns" timeout -- that timeout is anchored to fmx actually
# running, and must not start counting down while fmx is still queued for a slot. Returns
# once the mark appears, or once budget-seconds pass with none at all, in which case the
# case's own downstream watcher will correctly report fmx as never having started.
bg_slot_wait_ready() {
    local mark="$1" budget="${2:-900}" start
    start=$(date +%s)
    while [[ ! -f "$mark" ]]; do
        (( $(date +%s) - start >= budget )) && return 1
        sleep 0.2
    done
    return 0
}

fmx() {
    log "  $(c_dim "\$ fmx $*")"
    if _fmx_build_heavy "$@"; then
        acquire_build_slot
        _fmx_capture "$FM_BIN" --non-interactive "$@"
        release_build_slot
    else
        _fmx_capture "$FM_BIN" --non-interactive "$@"
    fi
    return 0
}

# Same, with a timeout, for commands that can block on a prompt that should not exist.
fmx_t() {
    local secs="$1"
    shift
    log "  $(c_dim "\$ timeout ${secs}s fmx $*")"
    if _fmx_build_heavy "$@"; then
        acquire_build_slot
        _fmx_capture timeout "$secs" "$FM_BIN" --non-interactive "$@"
        release_build_slot
    else
        _fmx_capture timeout "$secs" "$FM_BIN" --non-interactive "$@"
    fi
    [[ $FM_RC -eq 124 ]] && fail "fmx $* blocked for ${secs}s (a prompt that should not exist?)"
    return 0
}

# fmx_answer <reply> <args...> -- run fmx INTERACTIVELY and type <reply> at its prompt.
# A pty is required, not a pipe: fmx treats a non-tty (and CI) as non-interactive and refuses
# a prompt instead of asking, so piping an answer would measure the refusal, not the answer.
# `--non-interactive` is deliberately NOT passed here.
# Every case that uses this today answers delete/reset prompts, never create/switch/bake/
# a rebuilding update or restart -- none of lane.sh's build_heavy spellings. It carries no
# acquire_build_slot of its own for that reason; a future caller that DOES prompt its way
# through a build-heavy subcommand must take one itself, the way fmx()/fmx_t() do.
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
    # running_in_ci() (frappe_manager/output_manager/base.py) treats ANY of these as "a CI
    # runner, never prompt" regardless of isatty() -- exactly the real pty this helper hands
    # it, which is why every fmx_answer call landed on the non-interactive refusal path
    # instead of the prompt it meant to answer. Safe to drop only here, in the forked child
    # about to exec fmx: the parent (this harness) keeps them for its own CI-mode logging.
    for v in ("CI", "CONTINUOUS_INTEGRATION", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "TEAMCITY_VERSION", "JENKINS_URL"):
        os.environ.pop(v, None)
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
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ $FM_RC -eq $want ]] || fail "$what: exit $FM_RC, wanted $want"
}

expect_out() {
    local pattern="$1"
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    grep -Eq -- "$pattern" <<<"$FM_OUT" || fail "output does not match /$pattern/"
}

expect_not_out() {
    local pattern="$1"
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    grep -Eq -- "$pattern" <<<"$FM_OUT" && fail "output unexpectedly matches /$pattern/"
    return 0
}

# expect_event <event> <substring>  -- the last `fmx --events json ...` call emitted that
# event carrying that text.
#
# The one thing asserting on sentences cannot see: WHICH channel a line went out on. A print
# wearing a warning emoji reads as a warning to a human and is not one to anything else, and
# that shape shipped in migration_orchestrator._ensure_global_services_running -- every text
# assertion in this matrix passed it. On the event stream the channel IS the event name
# (output_manager/sinks.py: warning -> "warning", error/display_error -> "error"), so one grep
# over the stream settles it.
#
# Reads one key: every event carries its message under `text` (sinks.py `_write`, pinned by
# tests/unit/output_manager/test_event_stream.py). This helper first shipped with a fallback to
# `error`, because the error event used to put its message only there -- that fallback was the
# evidence the stream was non-uniform, and it is gone now that it is not.
#
# Only sees runs driven with `--events json`, and the flag goes BEFORE the command
# (`fmx --events json migrate`, never `fmx migrate --events json`). A case asserting on plain
# text keeps the blind spot, so this belongs in the cases that are converted, not assumed.
expect_event() {
    local event="$1" needle="$2" line kind text
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        kind="$(json_get 'event' <<<"$line")"
        [[ "$kind" == "$event" ]] || continue
        text="$(json_get 'text' <<<"$line")"
        [[ "$text" == *"$needle"* ]] && return 0
    done <<<"$FM_STDOUT"
    fail "no '$event' event carrying \"$needle\" on the event stream"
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
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    json_valid <<<"$FM_STDOUT" || fail "stdout is not one parseable JSON document"
}

expect_jv() {
    local path="$1" want="$2" got
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    got="$(json_get "$path" <<<"$FM_STDOUT")"
    [[ "$got" == "$want" ]] || fail "$path: got '$got', wanted '$want'"
}

# Every --json answer is the envelope {v, ok, result, error, subject, path, next}. `expect_jv`
# reads the envelope; these two read the PAYLOAD, which is what a case almost always wants.
json_res() { json_get "result${1:+.$1}" <<<"$FM_STDOUT"; }

expect_res() {
    local path="$1" want="$2" got
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    got="$(json_res "$path")"
    [[ "$got" == "$want" ]] || fail "result.$path: got '$got', wanted '$want'"
}

expect_file() {
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ -f "$1" ]] || fail "$1 is not a regular file"
}

expect_dir() {
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ -d "$1" ]] || fail "$1 is not a directory"
}

expect_absent() {
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ -e "$1" ]] && fail "$1 still exists"
    return 0
}

# expect_http <host-header> <expected-code> [path]
expect_http() {
    local host="$1" want="$2" path="${3:-/}" code
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    code="$(_http_code "$host" "$path")"
    [[ "$code" == "$want" ]] || { [[ "$code" == "000" ]] && _diag_000 "$host"; fail "http://$host$path returned $code, wanted $want"; }
}

_http_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "Host: $1" "http://127.0.0.1${2:-/}"
}

# E2E_CI-only: a 000 means curl never got a response at all, which is a connectivity question
# (proxy down, port not published, the bench container itself unreachable) rather than
# anything the matrix's own assertions can narrow down further -- so when it is a fork runner
# investigating a fresh symptom, not a human at a terminal, dump exactly the facts a human
# would ask for next, into the same per-case log `fail` already writes to.
_diag_000() {
    [[ -n "${E2E_CI:-}" ]] || return 0
    local host="$1" net
    log "  -- 000 diagnostics for $host --"
    log "  $(docker ps --format '{{.Names}}\t{{.Status}}\t{{.Ports}}' 2>&1 | grep -E 'nginx-proxy|nginx|frappe|^NAMES' )"
    log "  HTTP:"
    log "  $(curl -sv -o /dev/null --max-time 5 -H "Host: $host" "http://127.0.0.1/" 2>&1 | tail -20)"
    # Same bench, same proxy, the OTHER listener: a bench with no ssl cert refuses the TLS
    # handshake outright (a different, earlier failure than a reset after the request), which
    # is itself the answer for a bench that never configured one -- the comparison that
    # matters is against a case that DID (ssl add --dev), read from ITS OWN diagnostic dump.
    log "  HTTPS (--insecure: the point is whether the TCP/TLS layer resets, not cert trust):"
    log "  $(curl -skv -o /dev/null --max-time 5 --resolve "$host:443:127.0.0.1" "https://$host/" 2>&1 | tail -20)"
    for net in fm-frontend-network fm-backend-network "fm__${host%%.*}__network"; do
        log "  $net mtu: $(docker network inspect "$net" --format '{{index .Options "com.docker.network.driver.mtu"}}{{if not .Options}}(daemon default){{end}}' 2>&1)"
    done
    log "  fm_nginx-proxy docker-gen log (tail):"
    log "  $(docker logs --tail 15 fm_nginx-proxy 2>&1)"
    log "  fm_nginx-proxy's own access.log (tail):"
    log "  $(docker exec fm_nginx-proxy tail -n 15 /var/log/nginx/access.log 2>&1)"
    log "  fm_nginx-proxy's own error.log (tail):"
    log "  $(docker exec fm_nginx-proxy tail -n 15 /var/log/nginx/error.log 2>&1)"
}

# expect_http_until <host> <code> [path] [deadline-seconds]
# nginx reload is asynchronous and docker-gen's re-render is debounced, so a single request
# fired the instant fmx says "reloaded" can still be answered by the old workers.
expect_http_until() {
    local host="$1" want="$2" path="${3:-/}" deadline="${4:-30}" code="" waited=0
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    while ((waited < deadline)); do
        code="$(_http_code "$host" "$path")"
        [[ "$code" == "$want" ]] && return 0
        sleep 2
        waited=$((waited + 2))
    done
    [[ "$code" == "000" ]] && _diag_000 "$host"
    fail "http://$host$path was $code after ${deadline}s, wanted $want"
}

# expect_site_dispatches <host> [deadline-seconds]
# A 200 on `/` proves the front door works: the proxy routed, the bench's nginx answered,
# gunicorn produced a page. What it cannot prove is WHOSE page -- a bench serving somebody
# else's site, or one that renders a cached shell it can no longer dispatch from, answers 200
# exactly the same. That distinction is the one a migration can break.
#
# `/api/method/ping` answers it in one request, by its BODY rather than its code: Frappe
# resolved a site from the Host header and dispatched a whitelisted method inside it, and the
# reply is "pong" -- a string neither a redirect nor an error page can produce. Measured on a
# live bench: 200 {"message":"pong"} with gunicorn up, curl's own 000 with it stopped.
#
# Use it ALONGSIDE the 200 on `/`, never instead: ping skips static assets and the redirect
# chain, which is most of what a visitor actually touches. Worth the extra request where a site
# is claimed to be serving after something rearranged it -- a migration, a switch -- not on
# every case that only wants a front door.
#
# A bench behind `fmx auth enable` prompts on every path unless exempted, so this asserts only
# that the body is reachable, and a 401 fails it with the hint rather than a bare mismatch.
expect_site_dispatches() {
    local host="$1" deadline="${2:-30}" body="" code="" waited=0
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    while ((waited < deadline)); do
        body="$(curl -s --max-time 20 -H "Host: $host" "http://127.0.0.1/api/method/ping" 2>/dev/null)"
        [[ "$body" == *'"pong"'* ]] && return 0
        sleep 2
        waited=$((waited + 2))
    done
    code="$(_http_code "$host" /api/method/ping)"
    [[ "$code" == "000" ]] && _diag_000 "$host"
    if [[ "$code" == "401" ]]; then
        fail "$host answered 401 on /api/method/ping -- basic auth is on; exempt that path or drop this assertion for this case"
    fi
    fail "$host did not dispatch /api/method/ping after ${deadline}s: HTTP $code, body: ${body:0:120}"
}

# Mirrors fmx's own CLI_BENCHES_DIRECTORY fallback (frappe_manager/__init__.py): a bench
# genuinely sits at either path depending on which side of `fmx services migrate` the caller
# runs on, so every helper that builds a bench path goes through this rather than guessing one.
_bench_root() {
    local home="${FRAPPE_MANAGER_HOME:-$HOME/frappe}" bench="$1"
    [[ -d "$home/benches/$bench" ]] && printf '%s/benches/%s' "$home" "$bench" || printf '%s/sites/%s' "$home" "$bench"
}

# expect_served_by <host-header> <bench> <site>
# "Something answered 200" is NOT "this site answered". A bench whose second hostname is
# served by its FIRST site returns 200 on every reachability probe while handing out another
# site's data; that defect sat undetected behind `expect_http` until a login refused the
# password it had just been given. This drops a marker into the site's own public files and
# reads it back through the proxy, so the answer names the site that produced it.
expect_served_by() {
    local host="$1" bench="$2" site="$3"
    local root="$(_bench_root "$bench")/workspace/frappe-bench/sites/$site"
    local marker="$root/public/files/fm-e2e-whoami.txt" body
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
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
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    [[ "$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null)" == "true" ]] ||
        fail "container $name is not running"
}

# _assert_host_healthy <bench...> -- the next unknown bug fails loudly without anyone writing
# a case for it: an HTTP 200 alone cannot distinguish a host that actually recovered from one
# serving stale config nginx would now refuse to reload. Read-only -- no fmx start/restart/
# recreate -- so a bench a case deliberately left stopped is simply never passed in here.
#
# 1. the shared proxy's config LOADS (`nginx -t`), named `nginx-proxy` post-1.0.0 and
#    `global-nginx-proxy` before it; a host with neither running is skipped, not failed --
#    this is a health check on an existing proxy, not a claim one must exist.
# 2. every vhost file the proxy serves carries AT MOST one `# fm:include BEGIN` marker --
#    two makes nginx refuse the WHOLE config, not just that one domain.
# 3. for each bench argument: its own nginx container's rendered config carries a `listen`
#    directive (it is actually configured to serve, not merely a running container), and
#    `fmx maintenance status --json` reports every domain off.
_assert_host_healthy() {
    local proxy name
    for name in nginx-proxy global-nginx-proxy; do
        if [[ "$(docker inspect -f '{{.State.Running}}' "fm_$name" 2>/dev/null)" == "true" ]]; then
            proxy="fm_$name"
            break
        fi
    done
    if [[ -z "${proxy:-}" ]]; then
        log "  $(c_dim "_assert_host_healthy: no proxy container running -- skipping")"
        return 0
    fi

    local nginx_t
    CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
    if ! nginx_t="$(docker exec "$proxy" nginx -t 2>&1)"; then
        fail "$proxy's own config does not load (nginx -t): $nginx_t"
    fi

    local vhostd="$HOME/frappe/services/nginx-proxy/vhostd" f count
    if [[ -d "$vhostd" ]]; then
        for f in "$vhostd"/*; do
            [[ -f "$f" ]] || continue
            CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
            count="$(grep -c '# fm:include BEGIN' "$f" 2>/dev/null)"
            [[ "${count:-0}" -le 1 ]] ||
                fail "$f carries $count '# fm:include BEGIN' markers -- nginx refuses the WHOLE proxy config with two"
        done
    fi

    local bench nginx_container nginx_t
    for bench in "$@"; do
        nginx_container="fm__${bench//./_}__nginx"
        # Only about a bench that is UP. A stopped bench is a normal state here -- M13 rolls one
        # back, M2/M4/M6 restore a fixture without starting it -- and demanding a listen
        # directive from a container nobody started failed five cases on two hosts for a fault
        # that was not there. What this catches is the shape that actually hurts: a bench whose
        # containers are running and whose nginx still serves nothing.
        if [[ "$(docker inspect -f '{{.State.Running}}' "$nginx_container" 2>/dev/null)" != "true" ]]; then
            continue
        fi
        CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
        # Nginx's own words, both streams: "renders no listen" was a guess at a config fault,
        # and the message has to carry whatever it really said to be worth acting on.
        nginx_t="$(docker exec "$nginx_container" nginx -T 2>&1)"
        grep -q 'listen' <<<"$nginx_t" ||
            fail "$bench's own nginx ($nginx_container) is running but renders no listen directive: $nginx_t"

        fmx maintenance status "$bench" --json
        expect_rc 0 "fmx maintenance status $bench --json"
        CASE_ASSERTIONS=$((CASE_ASSERTIONS + 1))
        # `result` is one row per domain; any row still on is a page nobody lowered.
        if grep -q '"maintenance": *true' <<<"$(json_res '')"; then
            fail "$bench is in maintenance (fmx maintenance status --json) despite a migration that claims it serves"
        fi
    done
}

# Benches registered here are deleted when the case ends, pass or fail, so one broken case
# does not poison every later one.
# The ledger survives a killed run, which CASE_CLEANUP does not: `lane.sh release` reads it,
# so a bench whose name carries no lane prefix is still deleted with the lane that made it.
cleanup_bench() {
    CASE_CLEANUP+=("$1")
    [[ -n "${E2E_RUN_DIR:-}" ]] && printf '%s\n' "$1" >>"$E2E_RUN_DIR/benches"
}

# The frappe-only fixture every image-bench case and the "image-dev"/"image-prod" snapshot
# kinds build from.
# Relocated here from e_deploy.sh (which first needed it) now that s_restart_deploy.sh,
# b_create.sh and snapshot_bench all reach for the same tag -- every case file is sourced
# into one process, so the names were already shared; only the definition's home moves.
# Kept on the daemon on purpose: a bake costs 5-10 minutes, so a later case or run is free.
# Baked standalone (--apps, no bench): a transient bench existed only to give the old
# `--source workspace` bake something to snapshot, and bought nothing over baking the same
# apps straight from GitHub -- that path (`fmx bake` with no bench) is already covered on its
# own by E2. frappe:version-16 matches STABLE_APP_BRANCH_MAPPING_LIST, the same ref `fmx
# create`'s own default-apps fallback pins to, so this is the exact app `fmx create ... bake
# --source workspace` used to produce; python/node are left undetected, same as that path, so
# the provisioner picks them off frappe's own pyproject.toml/package.json. Measured SLOWER
# on CI than the bench-sourced path it replaces (~7m vs ~5.5m: cloning and installing apps
# fresh costs more than snapshotting a workspace that already has them built), so the hang
# extension below stays.
EF_APP_IMAGE=""
EF_NGINX_IMAGE=""
_ef_ensure_baked_image() {
    [[ -n "$EF_APP_IMAGE" ]] && return 0
    local app_tag="localhost/fm-e2e-matrix/ebake:shared"
    local nginx_tag="${app_tag%:*}-nginx:${app_tag##*:}"
    local app_keeper="${app_tag%:*}:keeper"
    local nginx_keeper="${nginx_tag%:*}:keeper"

    if docker image inspect "$app_tag" >/dev/null 2>&1 && docker image inspect "$nginx_tag" >/dev/null 2>&1; then
        log "  $(c_dim "reusing cached fixture image $app_tag")"
        EF_APP_IMAGE="$app_tag"
        EF_NGINX_IMAGE="$nginx_tag"
        return 0
    fi

    # fmx's own release pruning (prune_releases, `switch --keep`, `prune --only releases`)
    # rmi's a release image once nothing else names it -- every image bench's release #1 IS
    # this tag, and a snap bench that dies at case end can be the only thing that was naming
    # it, so the tag can vanish mid-run on a busy host. `docker rmi` on a multi-tagged image
    # only drops the reference being removed, never the data, and a tagged image is immune to
    # `docker image prune` -- so a SECOND tag on the same image data survives every one of
    # those, and retagging it back once :shared is gone is seconds, not the 10-minute rebuild
    # the vanishing tag used to cost. Held under the same lock as the build below: a bare
    # `docker image inspect` miss and a `docker tag` are each atomic, but the pair is not, and
    # two lanes racing the retag is exactly as harmless as two lanes racing the build.
    mkdir -p "${LANE_ROOT:-$HOME/fm-lanes}"
    exec 9>"${LANE_ROOT:-$HOME/fm-lanes}/ebake.lock"
    flock 9

    if docker image inspect "$app_tag" >/dev/null 2>&1 && docker image inspect "$nginx_tag" >/dev/null 2>&1; then
        log "  $(c_dim "another lane built $app_tag while this one waited for the lock")"
        EF_APP_IMAGE="$app_tag"
        EF_NGINX_IMAGE="$nginx_tag"
        exec 9>&-
        return 0
    fi
    if docker image inspect "$app_keeper" >/dev/null 2>&1 && docker image inspect "$nginx_keeper" >/dev/null 2>&1; then
        log "  $(c_dim "$app_tag was pruned out from under us -- retagging from :keeper instead of rebaking")"
        docker tag "$app_keeper" "$app_tag"
        docker tag "$nginx_keeper" "$nginx_tag"
        EF_APP_IMAGE="$app_tag"
        EF_NGINX_IMAGE="$nginx_tag"
        exec 9>&-
        return 0
    fi

    _case_extend_hang 30
    fmx bake --apps frappe:version-16 --app-image "$app_tag"
    expect_rc 0 "bake the shared e2e image" || { exec 9>&-; return 1; }
    docker tag "$app_tag" "$app_keeper"
    docker tag "$nginx_tag" "$nginx_keeper"
    EF_APP_IMAGE="$app_tag"
    EF_NGINX_IMAGE="$nginx_tag"
    exec 9>&-
    return 0
}

# snapshot_bench <kind> -- sets SNAPSHOT_BENCH (and, for image-two-site, SNAPSHOT_SITE2) to a
# live bench of that kind and registers it for cleanup at case end, same as a case's own
# cleanup_bench would. Restores the kind's snapshot if the lane already holds one; otherwise
# creates one and saves it, so only the FIRST case needing a given kind in a run pays fmx
# create's (or bake's) cost. Kinds:
#   mount-dev / mount-prod           -- the original two (fmx's own mariadb, one site)
#   image-dev / image-prod           -- image runtime, dev and prod environment
#   mount-postgres                   -- mount runtime, fmx's own postgres
#   image-two-site                   -- image runtime, dev, a second site added before saving
#   image-ext-mariadb / mount-ext-postgres -- the external-DB fixtures (fm-e2e-ext/README)
# Returns 0 with SNAPSHOT_BENCH set, 1 on a real failure (already `fail`ed), or 2 when an
# external-DB kind's FM_E2E_EXT_* creds are not set -- that is a clean skip, not a failure;
# the caller must log it and `return 0` itself, same shape as b_create.sh's own skip cases:
#   snapshot_bench image-ext-mariadb; local rc=$?
#   (( rc == 2 )) && { _skip "..."; return 0; }
#   (( rc == 0 )) || return
SNAPSHOT_BENCH=""
SNAPSHOT_SITE2=""
snapshot_bench() {
    local kind="$1" name
    name="${LANE_PREFIX}snap-${kind}"
    SNAPSHOT_BENCH="$name"
    SNAPSHOT_SITE2=""
    local -a create_args
    case "$kind" in
        mount-dev) create_args=(--environment dev) ;;
        mount-prod) create_args=(--environment prod) ;;
        mount-postgres) create_args=(--db-type postgres) ;;
        image-dev)
            _ef_ensure_baked_image || return 1
            create_args=(--runtime image --app-image "$EF_APP_IMAGE" --environment dev)
            ;;
        image-prod)
            _ef_ensure_baked_image || return 1
            create_args=(--runtime image --app-image "$EF_APP_IMAGE" --environment prod)
            ;;
        image-two-site)
            _ef_ensure_baked_image || return 1
            create_args=(--runtime image --app-image "$EF_APP_IMAGE" --environment dev)
            ;;
        image-ext-mariadb)
            if ! _snap_ext_mariadb_ready; then
                log "  $(c_yellow skip:) FM_E2E_EXT_MARIADB_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
                return 2
            fi
            _ef_ensure_baked_image || return 1
            create_args=(--runtime image --app-image "$EF_APP_IMAGE" --environment dev
                --db-host "$FM_E2E_EXT_MARIADB_HOST" --db-port "${FM_E2E_EXT_MARIADB_PORT:-3306}" --db-name "$name"
                --db-admin-user "$FM_E2E_EXT_MARIADB_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_MARIADB_ADMIN_PASSWORD")
            [[ -n "${FM_E2E_EXT_MARIADB_CA:-}" ]] &&
                create_args+=(--db-ca "$FM_E2E_EXT_MARIADB_CA" --db-no-verify-hostname)
            ;;
        mount-ext-postgres)
            if ! _snap_ext_postgres_ready; then
                skip_case "FM_E2E_EXT_POSTGRES_HOST/_ADMIN_USER/_ADMIN_PASSWORD not set"
                return 2
            fi
            create_args=(--db-type postgres
                --db-host "$FM_E2E_EXT_POSTGRES_HOST" --db-port "${FM_E2E_EXT_POSTGRES_PORT:-5432}" --db-name "$name"
                --db-admin-user "$FM_E2E_EXT_POSTGRES_ADMIN_USER" --db-admin-password "$FM_E2E_EXT_POSTGRES_ADMIN_PASSWORD")
            ;;
        *) fail "snapshot_bench: unknown kind '$kind'"; return 1 ;;
    esac

    if [[ -n "$E2E_FRESH" ]]; then
        fmx create "$name" "${create_args[@]}"
        expect_rc 0 "create $kind bench (E2E_FRESH)" || return 1
        cleanup_bench "$name"
        [[ "$kind" == image-two-site ]] && { _snapshot_add_second_site "$name" || return 1; }
        return 0
    fi

    cleanup_bench "$name"
    _snap_cmd "$HERE/../lane.sh" snapshot restore "$kind" "$name" >>"$CURRENT_LOG" 2>&1
    local rc=$?
    if [[ $rc -eq 0 ]]; then
        log "  $(c_dim "restored $kind from its snapshot onto $name")"
        [[ "$kind" == image-two-site ]] && SNAPSHOT_SITE2="second.${name}.e2e"
        return 0
    elif [[ $rc -ne 2 ]]; then
        fail "restoring the $kind snapshot onto $name failed (exit $rc) -- see $CURRENT_LOG"
        return 1
    fi

    log "  $(c_dim "no $kind snapshot yet -- creating $name")"
    _case_extend_hang 20
    fmx create "$name" "${create_args[@]}"
    expect_rc 0 "create $kind bench (first use, to snapshot)" || return 1
    if [[ "$kind" == image-two-site ]]; then
        _snapshot_add_second_site "$name" || return 1
    fi
    if [[ -n "${E2E_CI:-}" && "${SNAPSHOT_KIND_USES[$kind]:-99}" -le 1 ]]; then
        log "  $(c_dim "only one case in this run uses '$kind' -- skipping the snapshot save (saving only pays when a later case restores it)")"
        return 0
    fi
    if ! _snap_cmd "$HERE/../lane.sh" snapshot save "$kind" "$name" >>"$CURRENT_LOG" 2>&1; then
        fail "could not save the $kind snapshot after creating $name -- see $CURRENT_LOG"
        return 1
    fi
}

# image-two-site's second site, added once before the FIRST save so every later restore
# already carries it -- same BENCH/SITE address a_install.sh's own two-site cases use.
_snapshot_add_second_site() {
    local bench="$1"
    SNAPSHOT_SITE2="second.${bench}.e2e"
    fmx create "$bench/$SNAPSHOT_SITE2"
    expect_rc 0 "add a second site to the image-two-site bench $bench"
}

# E2E_CI-only, called only for a case that has already recorded a failure: the job-level
# debug-bundle step (e2e-matrix.yml) collects every bench's own logs/config and every
# container's `docker logs` once, at the end of the whole job -- after every case's own
# cleanup, pass or fail, has already deleted its bench and removed its containers, so a
# FAILING case's own evidence is gone before that step ever runs (measured: S1's hung
# worker-pickup loop left nothing for it to find). Writes into the EXACT same paths that step
# uses, so it simply finds this already there for a case that needed it, and finds nothing for
# one that did not.
_capture_bench_debug() {
    [[ -n "${E2E_CI:-}" ]] || return 0
    local bench="$1" root="$(_bench_root "$bench")"
    local run_dir="${E2E_RUN_DIR:-$HOME/fm-e2e}"
    local dest="$run_dir/debug-bundle/benches/$bench" f c
    mkdir -p "$dest/logs" "$dest/config" "$run_dir/debug-bundle/docker/logs"
    cp "$root/bench_config.toml" "$dest/" 2>/dev/null
    cp "$root"/docker-compose*.yml "$dest/" 2>/dev/null
    for f in "$root"/workspace/frappe-bench/logs/*; do
        [[ -f "$f" ]] || continue
        tail -n 5000 "$f" >"$dest/logs/$(basename "$f")" 2>/dev/null
    done
    for f in "$root"/workspace/frappe-bench/config/*.conf; do
        [[ -f "$f" ]] || continue
        cp "$f" "$dest/config/" 2>/dev/null
    done
    for c in $(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E "^fm__${bench}__"); do
        docker logs --timestamps "$c" 2>&1 | tail -n 5000 >"$run_dir/debug-bundle/docker/logs/$c.log"
        docker exec "$c" supervisorctl status >"$dest/supervisorctl-$c.txt" 2>&1
    done
}

_run_cleanup() {
    local b root
    for b in "${CASE_CLEANUP[@]}"; do
        root="$(_bench_root "$b")"
        # A case registers its bench BEFORE the create can fail, so a missing directory means
        # there is nothing to remove -- not a leak, and reporting one trains the reader to
        # ignore the word.
        [[ -d "$root" ]] || continue
        [[ $CASE_FAILURES -gt 0 ]] && _capture_bench_debug "$b"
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

# A bench "e2eb1" matching case B1 must NOT also match "e2eb10" (case B10's own bench) --
# the suffix after a case's fixed prefix is always alphabetic (missing, notapp, pg, a, b,
# nocleanup...), never another digit, so requiring that keeps B1 from catching B10's bench.
# `benches` is append-only (cleanup_bench never truncates it, so a lane's own history of
# every name it ever touched stays in the file after that bench is long gone) -- without the
# directory check below, one lane running B18 once would block every OTHER lane from ever
# running B18 again for the rest of that lane's lease, even seconds after cleanup deleted it
# (measured: e2eb18a/b gone from disk, still "colliding" an hour later).
# Prints "<other-lane> <bench>" and returns 0 on a real collision, 1 otherwise.
_case_bench_collision() {
    local id="$1" pat="e2e${id,,}" lease n other_run b
    shopt -s nullglob
    for lease in "$LANE_ROOT"/*.lease; do
        n="$(basename "$lease" .lease)"
        [[ -z "${LANE:-}" || "$n" != "$LANE" ]] || continue
        other_run="${LANE_RUN_BASE}-l${n}"
        [[ -r "$other_run/benches" ]] || continue
        while IFS= read -r b; do
            [[ "$b" =~ ^${pat}([^0-9].*)?$ ]] || continue
            [[ -d "$(_bench_root "$b")" ]] || continue
            printf '%s %s\n' "$n" "$b"
            return 0
        done <"$other_run/benches"
    done
    return 1
}

# CI_REQUIRED_CASES -- ids whose external fixture (a real external MariaDB/Postgres, or
# FM_E2E_DESTRUCTIVE) is ALWAYS configured on the GitHub-hosted CI runner (e2e-matrix.yml
# sets it for every slice these ids live in), so a SKIP of one of these on CI is never the
# ordinary "no server configured" shrug -- it is the runner's own setup broken, and must fail
# the job the same as a real assertion failure. Off CI (a human's own host, which may genuinely
# lack an external server) the SKIP stays a SKIP. Checked purely by id, not by whether the id
# was named explicitly or picked up by a bare group letter -- unlike SKIP_BY_DESIGN below, a
# required case must fail either way.
declare -A CI_REQUIRED_CASES=(
    [B4]=1 [B5]=1 [B6]=1 [B7]=1 [B9]=1
    [X1]=1 [X7]=1 [Z1]=1 [Y1]=1 [Y6]=1 [V3]=1 [V12]=1
    [M2]=1 [M4]=1 [M6]=1 [M16]=1 [M17]=1
)

# SKIP_BY_DESIGN -- ids whose SKIP is a known, permanent shape of this matrix, never a
# regression: no credential/fixture this fork can supply will ever make them run. Consumed
# two ways: the e2e-matrix.yml summary job lists these by name with their reason instead
# of burying them in an undifferentiated SKIP count, and run.sh's explicit-skip rule (an id
# NAMED on the command line that SKIPs normally fails that run) exempts exactly these ids, so
# a proof run naming e.g. "G6" is not failed by the very skip it expects. The summary lists an
# id only when its row really is SKIP; a case that skips only PART of itself calls partial_skip.
declare -A SKIP_BY_DESIGN=(
    [A1]="FM_E2E_DESTRUCTIVE is not 1 -- A1 would wipe this host's fmx install"
    [J5]="FM_E2E_DESTRUCTIVE is not 1 -- J5 would tear this host's fmx install apart tier by tier"
    [A2]="host already has an fmx install; A2 needs a bare host"
    [A3]="host already has an fmx install; A3 needs a bare host"
    [A4]="host already has an fmx install; A4 needs a bare host"
    [G6]="FM_E2E_CF_TOKEN / FM_E2E_CF_DOMAIN not set -- dns01 issuance needs a real Cloudflare zone this fork has no credential for"
    [M8]="fmx's home is not the small filesystem this case needs; only disk_tier_host.sh's loopback mount builds it"
    [M9]="fmx's home is not the small filesystem this case needs; only disk_tier_host.sh's loopback mount builds it"
    [U5]="frappe's pinned pyproject.toml declares no [tool.bench.dev-dependencies]; nothing to sync-test"
)

skip_case() {
    CASE_SKIP="$1"
    log "skipping: $1"
}

# partial_skip <reason> -- the case still runs and reports PASS, but one half of it could not run
# here. The CI summary lists it from this exact marker in the case's own log, so it appears only
# when the half really was skipped.
partial_skip() {
    log "PARTIAL-SKIP: $1"
}

# setup_error <reason> -- marks the row ERROR instead of FAIL: fixture scaffolding (an OLD
# release this harness only runs to get a pre-upgrade bench on disk, never the subject of any
# case) broke before the case reached what it actually tests. Call sites MUST `return 1`
# themselves right after, same as `fail`/`skip_case` -- this only sets the verdict, it does not
# stop the case, and a later real assertion firing would wrongly promote the row back to FAIL.
setup_error() {
    CASE_SETUP_ERROR="$1"
    log "  $(c_red ERROR) $1"
    # A fixture that cannot stand up is the OTHER way a case dies, and the one that keeps
    # happening: an old fmx refusing to create because docker would not bind a port. It never
    # calls `fail`, so without this the snapshot that names the listener is never taken on
    # exactly the failures that need it.
    _snapshot_at_failure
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

# E2E_CI-only: run_case's own hang guard (see _snap_cmd for the narrower one around
# lane.sh). _on_case_hang runs from a SIGALRM handler, so it reaches run_case's state through
# globals rather than a closure -- a bash trap cannot see a calling function's locals. Goes
# through append_history/rebuild_report like every other verdict, so a hung case still gets
# history's commit column and never writes report.tsv directly.
_CASE_HANG_ID=""
_CASE_HANG_START=0
_on_case_hang() {
    _hang_diag "case $_CASE_HANG_ID"
    log "  $(c_red FAIL) $_CASE_HANG_ID hung past its own deadline -- recording and moving on"
    CASE_FAILURES=$((CASE_FAILURES + 1))
    [[ -n "$_CASE_FIRST_FAIL" ]] || _CASE_FIRST_FAIL="hung past its own deadline, killed"
    # `return` only unwinds the ONE function that was running when the signal landed -- the
    # common case so far (S11's snapshot_bench, S1's own while loop) is case_$id's own top
    # level, where this returns straight back to run_case's "case_$id"; rc=$? below. A hang
    # buried inside a nested helper instead unwinds only that far, and case_$id's remaining
    # statements keep running from there; CASE_FAILURES is already non-zero by then, so the
    # case still reports FAIL regardless of how it eventually returns. No second alarm is
    # armed, so a second hang in that remainder blocks for real -- accepted, not chased here.
    return 1
}

# A one-shot `sleep Nm` cannot tell a hang from a case legitimately paying a one-time cost
# (measured: S6 building the shared ebake fixture from scratch -- Python/Node deps, an asset
# build, a bake -- killed mid-progress at 1414s against a flat 20m). The deadline is a
# timestamp instead, so the known-slow one-time builders below can push it out before they
# start; a watcher polls it rather than sleeping once, so extending it after the watcher is
# already running takes effect immediately.
#
# The watcher runs via `&`, i.e. in a forked subshell: anything _case_extend_hang does to a
# plain variable after that fork is invisible to it (bash gives the child its own copy of the
# parent's variables at fork time, not a shared one). W2 measured this the hard way (190.log):
# three _case_extend_hang calls that should have pushed the deadline to 1702s did nothing to
# the already-running watcher, which killed the case at the original flat 20m. The deadline
# therefore also lives in a small file both sides touch -- the watcher rereads it every poll
# instead of trusting a copy it took once at fork time.
_CASE_HANG_DEADLINE=0
_CASE_HANG_FILE=""
_case_arm_hang() {
    _CASE_HANG_DEADLINE=$(( $(date +%s) + ${CASE_HANG_MIN:-20} * 60 ))
    _CASE_HANG_FILE="$(mktemp)"
    printf '%s\n' "$_CASE_HANG_DEADLINE" >"$_CASE_HANG_FILE"
}
# Pushes the deadline at least <min> minutes past NOW -- never backwards, so a slow builder
# started with plenty of the normal budget left does not shorten what remains.
_case_extend_hang() {
    [[ -n "${E2E_CI:-}" ]] || return 0
    local want=$(( $(date +%s) + "${1:-30}" * 60 ))
    (( want > _CASE_HANG_DEADLINE )) && _CASE_HANG_DEADLINE=$want
    [[ -n "$_CASE_HANG_FILE" ]] && printf '%s\n' "$_CASE_HANG_DEADLINE" >"$_CASE_HANG_FILE"
}
_case_hang_watcher() {
    local pid="$1" file="$2" deadline
    while :; do
        sleep 10
        deadline="$(<"$file")"
        (( $(date +%s) >= deadline )) && { kill -ALRM "$pid" 2>/dev/null; return; }
    done
}

run_case() {
    local id="$1" start end secs status avail collision other_lane other_bench rc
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
    if collision="$(_case_bench_collision "$id")"; then
        read -r other_lane other_bench <<<"$collision"
        printf '%s %s -- lane %s already has %s. Skipping to avoid a same-name collision.\n' \
            "$(c_yellow "  SKIP $id")" "${CASE_DESC[$id]}" "$other_lane" "$other_bench" >&2
        [[ -n "${E2E_CI:-}" ]] && printf 'SKIP %s 0s -- collides with lane %s\n' "$id" "$other_lane"
        printf '%s\tSKIP\t0\town bench %s collides with lane %s\n' "$id" "$other_bench" "$other_lane" >>"$E2E_REPORT"
        return
    fi
    CURRENT_LOG="$E2E_RUN_DIR/logs/$id.log"
    CASE_FAILURES=0
    CASE_ASSERTIONS=0
    CASE_SKIP=""
    CASE_SETUP_ERROR=""
    CASE_CLEANUP=()
    _CASE_FIRST_FAIL=""
    mkdir -p "$(dirname "$CURRENT_LOG")"
    : >"$CURRENT_LOG"

    printf '%s %s %s\n' "$(c_yellow "▶ $id")" "${CASE_DESC[$id]}" "" >&2
    # The operator watches the job itself, not only the uploaded artifact: a collapsible
    # group per case (raw docker/build output inside is fine -- no host names exist on a
    # throwaway runner), one summary line after every group whether it collapses or not, and
    # an annotation on FAIL so it shows on the run's own page, not just inside a log.
    [[ -n "${E2E_CI:-}" ]] && printf '::group::%s %s\n' "$id" "${CASE_DESC[$id]}"
    start=$(date +%s)
    if [[ -n "${E2E_CI:-}" ]]; then
        _CASE_HANG_ID="$id"
        _CASE_HANG_START="$start"
        _case_arm_hang
        _case_hang_watcher $$ "$_CASE_HANG_FILE" &
        local alarm_pid=$!
        trap _on_case_hang ALRM
        "case_$id"
        rc=$?
        trap - ALRM
        kill "$alarm_pid" 2>/dev/null
        wait "$alarm_pid" 2>/dev/null
        rm -f "$_CASE_HANG_FILE"
    else
        "case_$id"
        rc=$?
    fi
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
    elif [[ -n "${E2E_CI:-}" && $CASE_FAILURES -eq 0 && -z "$CASE_SKIP" && -z "$CASE_SETUP_ERROR" && $CASE_ASSERTIONS -eq 0 ]]; then
        # CI-only: a case that returned 0 having called NEITHER an expect_*/fail/pass NOR
        # skip_case/setup_error is the exact false green this rule exists to catch (a
        # `_b_skip`-style helper that only logs, or a bare `log "..."; return 0`) -- it looks
        # identical to a real PASS in every count except this one. Left as a plain SKIP off
        # CI (a human iterating on one case locally is not asking for the hard stop); call
        # skip_case instead of returning quietly to report the skip honestly.
        CASE_FAILURES=1
        log "  $(c_red FAIL) case_$id reported success but recorded zero assertions -- call skip_case if nothing applies here"
    fi
    end=$(date +%s)
    secs=$((end - start))
    [[ -n "${E2E_CI:-}" ]] && printf '::endgroup::\n'

    # A case that never ran is NOT a pass. Reporting one as PASS once told a whole M group
    # "18 passed, 0 failed" having tested nothing, which is the exact false green this harness
    # exists to prevent. Checked before ERROR and SKIP: a case that recorded a real failure and
    # only later errored/skipped must not have that erase it from the count. ERROR outranks
    # SKIP for the same reason FAIL outranks both -- it is evidence the case actually tried.
    if [[ $CASE_FAILURES -gt 0 ]]; then
        status=FAIL
        E2E_FAILED=$((E2E_FAILED + 1))
        E2E_FAILED_LIST+=("$id"$'\t'"${CASE_DESC[$id]}")
        # The log itself, into the job output, the moment the case fails. GitHub serves a job's
        # log only once the WHOLE run finishes, so one slow slice hid twenty settled ones and
        # reading why a case failed meant waiting for the run or downloading its artifact. Last
        # 200 lines: enough to carry the refusal and what led to it, outside the collapsed group
        # so it is visible without expanding anything.
        if [[ -n "${E2E_CI:-}" && -s "$CURRENT_LOG" ]]; then
            printf '::group::%s log (last 200 lines)\n' "$id"
            tail -n 200 "$CURRENT_LOG"
            printf '::endgroup::\n'
        fi
        printf '%s %s (%ss, %s failed assertions) -- %s\n' \
            "$(c_red '  FAIL')" "$id" "$secs" "$CASE_FAILURES" "$CURRENT_LOG" >&2
        if [[ -n "${E2E_CI:-}" ]]; then
            printf 'FAIL %s %ss (%s failed assertions)\n' "$id" "$secs" "$CASE_FAILURES"
            # title/message both go through GitHub's %25/%0D/%0A escaping; a fail() message
            # is normally one line, but nothing stops a future one from embedding a real
            # newline and silently truncating the annotation at the first one instead.
            local ann="${_CASE_FIRST_FAIL//%/%25}"
            ann="${ann//$'\r'/%0D}"
            ann="${ann//$'\n'/%0A}"
            printf '::error title=%s::%s\n' "$id" "$ann"
        fi
    elif [[ -n "$CASE_SETUP_ERROR" ]]; then
        status=ERROR
        E2E_ERRORED=$((E2E_ERRORED + 1))
        E2E_ERRORED_LIST+=("$id"$'\t'"${CASE_DESC[$id]}")
        printf '%s %s -- %s\n' "$(c_red '  ERROR')" "$id" "$CASE_SETUP_ERROR" >&2
        if [[ -n "${E2E_CI:-}" ]]; then
            printf 'ERROR %s %ss\n' "$id" "$secs"
            # Same reason the FAIL branch echoes its log: a fixture that could not stand up is
            # read from the job output, not from an artifact an hour later.
            if [[ -s "$CURRENT_LOG" ]]; then
                printf '::group::%s log (last 200 lines)\n' "$id"
                tail -n 200 "$CURRENT_LOG"
                printf '::endgroup::\n'
            fi
            # Same %25/%0D/%0A escaping as the FAIL annotation above: a setup_error message
            # is normally one line, but nothing stops a future one from embedding a real
            # newline and silently truncating the annotation at the first one instead.
            local ann="${CASE_SETUP_ERROR//%/%25}"
            ann="${ann//$'\r'/%0D}"
            ann="${ann//$'\n'/%0A}"
            printf '::warning title=%s::%s\n' "$id" "$ann"
        fi
    elif [[ -n "$CASE_SKIP" && -n "${E2E_CI:-}" && -n "${CI_REQUIRED_CASES[$id]:-}" ]]; then
        # See CI_REQUIRED_CASES's own comment for why this promotes to FAIL.
        status=FAIL
        E2E_FAILED=$((E2E_FAILED + 1))
        E2E_FAILED_LIST+=("$id"$'\t'"${CASE_DESC[$id]}")
        local ci_msg="$id is required on CI and skipped ($CASE_SKIP) -- its external fixture is always configured here, so this is misconfiguration, not an expected skip"
        printf '%s %s -- %s\n' "$(c_red '  FAIL')" "$id" "$ci_msg" >&2
        printf 'FAIL %s %ss (required on CI, skipped: %s)\n' "$id" "$secs" "$CASE_SKIP"
        local ann="${ci_msg//%/%25}"
        ann="${ann//$'\r'/%0D}"
        ann="${ann//$'\n'/%0A}"
        printf '::error title=%s::%s\n' "$id" "$ann"
    elif [[ -n "$CASE_SKIP" ]]; then
        status=SKIP
        E2E_SKIPPED=$((E2E_SKIPPED + 1))
        printf '%s %s -- %s\n' "$(c_dim '  SKIP')" "$id" "$CASE_SKIP" >&2
        [[ -n "${E2E_CI:-}" ]] && printf 'SKIP %s %ss: %s\n' "$id" "$secs" "$CASE_SKIP"
    else
        status=PASS
        E2E_PASSED=$((E2E_PASSED + 1))
        printf '%s %s (%ss)\n' "$(c_green '  PASS')" "$id" "$secs" >&2
        [[ -n "${E2E_CI:-}" ]] && printf 'PASS %s %ss\n' "$id" "$secs"
    fi
    CASE_STATUS[$id]="$status"
    append_history "$id" "$status" "$secs"
    # The report is truncated at the start of every run, so without this nothing on the host
    # remembers what a case cost last week -- and a case that doubles in time is the cheapest
    # early sign that something now retries, waits, or rebuilds when it used to not.
    rebuild_report
}
