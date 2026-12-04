#!/usr/bin/env bash
# Group K -- what fmx writes to stdout, and what it exits with. Read-only: safe on a live host.

K_BENCH="${K_BENCH:-}"

# Every command that takes --json, as BENCH-less and BENCH-taking halves.
K_JSON_GLOBAL=("list" "services info" "services trusted-proxies status" "ssl ca status" "maintenance status")
K_JSON_BENCH=("info" "ssl list" "apps list" "domain list" "tools status" "telemetry status" "auth status")

_k_pick_bench() {
    [[ -n "$K_BENCH" ]] && return 0
    fmx list --json
    local bench
    bench="$(json_get 'result.0.name' <<<"$FM_STDOUT")"
    [[ -n "$bench" && "$bench" != "<missing>" ]] || return 1
    K_BENCH="$bench"
}

describe K1 "every --json command answers one parseable envelope"
case_K1() {
    local cmd
    for cmd in "${K_JSON_GLOBAL[@]}"; do
        # shellcheck disable=SC2086
        fmx $cmd --json
        expect_json
        expect_jv 'v' '1'
        expect_jv 'ok' 'true'
    done

    if ! _k_pick_bench; then
        log "  $(c_dim 'no bench on this host; per-bench --json commands skipped')"
        return 0
    fi
    for cmd in "${K_JSON_BENCH[@]}"; do
        # shellcheck disable=SC2086
        fmx $cmd "$K_BENCH" --json
        expect_json
        expect_jv 'ok' 'true'
    done

    # The envelope must also be the shape of a FAILURE, which is what a program most needs.
    fmx info definitely-not-a-bench --json
    expect_rc 2 "fmx info on a missing bench"
    expect_json
    expect_jv 'ok' 'false'
}

describe K2 "--events json is pure JSONL, every line levelled, sealed with an exit event"
case_K2() {
    fmx --events json list
    expect_rc 0 "fmx --events json list"

    local bad
    bad="$(grep -vcE '^\{' <<<"$FM_OUT")"
    [[ "$bad" -eq 0 ]] || fail "$bad non-JSON line(s) on the event stream"

    while IFS= read -r line; do
        json_valid <<<"$line" || fail "unparseable event line: ${line:0:80}"
        [[ "$(json_get 'level' <<<"$line")" != "<missing>" ]] || fail "event without a level: ${line:0:80}"
    done <<<"$FM_STDOUT"

    local last
    last="$(tail -1 <<<"$FM_STDOUT")"
    [[ "$(json_get 'event' <<<"$last")" == "run.finished" ]] ||
        fail "stream not sealed with run.finished, last was: ${last:0:80}"
    [[ "$(json_get 'code' <<<"$last")" != "<missing>" ]] ||
        fail "the sealing event carries no exit code"

    # Rich markup must never reach a parser.
    expect_not_out '\[/?(bold|fm\.[a-z]+)\]'

    # The path a program hits most: a command line fm refuses. Measured before this held, a
    # missing argument put 26 unparseable lines of 28 on this stream and never said what was
    # wrong, because the help page is rendered to stdout and nothing emitted an error event.
    fmx --events json services restart
    expect_rc 2 "fmx --events json with a missing argument"

    bad="$(grep -vcE '^\{' <<<"$FM_STDOUT")"
    [[ "$bad" -eq 0 ]] || fail "$bad non-JSON line(s) on the event stream of a usage error"

    local events
    events="$(while IFS= read -r line; do json_get 'event' <<<"$line"; done <<<"$FM_STDOUT")"
    grep -qx 'error' <<<"$events" || fail "a usage error emitted no error event"

    # A help page asked for ON PURPOSE is still printed -- just not onto the stream.
    fmx --events json list --help
    expect_rc 0 "fmx --events json list --help"
    bad="$(grep -vcE '^\{' <<<"$FM_STDOUT")"
    [[ "$bad" -eq 0 ]] || fail "$bad non-JSON line(s) on the event stream of a help page"
    grep -q 'Usage' <<<"$FM_STDERR" || fail "the help page reached neither stream"
}

