"""Hides Frappe's own harmless `traceback.print_stack()` + "Error in query:" block from the
live display, without touching anything else.

`frappe/database/database.py`'s `sql()` calls `traceback.print_stack()` and prints `Error in
query:` plus the SQL error on EVERY query against a table that does not exist yet -- e.g.
`tabDefaultValue` on Postgres or the System Settings lookup on MariaDB, both routine during
`bench new-site`/`install-app`/`migrate` before the schema it is about to create exists. It
looks exactly like a crash (a full stack, ending in what reads like an exception) but nothing
failed: the command's own exit code is what decides that, untouched by this filter.

This is NOT line_filters/DOCKER_LINE_NOISE (a stateless per-line substring drop for things like
docker's progress bars): the shape here spans many lines and a REAL exception traceback
('Traceback (most recent call last):' followed by stack frames and an exception line) must
read identically to an operator up to its very last line, so only the exact, fully-matched
noise shape below is ever held back; anything that deviates is flushed unchanged, in order.

This filter only ever changes what reaches the live TERMINAL display:
- every raw line is already written to fm.log unconditionally, in `reader()`
  (frappe_manager/utils/subprocess.py), upstream of this filter.
- the full captured output a failed command's exception attaches is built from the raw
  accumulator in `stream_stdout_and_stderr` (frappe_manager/utils/docker.py), also upstream of
  this filter -- a non-zero exit still shows everything.
"""

import re

_FRAME_RE = re.compile(r'^\s*File "[^"]*", line \d+, in .+$')
_LINE_MARKER_RE = re.compile(r"^LINE \d+:")
_CARET_RE = re.compile(r"^\s*\^+\s*$")

Line = tuple[str, str]  # (source, text) -- the same shape live_lines already streams


class InstallNoiseFilter:
    """Feed raw (source, line) pairs one at a time; get back the subset that should reach the
    operator's screen, in order. A candidate stack block is buffered until it either completes
    the exact noise shape (discarded) or deviates (flushed unchanged, in order)."""

    _NORMAL = "normal"
    _AFTER_HEADER = "after_header"
    _AFTER_BODY = "after_body"
    _AWAIT_ERROR_LABEL = "await_error_label"
    _AWAIT_SQL_FIRST_LINE = "await_sql_first_line"
    _AWAIT_LINE_MARKER = "await_line_marker"
    _AWAIT_CARET = "await_caret"

    def __init__(self) -> None:
        self._state = self._NORMAL
        self._buffer: list[Line] = []

    def feed(self, source: str, line: str) -> list[Line]:
        # Normalized once here: real callers' lines never carry one (reader() in
        # utils/subprocess.py already stripped it), but a trailing newline must not break the
        # exact-equality checks below ('Error in query:', the body line) either way.
        line = line.rstrip("\r\n")
        state = self._state
        item = (source, line)

        if state == self._NORMAL:
            # No 'Traceback (most recent call last):' header ever precedes a `print_stack()`
            # call: that header is Python's own exception hook, never this one. A real
            # exception's frames still enter here (the header itself is plain text, passed
            # through), so one is buffered until ITS shape is known too.
            if _FRAME_RE.match(line):
                self._buffer = [item]
                self._state = self._AFTER_HEADER
                result = []
            else:
                result = [item]

        elif state == self._AFTER_HEADER:
            self._buffer.append(item)
            if _FRAME_RE.match(line):
                # The previous frame had no retrievable source line (e.g. `<frozen runpy>`):
                # this is the NEXT frame's header, not that frame's body.
                result = []
            elif line.strip() == "traceback.print_stack()":
                self._state = self._AWAIT_ERROR_LABEL
                result = []
            else:
                self._state = self._AFTER_BODY
                result = []

        elif state == self._AFTER_BODY:
            if _FRAME_RE.match(line):
                self._buffer.append(item)
                self._state = self._AFTER_HEADER
                result = []
            else:
                result = self._flush(item)

        elif state == self._AWAIT_ERROR_LABEL:
            self._buffer.append(item)
            if line == "Error in query:":
                self._state = self._AWAIT_SQL_FIRST_LINE
                result = []
            else:
                result = self._flush()

        elif state == self._AWAIT_SQL_FIRST_LINE:
            self._buffer.append(item)
            stripped = line.strip()
            if stripped.startswith("(") and stripped.endswith(")"):
                # MariaDB shape: `frappe.log` printed the `(query, values)` tuple on one line.
                self._reset()
                result = []
            else:
                self._state = self._AWAIT_LINE_MARKER
                result = []

        elif state == self._AWAIT_LINE_MARKER:
            self._buffer.append(item)
            if _LINE_MARKER_RE.match(line):
                self._state = self._AWAIT_CARET
                result = []
            else:
                result = self._flush()

        elif state == self._AWAIT_CARET:
            self._buffer.append(item)
            if _CARET_RE.match(line):
                self._reset()
                result = []
            else:
                result = self._flush()

        else:
            raise AssertionError(f"unreachable InstallNoiseFilter state {state!r}")

        return result

    def flush(self) -> list[Line]:
        """Call once the stream ends: a candidate block still open never got to complete the
        exact shape, so it is never silently dropped."""
        return self._flush()

    def _flush(self, extra: Line | None = None) -> list[Line]:
        out = [*self._buffer, extra] if extra is not None else self._buffer
        self._reset()
        return out

    def _reset(self) -> None:
        self._buffer = []
        self._state = self._NORMAL
