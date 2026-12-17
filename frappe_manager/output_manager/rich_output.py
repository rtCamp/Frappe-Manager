import contextlib
import re
import threading
import time
from collections import deque
from collections.abc import Iterable, Sequence
from typing import Any

import typer
from rich.console import Console, Group
from rich.live import Live
from rich.padding import Padding
from rich.spinner import Spinner
from rich.text import Text

from frappe_manager.output_manager.base import CHECKLIST_GLYPHS, OutputHandler, StepChecklist
from frappe_manager.output_manager.console_singleton import get_stderr_console, get_stdout_console
from frappe_manager.output_manager.docker_progress import DockerLayerProgress
from frappe_manager.output_manager.install_noise import InstallNoiseFilter

EMOJI_WORKING = "⚙️"


_PROGRESS_MOVING_CHARS = "[(0123456789"


def _progress_key(text: str) -> str | None:
    """The part of a streamed line that does NOT move while a progress bar advances.

    Two consecutive lines sharing this key are one line being redrawn, not two events: a child
    writes `Updating DocTypes: [==   ] 12%` then the same label with a longer bar. Returns None
    for a line with nothing stable in front of the moving part, which is never collapsed.
    """
    cut = next((i for i, ch in enumerate(text) if ch in _PROGRESS_MOVING_CHARS), -1)
    if cut <= 0:
        return None
    return text[:cut]


def _fit_to_width(text: str, width: int) -> str:
    """Keep the END of an over-long streamed line, not the start.

    These rows are rendered `no_wrap`, so anything past the terminal's width is dropped -- and on
    a progress bar the only part that changes is the tail, so truncating from the right left every
    frame reading `[=` forever (measured: 723 identical frames across a 45s step).
    """
    if width <= 1 or len(text) <= width:
        return text
    return "…" + text[-(width - 1) :]


class _ElapsedSpinner(Spinner):
    """Spinner whose head grows a live elapsed counter once a step outlives SHOW_AFTER_SECONDS.

    Computed at render time, not written into the text: the Live's own refresh thread is what
    redraws this while the main thread sits blocked inside docker or an exec, and a counter
    baked into the head would freeze there -- which is the state an operator reads as a hang.
    """

    SHOW_AFTER_SECONDS = 2.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.head_started_at = time.monotonic()
        self.head_limit: str | None = None

    def restart_clock(self, limit: str | None = None) -> None:
        self.head_started_at = time.monotonic()
        self.head_limit = limit

    def render(self, render_time: float) -> Any:
        rendered = super().render(render_time)
        elapsed = time.monotonic() - self.head_started_at
        if elapsed < self.SHOW_AFTER_SECONDS or not isinstance(rendered, Text):
            return rendered
        suffix = f" · {int(elapsed)}s" + (f"/{self.head_limit}" if self.head_limit else "")
        return Text.assemble(rendered, Text(suffix, style="fm.muted"))


