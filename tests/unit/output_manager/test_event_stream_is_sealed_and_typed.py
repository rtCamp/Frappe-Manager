"""Two promises `--events json` makes to a consumer that watches a run it did not start.

Found by handing the stream to a fresh agent and asking for a schema a consumer could not crash
on: a run killed with SIGTERM ended mid-event with no terminator, and an environment failure
carried neither the class nor a suggestion, so automation had to match on free text to tell
"the daemon is still starting" from "docker is not installed here".
"""

import json
import os
import signal
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
FMX = str(REPO / ".venv" / "bin" / "fmx")


def _events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def test_a_run_killed_with_sigterm_still_seals_its_stream():
    """An orchestrator's SIGTERM must not look like a crashed writer or a truncated pipe."""
    proc = subprocess.Popen(
        [FMX, "--events", "json", "self", "update-images", "--check"],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    # Signalled on the first event rather than after a sleep: how long the check takes depends on
    # the network, and a timer long enough to be safe is a timer that sometimes kills nothing.
    first = proc.stdout.readline()
    proc.send_signal(signal.SIGTERM)
    rest, _ = proc.communicate(timeout=60)

    events = _events(first + rest)
    terminal = [event for event in events if event["event"] == "run.finished"]

    assert terminal, "a killed run still seals its stream"
    assert terminal[-1] is events[-1], "the seal is the last line, with nothing after it"
    # 0 when the check beat the signal; the point of the test is that SOMETHING sealed it.
    assert terminal[-1]["code"] in (0, 143)
    assert terminal[-1]["ok"] is (terminal[-1]["code"] == 0)


def test_an_unreachable_docker_names_its_class_and_what_to_do():
    """Exit 1 failures used to carry a bare message: no `exception`, no `next`, so a consumer
    could only regex the text to decide whether retrying was worth it."""
    env = {**os.environ, "DOCKER_HOST": "unix:///tmp/fmx-no-such-docker.sock"}
    proc = subprocess.run(
        [FMX, "--events", "json", "list"],
        cwd=REPO,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )

    events = _events(proc.stdout)
    failure = next(event for event in events if event["event"] == "error")

    assert failure["exception"] == "DockerUnreachableError"
    assert failure["next"], "a failure a human can act on must say what to run"
    assert events[-1] == {**events[-1], "event": "run.finished", "code": 1}
