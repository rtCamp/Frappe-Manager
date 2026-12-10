# The launch film

The 30 second film the project README plays. This directory is the source; the
rendered file is not committed, because the README embeds the copy GitHub hosts
as an issue attachment rather than one in the tree.

## Rebuild it

```bash
cd media/launch-film
npx hyperframes check                       # lint, layout, contrast, craft, audio
npx hyperframes render --quality looks -o brag.mp4
```

`npx hyperframes` here means the plugin CLI from the `hyperframes` skill. The
render needs Node 22.19+, FFmpeg and a Chrome the CLI can drive.

## What is here, and what is not

| | |
|---|---|
| `index.html` | the timeline: three compositions, the music bed, every SFX cue |
| `compositions/titlecard.html` | the still card that is frame 0, and so the video's thumbnail |
| `compositions/terminal.html` | bake, create, ssl, switch, rollback, as terminal output |
| `compositions/outro.html` | the same card, animated, as the ending |
| `assets/` | the SFX: key clicks, the panel chime, the lock |
| `plan.md` | the brief the film was built from |

**The music is not in the tree.** It is a HeyGen catalog track, resolved by
intent rather than stored:

```bash
npx hyperframes media-use resolve --type bgm --variant piano \
  --intent "solo felt piano, sparse slow chords, soft hammers, intimate close-miked, no drums no synth no strings, quiet underscore for a calm product film"
cp .media/audio/bgm/<resolved>.wav assets/music/bgm.wav
npx hyperframes normalize-audio . --target music --lufs -26 --write
npx hyperframes normalize-audio . --target music2 --lufs -26 --write
```

The cue is 16 seconds and the film is 30, so it is placed twice (`#music`,
`#music2`) with the second entering under the tail of the first. Both are
normalised to -26 LUFS so the key clicks and the lock stay audible over them.

## Traps

- **Frame 0 is the thumbnail.** Every player shows it before anyone presses
  play, and GitHub strips a `poster` attribute, so the title card has to BE the
  first frame. It is a still composition with the animation removed; a copy of
  the outro fades in and renders an empty frame 0, which `check` catches.
- **Moving a scene moves every SFX cue with it.** The cues are absolute times in
  `index.html`, so inserting the title card left them all firing 2.8 s early
  until each was shifted.
- **The terminal scene is a recording, not markup.** `casts/bake.cast` is a real
  `fmx bake` run, replayed by a paused player that a GSAP tween seeks, which is
  what makes it deterministic across render workers. Record another with
  `./record-cast.sh <name> "<command>"`.
- **A real bake is 528 seconds.** Every cast is rescaled to the film's beat, so
  "real output" never means "real duration".

## A failing check that is not a defect

`check` reports `text_occluded` on the `⚙` glyphs inside the replay surface. The
asciinema player paints each cell as absolutely positioned background and glyph
spans, which the occlusion heuristic reads as text hidden under an opaque
element. The snapshots show every glyph drawn correctly.

Verify that scene with `snapshot` rather than `check`, and do not "fix" it by
editing the cast: those characters are what fmx printed.
