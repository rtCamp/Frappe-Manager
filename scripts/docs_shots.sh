#!/usr/bin/env bash
# Re-capture the only screenshots the docs carry: Mailpit's inbox and Adminer's
# login cards, the two surfaces that are somebody else's UI rather than fmx's
# own text. Everything else fmx shows you is terminal output, which belongs in
# the docs as text: copyable, searchable, and checked by the output lint.
#
# Nothing ships that a command cannot regenerate -- the same rule `just
# readme-hero` follows. Run this against a bench with the tools on, after a
# release that changes either surface.
#
#   fmx create demo && fmx tools enable demo
#   just docs-shots http://demo.localhost
#
# A bench on a REMOTE test host is reached through a tunnel, because the proxy
# routes by Host: and *.localhost resolves to 127.0.0.1 on this machine:
#
#   ssh -N -L 8080:localhost:80 frappe@<host>
#   just docs-shots http://l1-demo.localhost:8080
#
# Mailpit must hold at least one message or the inbox shot teaches nothing:
#
#   fmx shell demo --bench-console <<'PY'
#   import frappe
#   frappe.sendmail(recipients=["demo@example.com"], subject="Admin tools demo message",
#                   message="Hello from fmx.", now=True)
#   PY
set -euo pipefail

BASE="${1:-}"
[[ -n "$BASE" ]] || { echo "usage: docs_shots.sh <bench-url>   e.g. http://demo.localhost" >&2; exit 2; }
BASE="${BASE%/}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/docs/assets"
mkdir -p "$OUT"

CHROME="${CHROME:-}"
if [[ -z "$CHROME" ]]; then
    for c in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
             "/Applications/Chromium.app/Contents/MacOS/Chromium" \
             "$(command -v google-chrome || true)" "$(command -v chromium || true)"; do
        [[ -x "$c" ]] && { CHROME="$c"; break; }
    done
fi
[[ -x "$CHROME" ]] || { echo "no chrome found; set CHROME to its path" >&2; exit 1; }

shoot() {
    local name="$1" url="$2" size="$3"
    local code
    code=$(curl -s -o /dev/null -w '%{http_code}' "$url")
    # A 200 only means the proxy answered; a dead surface still renders a page,
    # so the caller checks the images. But a 404 here is always a wasted shot.
    [[ "$code" == 200 ]] || { echo "$url returned $code, not 200" >&2; exit 1; }
    "$CHROME" --headless --disable-gpu --hide-scrollbars \
        --virtual-time-budget=6000 --window-size="$size" \
        --screenshot="$OUT/$name.png" "$url" >/dev/null 2>&1
    [[ -s "$OUT/$name.png" ]] || { echo "chrome wrote no image for $url" >&2; exit 1; }
    echo "wrote docs/assets/$name.png  ($(du -h "$OUT/$name.png" | cut -f1))"
}

# Short frames on purpose: both surfaces put everything worth seeing in the top
# band, and a 720-tall shot of a one-message inbox is mostly empty panel.
shoot admin-tools-mailpit "$BASE/mailpit/" 1280,360
shoot admin-tools-adminer "$BASE/adminer/" 1280,420
