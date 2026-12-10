#!/usr/bin/env python3
# ruff: noqa: T201, TID251, S606, S607  a recording driver writes to a real TTY
"""Run a command on a real TTY and answer its prompts, so a recording captures
the interaction rather than a refusal.

    drive.py "<command>" "<pattern>=<answer>" ...

Each answer is sent only when its pattern appears in the output, once, after a
short human pause. The command keeps its own TTY, so spinners, colour and the
prompt itself are drawn exactly as a person would see them: that is the whole
point, a `-n` run prints a refusal instead.

Standard library only: the test host has no pexpect, and a recording host
should not need one.
"""

import os
import pty
import re
import select
import sys
import time

TYPE_DELAY = 0.45  # a pause before answering, so the prompt is readable in the film


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: drive.py <command> [pattern=answer ...]", file=sys.stderr)
        return 2

    command = sys.argv[1]
    answers = []
    for spec in sys.argv[2:]:
        pattern, _, reply = spec.partition("=")
        answers.append([re.compile(pattern), reply, False])

    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("bash", ["bash", "-lc", command])

    buf = ""
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                sys.stdout.write(text)
                sys.stdout.flush()
                # Keep a short tail: a prompt is matched as it is drawn, and the
                # whole transcript would re-match an answered prompt forever.
                buf = (buf + text)[-4000:]

            for entry in answers:
                pattern, reply, sent = entry
                if not sent and pattern.search(buf):
                    time.sleep(TYPE_DELAY)
                    os.write(fd, (reply + "\n").encode())
                    entry[2] = True
                    buf = ""

            if not ready and os.waitpid(pid, os.WNOHANG)[0] == pid:
                break
    finally:
        os.close(fd)

    unanswered = [p.pattern for p, _, sent in answers if not sent]
    if unanswered:
        print(f"\ndrive.py: never matched {unanswered}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
