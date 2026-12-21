import os
import subprocess
import sys
from pathlib import Path

import pytest

FMX = Path(sys.executable).parent / "fmx"

BOX = "╭"

# Every shape of help page typer can print. The bare ones matter most: `no_args_is_help` renders
# the same page with no `--help` in argv, which is how an argv-sniffing rule missed them.
HELP_PAGES = [
    [],
    ["--help"],
    ["stop", "--help"],
    ["services"],
    ["services", "start", "--help"],
    ["ssl", "add", "--help"],
]


def _run(argv: list[str]) -> str:
    # The real environment, minus a fixed width: a stripped PATH loses docker, and the preflight
    # then fails before the argument it is being asked about is ever parsed.
    env = {**os.environ, "COLUMNS": "100"}
    done = subprocess.run(  # noqa: S603
        [str(FMX), *argv],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=env,
        timeout=120,
        check=False,
    )
    return done.stdout + done.stderr


@pytest.mark.integration
@pytest.mark.skipif(not FMX.exists(), reason="needs the installed entry point")
@pytest.mark.parametrize("argv", HELP_PAGES, ids=lambda a: " ".join(a) or "bare")
def test_a_help_page_is_drawn_without_frames(argv):
    """Help groups are a heading and indented rows: the frame cost four columns of every row."""
    assert BOX not in _run(argv)


@pytest.mark.integration
@pytest.mark.skipif(not FMX.exists(), reason="needs the installed entry point")
@pytest.mark.parametrize("argv", [["stop", "--nosuchflag"], ["nosuchcommand"]])
def test_a_refusal_keeps_its_frame(argv):
    """The box is what makes a failure look different from output as it scrolls past, so the
    flattening must reach help only."""
    assert BOX in _run(argv)
