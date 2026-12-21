#!/usr/bin/env python3
"""Run a shell command under a real pty, feeding it stdin, and relay everything it prints.

The two script(1) implementations cannot do this portably. util-linux takes `script -qec CMD
FILE`, BSD takes `script -q FILE CMD...`, and the BSD one does not deliver PIPED stdin into the
pty at all: a prompt reading `/dev/tty` sees no terminal, so the answer never arrives and the
case under test reports the wrong behaviour rather than failing to run. Measured on macOS.

A pty is what makes `/dev/tty` answer, which is what separates the human `curl | bash` path from
a pipe. Exits with the command's own status so a caller can assert on it.
"""

import os
import pty
import select
import sys


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: pty_run.py <command>", file=sys.stderr)
        return 2
    command = sys.argv[1]

    feed = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""

    pid, master = pty.fork()
    if pid == 0:
        os.execvp("bash", ["bash", "-c", command])

    # The answer is written only once the child has actually asked. Writing it the instant the
    # pty exists races the child's own terminal setup: the bytes land before the prompt reads,
    # and the run reports "never prompted" rather than the answer being refused or accepted.
    #
    # An empty feed still has to SAY end-of-input. A pty has no EOF to close, so a prompt
    # reading /dev/tty would block until the timeout and "EOF refused" would read as a hang.
    # EOT (ctrl-D) is what a terminal sends for that, and what an operator pressing ctrl-D at
    # the prompt sends too.
    answer = feed if feed else b"\x04"
    answered = False
    out = sys.stdout.buffer
    while True:
        try:
            ready, _, _ = select.select([master], [], [], 60)
        except InterruptedError:
            continue
        if not ready:
            break
        try:
            chunk = os.read(master, 65536)
        except OSError:
            # The child closed its side; the pty raises rather than returning empty.
            break
        if not chunk:
            break
        out.write(chunk)
        out.flush()
        if not answered and b"?" in chunk:
            os.write(master, answer)
            answered = True

    os.close(master)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status)


if __name__ == "__main__":
    sys.exit(main())