class RichOutputHandler(OutputHandler):
    """
    Output handler that uses Rich terminal formatting.

    This handler provides full Rich functionality including spinners, live displays,
    interactive prompts, and formatted output. It respects both TTY detection and
    the --non-interactive flag for proper behavior in different environments.
    """

    def __init__(self, verbose: bool = False):
        """
        Initialize the Rich output handler.

        Args:
            verbose: Show info and debug level messages
        """
        super().__init__(verbose)

        self.stdout = get_stdout_console()
        self.stderr = get_stderr_console()
        self.previous_head = None
        self.current_head = None

        self.spinner = _ElapsedSpinner(text=Text(""), name="dots2", speed=1)
        self.live = Live(self.spinner, console=self.stderr, transient=True)

        self._spinner_active = False
        self._current_text = None
        self._lock = threading.RLock()
        self._region: _RichStepChecklist | None = None

    @property
    def _is_interactive(self) -> bool:
        """
        Check if interactive mode is enabled (considers both TTY and --non-interactive flag).

        Returns:
            True if interactive features (spinners, prompts) should be shown
        """
        if self._interactive is not None:
            return self._interactive
        return self._tty_available

    @property
    def _animates(self) -> bool:
        """Whether progress REDRAWS. `auto` asks the same question prompting does; the other two
        modes answer it outright, which is the whole point of the flag."""
        return self.progress_mode == "auto" and self._is_interactive

    @property
    def is_spinner_active(self) -> bool:
        """Check if spinner is currently active."""
        return self._spinner_active

    def start(self, text: str, limit: str | None = None) -> None:
        """
        Start a new operation with a status message.

        Prefer the ``spinner`` context manager, which pairs this with its ``stop``; call it
        directly only where the two halves genuinely cannot sit in one scope.

        Args:
            text: The initial status message to display
            limit: how long this step may run before it gives up ("120s"), shown beside the counter
        """
        with self._lock:
            super().start(text)

            self.current_head = self.previous_head = Text(text=text, style="fm.accent")
            self.spinner = _ElapsedSpinner(text=self.current_head, name="dots2", speed=1)
            self.spinner.restart_clock(limit)

            self._spinner_active = True
            self._current_text = text

            if self._animates:
                self.live.start(refresh=True)
                self.live.update(self._live_renderable(), refresh=True)
            else:
                self._print_noninteractive_head(text)

    def _print_noninteractive_head(self, text: str) -> None:
        """One ⚙️ line per DISTINCT head when progress is not animated.

        Deduplicates consecutive repeats (nested spinners/change_head chains
        re-announce the same phase) and suppresses the generic "Working"
        placeholder -- it carries no information and only adds CI noise.
        `--progress none` asks for no progress at all, so nothing is printed.
        """
        if self.progress_mode == "none":
            return
        if text == "Working" or text == getattr(self, "_last_ni_head", None):
            return
        self._last_ni_head = text
        self._emit(self.stderr, f"{EMOJI_WORKING}  {text}")

    def change_head(self, text: str, style: str | None = "fm.accent", limit: str | None = None) -> None:
        """
        Update the current operation status message.

        Args:
            text: The new status message
            style: Rich style/token for the spinner text (honored; None = unstyled)
            limit: how long this step may run before it gives up ("120s"), shown beside the counter
        """
        if not self._animates:
            self._print_noninteractive_head(text)
            return

        self.previous_head = self.current_head
        self.current_head = text
        if style:
            self.spinner.update(text=Text(self.current_head, style=style))
        else:
            self.spinner.update(text=self.current_head)
        self.spinner.restart_clock(limit)
        self.live.refresh()

    def update_head(self, text: str, limit: str | None = None) -> None:
        """
        Update the head text and print the previous head.

        Args:
            text: The new head text
            limit: how long this step may run before it gives up ("120s"), shown beside the counter
        """
        if not self._animates:
            self._print_noninteractive_head(text)
            return

        self.previous_head = self.current_head
        self.current_head = text
        self.live.console.print(self.previous_head, style="fm.info")
        self.spinner.update(text=Text(self.current_head, style="fm.accent"), style="fm.accent")
        self.spinner.restart_clock(limit)

    def stop(self) -> None:
        """Stop the spinner so the next write is not corrupted by it.

        A LONE stop is the normal case and not a lesser form of the ``spinner`` context manager:
        31 call sites turn the spinner off before printing pipeable data or handing the terminal
        to a prompt, with no matching start in the same scope to pair it with. A deprecation
        warning used to sit here saying otherwise, behind an env var nothing ever set.
        """
        with self._lock:
            super().stop()

            self._spinner_active = False
            self._current_text = None

            if self._animates:
                self.spinner.update()
                if self._region is not None:
                    # A step's own spinner ends; the open checklist keeps the Live alive.
                    self.live.update(self._live_renderable(), refresh=True)
                else:
                    self.live.update(Text("", end=""))
                    self.live.stop()

    @contextlib.contextmanager
    def _pause_live(self):
        """Suspend the Live region around a write, then resume it.

        Private on purpose: `_emit` is the only caller, so no call site can forget to pause.
        """
        resume = (self._spinner_active or self._region is not None) and self._animates
        if resume:
            self.live.stop()
        try:
            yield
        finally:
            if resume:
                self.live.start(refresh=True)
                self.live.update(self._live_renderable(), refresh=True)

    def _live_renderable(self, tail: Any = None) -> Any:
        """The ONE assembly of what the Live shows: open checklist first, the spinner head under
        it, a streaming tail last. Every `live.update` goes through this -- a direct
        `live.update(self.spinner, ...)` is exactly what used to drop an open checklist."""
        parts: list[Any] = []
        if self._region is not None:
            parts.append(self._region.region_renderable())
        if self._spinner_active:
            parts.append(self.spinner)
        if tail is not None:
            parts.append(tail)
        if not parts:
            return Text("", end="")
        return parts[0] if len(parts) == 1 else Group(*parts)

    def _emit(self, console: Console, renderable, **kwargs) -> None:
        """The ONE door every write goes through. Nothing else may touch a console.

        Pausing the spinner used to be each writer's own responsibility, and seven of the eight
        did not do it -- which is why 31 call sites across the codebase called `output.stop()`
        by hand before printing. With a single door the invariant cannot be violated by
        forgetting: it is not a convention any more, it is the only path to the terminal.

        The lock is here for the same reason: it used to cover `start`/`stop` but none of the
        writers, so a write could interleave with a spinner transition.
        """
        with self._lock, self._pause_live():
            console.print(renderable, **kwargs)

    def print(self, text: str, emoji_code: str = ":zap:", prefix: str | None = None, **kwargs) -> None:
        """
        Print a message with optional emoji and prefix.

        Args:
            text: The message to print
            emoji_code: Emoji code to display (e.g., ":zap:")
            prefix: Optional prefix for the message
            **kwargs: Additional Rich print arguments
        """
        if prefix:
            msg = f"{emoji_code} {prefix} {text}"
        else:
            msg = f"{emoji_code} {text}"

        self._emit(self.stderr, msg, **kwargs)

    def effect(self, text: str, changed: bool = True, emoji_code: str = ":zap:", **kwargs) -> None:
        """Renders exactly like `print`; `changed` only reaches the event stream."""
        self.print(text, emoji_code=emoji_code, **kwargs)

    def debug(self, text: str, emoji_code: str = ":bug:", **kwargs) -> None:
        """Reasoning: probes, resolution, fallbacks. Shown at `-vv`.

        Args:
            text: Debug message
            emoji_code: Emoji code to display (e.g., ":bug:")
            **kwargs: Additional Rich print arguments
        """
        if self.verbosity >= 2:
            self.print(text, emoji_code=emoji_code, **kwargs)

    def info(self, text: str, emoji_code: str = ":information:", **kwargs) -> None:
        """Effects: what fm changed, and what it ran. Shown at `-v`.

        Args:
            text: Info message
            emoji_code: Emoji code to display (e.g., ":information:")
            **kwargs: Additional Rich print arguments
        """
        if self.verbosity >= 1:
            self.print(text, emoji_code=emoji_code, **kwargs)

    def display_error(self, text: str, emoji_code: str = ":no_entry:") -> None:
        """
        Report a failure without raising. See `OutputHandler.display_error`.

        An error ENDS the current operation: any active spinner is stopped
        first, so call sites never need a manual ``output.stop()`` before it.
        """
        if self._spinner_active:
            self.stop()
        self.note_refusal(text)
        self._emit(self.stderr, f"{emoji_code} {text}")

    def error(self, text: str, exception: Exception, emoji_code: str = ":no_entry:") -> None:
        """
        Re-raise a caught exception after displaying it. See `OutputHandler.error`.

        Raises:
            Exception: always re-raises `exception`.
        """
        self.display_error(text, emoji_code)

        # The contract above says ALWAYS. Tolerating a falsy exception here made this handler the
        # only one that returns instead of raising -- JSON and Silent raise unconditionally, so
        # swapping the handler changed whether the program continued past an error.
        raise exception

    def warning(self, text: str, emoji_code: str = ":warning:") -> None:
        """
        Display a warning message.

        Args:
            text: The warning message
            emoji_code: Emoji code to display (e.g., ":warning:")
        """
        self._emit(self.stderr, f"{emoji_code} {text}")

    def live_lines(
        self,
        data: Iterable[tuple[str, bytes]],
        stdout: bool = True,
        stderr: bool = True,
        lines: int = 4,
        padding: tuple[int, int, int, int] = (0, 0, 0, 2),
        stop_string: str | None = None,
        log_prefix: str = "=>",
        line_filters: Sequence[str] | None = None,
    ) -> None:
        """
        Display live streaming output from a process.

        Args:
            data: Iterator yielding (source, line) tuples where source is "stdout" or "stderr"
            stdout: Whether to display stdout lines
            stderr: Whether to display stderr lines
            lines: Maximum number of lines to display
            padding: Padding around displayed lines (top, right, bottom, left)
            stop_string: String that stops display when found
            log_prefix: Prefix for each line
            line_filters: Case-insensitive substrings whose lines are dropped
                (caller-owned noise knowledge, e.g. docker's progress bars)
        """
        filters = tuple(f.lower() for f in (line_filters or ()))
        # Verbose asked to see everything Frappe printed, including this block; everyone else
        # gets it held back from the SCREEN only -- fm.log (reader(), utils/subprocess.py) and a
        # failure's captured output (stream_stdout_and_stderr, utils/docker.py) are both built
        # upstream of this filter and see every line regardless of what it does here.
        install_noise = None if self.verbose else InstallNoiseFilter()
        # Only docker-streaming call sites pass line_filters, and only they produce layer
        # redraws. Verbose keeps every frame, which is what asking for everything means.
        layer_progress = None if (self.verbose or not filters) else DockerLayerProgress()

        if not self._animates:

            def _show_plain(shown_source: str, shown_line: str) -> None:
                # A child's stdout is fm's stdout for a person watching a build, and never
                # under `--json`, where stdout carries one document. Measured on a real
                # `fmx create --json`: 640 lines of yarn and esbuild in front of the result.
                if shown_source == "stdout" and stdout:
                    console = self.stderr if self.wants_structured_data else self.stdout
                    self._emit(console, f"{log_prefix} {shown_line.rstrip()}")
                elif shown_source == "stderr" and stderr:
                    self._emit(self.stderr, f"{log_prefix} {shown_line.rstrip()}")

            while True:
                try:
                    source, line = next(data)
                    if isinstance(line, bytes):
                        line = line.decode(errors="replace")

                    shown = layer_progress.feed(line) if layer_progress is not None else line
                    if shown is None:
                        continue
                    line = shown
                    if any(f in line.lower() for f in filters):
                        continue

                    to_show = install_noise.feed(source, line) if install_noise is not None else [(source, line)]
                    for shown_source, shown_line in to_show:
                        _show_plain(shown_source, shown_line)

                    if stop_string and stop_string.lower() in line.lower():
                        break

                except KeyboardInterrupt:
                    # Same rule as the interactive branch below: NEVER swallow Ctrl-C mid-stream.
                    # `break` absorbed one SIGINT per streamed step, so a piped or CI-run
                    # `fm create` ignored the interrupt and ran to completion, exit 0.
                    raise
                except StopIteration:
                    if install_noise is not None:
                        for shown_source, shown_line in install_noise.flush():
                            _show_plain(shown_source, shown_line)
                    break
            return

        displayed_lines: deque = deque(maxlen=lines)
        last_progress_key: list[str | None] = [None]

        def _show_animated(shown_source: str, shown_line: str) -> None:
            if (shown_source == "stdout" and stdout) or (shown_source == "stderr" and stderr):
                # A child drawing a progress bar redraws ONE line with carriage returns, and the
                # reader splits on `\r` exactly as on `\n`, so each redraw arrives as a new line:
                # measured at 723 of them for one 45s step. Collapsing them onto the previous row
                # is what turns a wall of identical frames back into a bar that moves.
                key = _progress_key(shown_line)
                redraw = key is not None and key == last_progress_key[0] and len(displayed_lines) > 0
                last_progress_key[0] = key

                # Build each line's Text ONCE (not per refresh) -- streaming
                # thousands of lines must not re-wrap the whole buffer each time.
                rendered = Text(log_prefix + " ", no_wrap=True)
                rendered.append_text(Text.from_ansi(_fit_to_width(shown_line, self.stderr.width - len(log_prefix) - 1)))
                if redraw:
                    displayed_lines[-1] = rendered
                else:
                    displayed_lines.append(rendered)

        while True:
            try:
                source, line = next(data)
                if isinstance(line, bytes):
                    line = line.decode(errors="replace")

                shown = layer_progress.feed(line) if layer_progress is not None else line
                if shown is None:
                    continue
                line = shown
                if any(f in line.lower() for f in filters):
                    continue

                to_show = install_noise.feed(source, line) if install_noise is not None else [(source, line)]
                for shown_source, shown_line in to_show:
                    _show_animated(shown_source, shown_line)

                if stop_string and stop_string.lower() in line.lower():
                    raise StopIteration

                # No manual refresh: Live's auto refresh (4fps) throttles rendering
                # regardless of how fast lines arrive.
                self.update_live(Group(*displayed_lines), padding=padding, refresh=False)

            except KeyboardInterrupt:
                # NEVER swallow Ctrl-C mid-stream: clear the tail and propagate.
                self.update_live()
                raise

            except StopIteration:
                if install_noise is not None:
                    for shown_source, shown_line in install_noise.flush():
                        _show_animated(shown_source, shown_line)
                self.update_live()
                break

    def update_live(
        self,
        renderable: Any = None,
        padding: tuple[int, int, int, int] = (0, 0, 0, 0),
        refresh: bool = True,
    ) -> None:
        """
        Update the live display with new content.

        Args:
            renderable: Rich renderable object to display
            padding: Padding around content (top, right, bottom, left)
            refresh: Force an immediate render; False defers to Live's auto refresh
        """
        if not self._animates:
            return

        if renderable:
            if padding:
                renderable = Padding(renderable, padding)
            self.live.update(self._live_renderable(tail=renderable), refresh=False)
        else:
            self.live.update(self._live_renderable(), refresh=False)
        if refresh:
            self.live.refresh()

    def step_checklist(
        self, rows: Sequence[tuple[str, str | None] | tuple[str, str | None, Sequence[tuple[str, str | None]]]]
    ) -> StepChecklist:
        """The checklist rides the one Live; frozen rows always print, in every progress mode.

        Frozen rows are the record -- a dry run's whole plan arrives through them -- so unlike
        the head printer they are NOT suppressed by `--progress none`; only the repaint is gated
        on animation.
        """
        with self._lock:
            handle = _RichStepChecklist(self, rows)
            self._region = handle
            if self._animates:
                self.live.start(refresh=True)
                self.live.update(self._live_renderable(), refresh=True)
        return handle

    def _refresh_region(self) -> None:
        with self._lock:
            if self._animates and self._region is not None:
                self.live.update(self._live_renderable(), refresh=True)

    def _close_region(self, handle: "_RichStepChecklist") -> None:
        with self._lock:
            if self._region is not handle:
                return
            self._region = None
            if not self._animates:
                return
            if self._spinner_active:
                self.live.update(self._live_renderable(), refresh=True)
            else:
                self.live.update(Text("", end=""))
                self.live.stop()

    def prompt_ask(
        self,
        prompt: str = "",
        choices: Sequence[str] | None = None,
        default: str | None = None,
        force_yes: bool = False,
        required_flag: str | None = None,
        **kwargs,
    ) -> str:
        from frappe_manager.exceptions import NonInteractiveError

        if force_yes:
            return "yes"

        if not self.is_interactive():
            if required_flag:
                raise NonInteractiveError(
                    f"Cannot prompt in non-interactive mode: {prompt}",
                    suggestions=[f"Use: {required_flag}"],
                )
            if default is None:
                suggestions = []
                if choices:
                    suggestions.append(f"Pass one of: {', '.join(choices)}")
                suggestions.append("Run without --non-interactive to enable prompts")
                raise NonInteractiveError(
                    f"Cannot prompt in non-interactive mode: {prompt}",
                    suggestions=suggestions if suggestions else None,
                )
            return default

        prompt_clean = re.sub(r"\[/?[a-z]+\]", "", prompt)

        # No non-interactive branch: the guard above already returned for that case, and
        # `is_interactive()`/`_is_interactive` are the same predicate -- do not add one here.
        from InquirerPy import inquirer
        from InquirerPy.utils import InquirerPyStyle

        # Pause the live region only if WE own an active spinner; resume is
        # symmetric -- a prompt with no spinner running must not birth one.
        was_active = self._spinner_active
        resume_text = self._current_text or "Working"
        self.spinner.update()
        if was_active:
            self.live.stop()

        custom_style = InquirerPyStyle(
            {
                "questionmark": "#e5c07b",
                "answered_question": "",
                "answer": "#61afef bold",
                "pointer": "#61afef bold",
                "highlighted": "#61afef bold",
                "selected": "#e5c07b",
            },
        )

        if choices:
            value = inquirer.select(
                message=prompt_clean,
                choices=choices,
                default=default,
                vi_mode=True,
                qmark="",
                amark="",
                style=custom_style,
            ).execute()
        else:
            value = inquirer.text(
                message=prompt_clean,
                default=default or "",
                vi_mode=True,
                qmark="",
                amark="",
                style=custom_style,
            ).execute()

        if was_active:
            self.start(resume_text)
        return value

    def prompt_fuzzy(
        self,
        prompt: str,
        choices: list[str],
        default: str | None = None,
        required_flag: str | None = None,
        **kwargs,
    ) -> str:
        from frappe_manager.exceptions import NonInteractiveError

        if not self.is_interactive():
            if required_flag:
                raise NonInteractiveError(
                    f"Cannot prompt in non-interactive mode: {prompt}",
                    suggestions=[f"Provide: {required_flag}"],
                )
            if default is None:
                raise NonInteractiveError(
                    f"Cannot prompt in non-interactive mode: {prompt}",
                    suggestions=["Run without --non-interactive to enable prompts"],
                )
            return default

        if self._is_interactive:
            from InquirerPy import inquirer

            # Pause the live region only if WE own an active spinner; resume is
            # symmetric -- a prompt with no spinner running must not birth one.
            was_active = self._spinner_active
            resume_text = self._current_text or "Working"
            self.spinner.update()
            if was_active:
                self.live.stop()

            qmark = kwargs.pop("qmark", "🤔")
            amark = kwargs.pop("amark", "🤔")
            vi_mode = kwargs.pop("vi_mode", True)
            mandatory = kwargs.pop("mandatory", True)

            value = inquirer.fuzzy(
                message=prompt,
                choices=choices,
                vi_mode=vi_mode,
                mandatory=mandatory,
                qmark=qmark,
                amark=amark,
                **kwargs,
            ).execute()

            if was_active:
                self.start(resume_text)
            return value
        raise NonInteractiveError(
            f"Cannot prompt in non-interactive mode: {prompt}",
            suggestions=["Run without --non-interactive to enable prompts"],
        )

    @property
    def should_stream_docker(self) -> bool:
        # Deliberately not gated on verbosity. The term was inert while `-v` reached nothing, and
        # making `-v` work would have turned it live in the wrong direction: asking for more
        # detail would have switched the live command output off.
        return self._animates and self.is_spinner_active

    def print_data(self, data: Any, **kwargs) -> None:
        self.note_result_emitted()
        self._print_data_impl(data, **kwargs)

    def data_raw(self, text: str) -> None:
        # No markup, no highlighting, no wrapping: this text is copied and piped, so rich must
        # render it byte-for-byte. `soft_wrap` stops the console breaking a long path mid-token.
        self._emit(self.stdout, text, markup=False, highlight=False, soft_wrap=True)

    def relay(self, text: str, *, stream: str = "stdout") -> None:
        # The child's own stream split is preserved: its stdout is fm's stdout, its stderr is
        # fm's stderr. Same no-markup, no-highlight, no-wrap rendering as data_raw -- this text
        # belongs to another program and fm must not reinterpret it.
        #
        # Under `--json` there is no split worth preserving: stdout carries one document, and a
        # child's chatter in front of it is not JSON. Measured on `fmx create --json`, whose
        # result arrived behind 640 lines of yarn and esbuild output.
        console = self.stderr if self.wants_structured_data or stream != "stdout" else self.stdout
        self._emit(console, text, markup=False, highlight=False, soft_wrap=True)

    def _print_data_impl(self, data: Any, **kwargs) -> None:
        import json

        from rich.console import ConsoleRenderable

        from frappe_manager.output_manager.envelope import json_envelope, select_fields

        # Data on stdout, diagnostics on stderr, so `fm info mybench > file` and `... | jq` work.
        # ConsoleRenderable covers Table, Group, Panel, Text, ... -- anything rich can render
        # goes through the console instead of str()'s repr.
        if isinstance(data, ConsoleRenderable):
            self._emit(self.stdout, data)
        elif isinstance(data, (dict, list)):
            # Same no-markup, no-wrap rendering as data_raw: a rich-highlighted or soft-wrapped
            # JSON document is no longer the bytes a parser was handed.
            payload = select_fields(data, self.result_fields) if self._json_results else data
            json_str = json.dumps(json_envelope(payload) if self._json_results else payload, indent=2, default=str)
            self._emit(self.stdout, json_str, markup=False, highlight=False, soft_wrap=True)
        else:
            self._emit(self.stdout, str(data))


