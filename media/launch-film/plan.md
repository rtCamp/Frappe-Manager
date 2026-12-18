# Brag Plan: Frappe Manager (`fmx`)

## What is this app?
`fmx` runs Frappe and ERPNext benches on Docker: one command builds a bench, starts its containers, and prints the URL and login, and the same tool takes that bench to a server with a real domain, a Let's Encrypt certificate and immutable image deploys.

## The angle
The project's own sentence is the whole premise: it *"replaces the stack most Frappe developers end up hand-rolling: a bench directory, MariaDB, Redis, a supervisor config, an nginx vhost, and a pile of shell aliases"* (docs/index.md). So the video is one terminal, start to finish. A developer types one line; six services, a Python 3.14 venv, two app repos and a built frontend appear under it; then the same tool puts it behind HTTPS and swaps it onto a new image with a rollback. No diagrams, no stock laptops, no marketing abstractions — the product is a terminal, so the video is a terminal.

## Hook (first 2-3 seconds)
Dark frame, one prompt line types out and runs: `fmx create mybench --apps erpnext`. The Enter lands on the first strong music cue. That is the entire pitch — one command — and it is also literally the quick-start in README.md.

## Key moments (the middle)
- The real milestone lines from a measured run arriving one by one under the command: `Generated bench compose with 6 service(s): frappe, nginx, redis-cache, redis-queue, schedule, socketio`, `Created virtual environment with Python 3.14.2`, `Installed Python dependencies`, `Installed Node dependencies`, `Built frontend assets`. Captured verbatim from `fmx create bragdemo.localhost --apps erpnext` on a test host, not written for the video.
- The bench-ready panel: the site URL and the Administrator login fmx prints when it finishes (password shown as dots — this is published material).
- Production in three commands: `fmx ssl add` (a padlock lands on the URL, `http://` becomes `https://`), `fmx bake` + `fmx switch` (rolling swap), `fmx switch --previous` (the same line, back again — rollback is one flag).

## Outro / punchline
The tagline from README.md, held on a clean frame: **"One command to create one, one to ship it."** Under it, the install line `uv tool install frappe-manager`, and the name.

## User flow worth showing
Entry → key action → result, all inside one terminal:
1. `fmx create mybench --apps erpnext` typed and run.
2. The build reporting itself: compose with 6 services, venv, deps, assets.
3. The bench ready: URL + Administrator login, then the production commands on the same bench.

## Tone
- Preset: polished
- Creative direction: quiet, confident developer-tool film — a real terminal doing real work, no stock-footage gloss
- Interpretation: 4 scenes, long holds, soft crossfades, motion restricted to the terminal's own behaviour (typing, lines arriving, a padlock locking). Nothing bounces, nothing spins. Confidence through restraint.

## Format: landscape — 1920x1080
## Duration: 20s

## Visual identity (from the project)
- Background: `#1a0d1f` (docs dark header, `docs/stylesheets/extra.scss`), terminal chrome `#1c1424` (docs dark code background)
- Accent: `#ff6e42` (brand orange, `$orange`) with `#AB3A6C` (brand purple) as the secondary/gradient stop
- Text: `#C5C8C6` terminal foreground, success green `#31BB71` (measured from the repo's own terminal capture, `docs/assets/fm-demo.svg`, deleted once the README moved to the launch video; the two values are kept here because the film still uses them)
- Display font: Montserrat (bundled stand-in for the docs site's Reddit Sans, `zensical.toml`)
- Body / terminal font: JetBrains Mono (the docs site's own code font, bundled in Hyperframes)
- Strongest visual element: a terminal window, its chrome, its colours and its spacing taken from that same capture

## Share copy (draft)
One command builds a Frappe bench — six services, a venv, the apps, the assets — and the same tool gives it HTTPS and immutable deploys. fmx 1.0.

## Audio direction
- Role: warm bed with sparse, professional accents
- Music: a bundled `happy-beats-business-moves` track (Hyperframes picks the volume; the bed sits under everything)
- Music treatment: in from 0, steady under the build, a small lift at the HTTPS/deploy scene, fade under the final tagline so the last frame is nearly quiet
- Music cue guidance: read the bundled track's cue preset from `<skill-dir>/assets/music/cues/`; lock the Enter keypress (~2.4s) and the bench-ready panel (~11s) to strong cues; snap the three milestone lines to a beat grid at every other beat so each stays readable
- Audio-reactive treatment: subtle — the terminal's orange prompt glow and the final logo may breathe with music RMS; no bars, no particles
- SFX posture: sparse. Key ticks under the typed command, one soft Enter, a quiet tick per milestone line, one restrained announcement cue when the bench-ready panel lands, one small lock click on the padlock.
- Audio-coupled moments: typed command (key ticks), milestone lines (beat-grid ticks), ready panel (announcement), padlock (lock click)
- Restraint rule: no whooshes, no risers, no impact booms. If a sound would be at home in a game-ad, it is wrong here.

## Storyboard

### Scene 1 — One command — 4.5s
Dark frame. A terminal window fades up, empty but for a prompt. `fmx create mybench --apps erpnext` types out character by character and the cursor blinks once before Enter. No other text on screen.
Sequential/interaction: yes — the command types character by character, then Enter is pressed.
Audio intent: quiet room, music entering underneath; the typing is the only event.
Audio-coupled idea: typed text with subtle key ticks; one soft Enter.
Music: warm bed, low.
Transition mood: soft → Scene 2

### Scene 2 — The build reports itself — 6s
The same terminal, now filling. Five real milestone lines arrive one by one, each with its `⚡` marker, each holding long enough to read: compose with 6 services (frappe, nginx, redis-cache, redis-queue, schedule, socketio) · Python 3.14.2 venv · Python dependencies · Node dependencies · frontend assets. A faint orange progress hairline under the window tracks them.
Sequential/interaction: yes — five lines, revealed on every other beat so each clears the reading floor.
Audio intent: steady momentum, work being done.
Audio-coupled idea: beat-grid tick per arriving line.
Music: bed continues, unchanged.
Transition mood: clean → Scene 3

### Scene 3 — Ready, then shipped — 6.5s
The build lines dim back and the bench-ready panel lands: the site URL and the `Administrator` login (password as dots). Beat. Then three commands type into the same terminal in sequence, each with its one-line result: `fmx ssl add` — the URL's `http://` flips to `https://` with a padlock; `fmx switch` — a rolling swap; `fmx switch --previous` — the same line in reverse, rollback.
Sequential/interaction: yes — panel first, then three command/result pairs; the padlock closes on the URL.
Audio intent: arrival, then confidence.
Audio-coupled idea: one restrained announcement cue on the panel, a small lock click on the padlock.
Music: small lift.
Transition mood: soft → Scene 4

### Scene 4 — The line — 3s
Terminal recedes. On the dark field: **Frappe Manager**, and under it "One command to create one, one to ship it." Then the install line `uv tool install frappe-manager` in mono, orange prompt glyph.
Sequential/interaction: none — one hold.
Audio intent: settle and stop.
Audio-coupled idea: none.
Music: fade out under the line.
Transition mood: end.

**Scene durations: 4.5 + 6 + 6.5 + 3 = 20s.**
**Music mood for this video:** warm, steady, unhurried — upbeat but not energetic.
**Audio summary:** a low warm bed that never swells hard: typing in a quiet room, a tick for each thing the build finishes, one restrained cue when the bench is ready, then everything fading under the final line.
