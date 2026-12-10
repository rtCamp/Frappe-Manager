#!/usr/bin/env bash
# Record one fmx command on a test host and turn it into a scene the film can play.
#
#   ./record-cast.sh deploy "fmx switch shop local/shop:v2"
#
# Produces casts/<name>.cast (fmx's own lines, rescaled to SPAN seconds) and
# compositions/scene-<name>.html, which replays it. Add the composition to
# index.html as a clip; nothing else is hand-written.
set -euo pipefail

HOST="${CAST_HOST:-user@test-host}"
SRC="${CAST_SRC:-~/fm-src-l1}"
SPAN="${CAST_SPAN:-11.0}"
COLS="${CAST_COLS:-110}"
ROWS="${CAST_ROWS:-20}"

name="${1:?usage: record-cast.sh <name> <command>}"
shift
cmd="$*"

here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$here/casts"

# `fmx …` means the lane's own build, not whatever is on PATH. `-n` is a GLOBAL
# option and goes before the subcommand; without it a command that prompts
# (delete, update, prune) waits for an answer nobody is there to give, and the
# recording runs until something kills it.
case "$cmd" in
  "fmx -n "*) remote_cmd="./.venv/bin/${cmd}" ;;
  "fmx "*)    remote_cmd="./.venv/bin/fmx -n ${cmd#fmx }" ;;
  *)          remote_cmd="./.venv/bin/${cmd}" ;;
esac

echo "recording on $HOST: ${remote_cmd#./.venv/bin/}"
ssh "$HOST" "export PATH=\$HOME/.local/bin:\$PATH
  cat > /tmp/cast-$name.sh <<'SCRIPT'
#!/bin/bash
cd $SRC
$remote_cmd
SCRIPT
  chmod +x /tmp/cast-$name.sh
  timeout ${CAST_TIMEOUT:-900} asciinema rec /tmp/$name.cast --overwrite --cols $COLS --rows $ROWS -c /tmp/cast-$name.sh >/dev/null 2>&1 || true"
scp -q "$HOST:/tmp/$name.cast" "$here/casts/$name-raw.cast"

python3 - "$here" "$name" "$SPAN" <<'PY'
import json, pathlib, sys
here, name, span = sys.argv[1], sys.argv[2], float(sys.argv[3])
src = (pathlib.Path(here) / "casts" / f"{name}-raw.cast").read_text().splitlines()
hdr, ev = json.loads(src[0]), [json.loads(l) for l in src[1:]]

# fmx's own voice only. A real run is mostly docker and apt, which say nothing
# about the tool and are unreadable at the speed a film runs.
MARKERS = ("⚡", "✅", "📦", "⛔", "┃", "⚙", "🌐", "🔒", "Baked", "Built image")
keep = [e for e in ev if any(m in e[2] for m in MARKERS)] or ev

gaps, prev = [], 0.0
for ts, _, _ in keep:
    gaps.append(min(ts - prev, 0.4)); prev = ts
scale = span / (sum(gaps) or 1)
t, out = 0.0, []
for (ts, k, d), g in zip(keep, gaps):
    t += g * scale
    out.append(json.dumps([round(t, 4), k, d]))
hdr["idle_time_limit"] = 0.25
(pathlib.Path(here) / "casts" / f"{name}.cast").write_text(json.dumps(hdr) + "\n" + "\n".join(out) + "\n")

tpl = (pathlib.Path(here) / "compositions" / "scene-template.html").read_text()
scene = tpl.replace("__NAME__", name).replace("__SPAN__", str(span))
(pathlib.Path(here) / "compositions" / f"scene-{name}.html").write_text(scene)
print(f"casts/{name}.cast  {len(keep)} fmx events over {t:.1f}s")
print(f"compositions/scene-{name}.html  ready to add to index.html")
PY