PENDING_PARENT_CAP = 5
"""Pending parent rows a tree region shows before its tail collapses to `·  ...and N more
benches`. Past the cap, one row fewer than the cap stays visible, so the hidden count is never
1 and the tail never reads "1 more benches". Flat checklists are exempt: the services tier's
region shows every row, exactly as before trees existed."""


class _RichStepChecklist(StepChecklist):
    """Rows render inside the handler's one Live; frozen rows leave it through `_emit`.

    Frozen output is emitted as `Text`, never a markup string: a step label naming `[build]`
    or `[mariadb]` must reach the operator verbatim (see test_markup_escaping.py).
    """

    def __init__(
        self,
        handler: RichOutputHandler,
        rows: Sequence[tuple[str, str | None] | tuple[str, str | None, Sequence[tuple[str, str | None]]]],
    ) -> None:
        super().__init__(rows)
        self._handler = handler
        self._spinners: dict[tuple[int, int | None], Spinner] = {}

    def region_renderable(self) -> Group:
        """Running rows as live Spinners, pending rows beneath, in declaration order. A running
        parent expands its unfinished children under it (finished ones are already frozen above
        the region); pending parents stay collapsed, and a pending tail past the cap collapses
        to one summary row whose count tracks completion live."""
        entries: list[tuple[bool, Any]] = []
        for parent in range(len(self._rows)):
            key = (parent, None)
            state = self._states[key]
            if state == "running":
                entries.append((False, self._spinner_row(key)))
                for child in range(len(self._children[parent])):
                    child_key = (parent, child)
                    if self._states[child_key] == "running":
                        entries.append((False, self._spinner_row(child_key)))
                    elif self._states[child_key] == "pending" and self._frozen[child_key] is None:
                        entries.append((False, Text(self.frozen_line(child_key))))
            elif state == "pending":
                entries.append((True, Text(self.frozen_line(key))))
        if self.is_tree:
            trailing = 0
            while trailing < len(entries) and entries[-1 - trailing][0]:
                trailing += 1
            if trailing > PENDING_PARENT_CAP:
                shown = PENDING_PARENT_CAP - 1
                hidden = trailing - shown
                entries = entries[: len(entries) - trailing + shown]
                entries.append((True, Text(f" {CHECKLIST_GLYPHS['pending']}  ...and {hidden} more benches")))
        return Group(*(renderable for _, renderable in entries))

    def _spinner_row(self, key: tuple[int, int | None]) -> Padding:
        spinner = self._spinners.get(key)
        if spinner is None:
            # Spinner renders `frame + " " + text`; the leading space in the text and the pad
            # line its label up with the frozen rows' glyph column -- one cell for a parent,
            # three for a child (the two-space tree indent).
            # `_ElapsedSpinner`, so a migration step that runs for minutes shows its own age: the
            # checklist is where the longest waits in fmx live, and a frozen row there is exactly
            # what an operator reads as a stuck migration.
            spinner = self._spinners[key] = _ElapsedSpinner(
                text=Text(" " + self.row_suffix(key)), name="dots", speed=1
            )
        return Padding(spinner, (0, 0, 0, 1 if key[1] is None else 3))

    def _freeze(self, keys: Sequence[tuple[int, int | None]]) -> None:
        if not keys:
            return
        block = Text("\n".join(self.frozen_line(key) for key in keys))
        self._handler._emit(self._handler.stderr, block)  # noqa: SLF001 -- same module; `_emit` IS the one door

    def _refresh(self) -> None:
        self._handler._refresh_region()  # noqa: SLF001 -- same module; the region belongs to the handler

    def _on_close(self) -> None:
        self._handler._close_region(self)  # noqa: SLF001 -- same module; the region belongs to the handler