describe K3 "0 for success, 1 for an operational failure, 2 for a wrong command line"
case_K3() {
    fmx list
    expect_rc 0 "fmx list"

    fmx --nosuchflag list
    expect_rc 2 "unknown flag"

    fmx --log-level nosuchlevel list
    expect_rc 2 "bad flag VALUE"

    fmx create
    expect_rc 2 "missing required argument"
    expect_out 'Missing argument'
    # A 228-line help page with no error line in it is not an answer.
    [[ "$(wc -l <<<"$FM_OUT")" -lt 40 ]] || fail "usage error printed $(wc -l <<<"$FM_OUT") lines"

    fmx info definitely-not-a-bench
    expect_rc 2 "unknown bench name"

    fmx --version
    expect_rc 0 "fmx --version"
}

describe K4 "--no-color strips ANSI; --progress and --log-level are honoured"
case_K4() {
    fmx --no-color list
    expect_rc 0 "fmx --no-color list"
    grep -q $'\033\[' <<<"$FM_OUT" && fail "--no-color still emitted ANSI escapes"

    fmx --progress none list
    expect_rc 0 "fmx --progress none"
    fmx --progress plain list
    expect_rc 0 "fmx --progress plain"

    local lvl
    for lvl in debug info warning error; do
        fmx --log-level "$lvl" list
        expect_rc 0 "fmx --log-level $lvl"
    done

    fmx -v -v list
    expect_rc 0 "fmx -v -v"

    # Escaped table-shaped text must survive as text, and must not leak its backslash.
    fmx create --help
    expect_rc 0 "fmx create --help"
    expect_not_out '\\\['
}

describe K5 "fmx compose passes its arguments through to docker compose"
case_K5() {
    if ! _k_pick_bench; then
        log "  $(c_dim 'no bench on this host; compose passthrough skipped')"
        return 0
    fi

    # `ps --services` alone lists only RUNNING containers; J4's `self stop` stops every bench
    # on the host and restarts none, so a bench picked here may be stopped. --all makes this
    # independent of what earlier cases left running.
    fmx compose "$K_BENCH" ps --services --all
    expect_rc 0 "compose ps"
    expect_out 'frappe'

    fmx compose "$K_BENCH" config --quiet
    expect_rc 0 "compose config"

    # A typo must never reach docker compose as a bench name.
    fmx compose definitely-not-a-bench ps
    expect_rc 2 "compose with an unknown bench"
}

describe K6 "fmx self upgrade never downgrades a build that is ahead of PyPI"
case_K6() {
    fmx --version
    expect_rc 0 "fmx --version"
    local before="$FM_OUT"

    fmx_t 60 self upgrade
    expect_rc 0 "self upgrade on a dev build"

    fmx --version
    [[ "$FM_OUT" == "$before" ]] || fail "version changed: '$before' -> '$FM_OUT'"
}

describe K7 "declining a confirmation exits non-zero, and changes nothing"
case_K7() {
    local bench=e2ek7
    fmx create "$bench" --environment dev
    expect_rc 0 "create $bench"
    cleanup_bench "$bench"

    # The whole matrix otherwise runs --non-interactive, so this is the only case that
    # answers a prompt at all. A decline must read as "the thing I typed did not happen".
    fmx_answer "n" delete "$bench"
    [[ $FM_RC -ne 0 ]] || fail "declining the delete exited 0"
    expect_dir "${FRAPPE_MANAGER_HOME:-$HOME/frappe}/sites/$bench"
    expect_http "${bench}.localhost" 200

    # A bare Enter is a decline too: every prompt defaults to No. Not prune -- a fresh bench
    # has nothing to prune, so it never asks and exits 0 by the rule for "nothing to do".
    fmx_answer "" reset "$bench"
    [[ $FM_RC -ne 0 ]] || fail "a bare Enter at the reset prompt exited 0"
    expect_http "${bench}.localhost" 200
}
