"""Collapse docker's per-layer pull/push chatter into one line per layer state.

Docker redraws a layer's progress bar continuously, and the reader splits on `\\r` exactly as on
`\\n`, so one 2 GB pull arrives as thousands of near-identical lines. Dropping every line
carrying a bar (the old `[==` filter) removed the chatter and the information with it: an
operator saw "Pulling image" and then nothing at all until the pull ended, which reads as a hang
on anything slow.

What is kept instead is each layer's STATE CHANGE -- `a1b2c3: Downloading`, then
`a1b2c3: Pull complete` -- with the bar itself stripped, so the stream advances once per real
event and never redraws. Anything that is not a layer line passes through untouched.
"""

import re

_LAYER_STATUSES = "|".join(
    (
        "Pulling fs layer",
        "Waiting",
        "Downloading",
        "Verifying Checksum",
        "Download complete",
        "Extracting",
        "Pull complete",
        "Already exists",
        "Pushed",
        "Layer already exists",
        "Mounted from .*",
        "Preparing",
    )
)
_LAYER_LINE = re.compile(rf"^(?P<id>[0-9a-f]{{6,}}|[A-Za-z0-9][\w.\-]*): (?P<status>{_LAYER_STATUSES})")


class DockerLayerProgress:
    """One instance per streamed command; remembers which states it has already shown."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()

    def feed(self, line: str) -> str | None:
        """Return the line to display, or None to drop it as a redraw of one already shown."""
        match = _LAYER_LINE.match(line.strip())
        if match is None:
            return line
        key = (match.group("id"), match.group("status"))
        if key in self._seen:
            return None
        self._seen.add(key)
        # The bar and byte counts are dropped deliberately: they are what changes on every
        # redraw, and keeping them would make each state unique again.
        return f"{match.group('id')}: {match.group('status')}"
