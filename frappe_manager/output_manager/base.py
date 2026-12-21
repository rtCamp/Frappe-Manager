"""
Base interface for output handling.

This abstract base class defines the contract that all output handlers must implement,
allowing business logic to be independent of the presentation layer.
"""

import os
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from typing import Any

CI_ENVIRONMENT_VARIABLES = (
    "CI",
    "CONTINUOUS_INTEGRATION",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "TEAMCITY_VERSION",
    "JENKINS_URL",
)
"""Set by a CI runner. `CI` alone is not enough: not every runner sets it."""


def running_in_ci() -> bool:
    """Whether a CI runner is driving fm, which no `isatty` check can answer.

    A runner commonly allocates a pty and then writes nothing to it, and that is
    INDISTINGUISHABLE from a human reading a menu: both are a terminal with no bytes yet. So a
    prompt waits for an answer that cannot arrive, and the job hangs until something outside kills
    it. `ssh -tt host fm info < /dev/null` is the same shape. The environment is the only honest
    signal, because the terminal has none to give.

    An explicit falsey value means NOT ci: some tooling exports `CI=false` to say exactly that, and
    reading mere presence would make fm unpromptable for anyone who does.
    """
    return any(os.environ.get(name, "").strip().lower() not in ("", "0", "false") for name in CI_ENVIRONMENT_VARIABLES)


CHECKLIST_GLYPHS = {
    "pending": "·",
    "done": "✔",
    "skipped": "−",  # noqa: RUF001 -- U+2212, the approved skip glyph; a hyphen reads as a list bullet
    "failed": "✖",
}
"""The skip glyph is U+2212 MINUS SIGN, its own glyph on purpose: a no-op rendered as the done
checkmark claims work that never happened (the B149 lie), so a skipped row always shows the
minus plus its reason."""


type ChecklistIndex = int | tuple[int, int | None]
"""A top-level row by int; a child by `(parent, child)`. `(parent, None)` is the parent itself."""


def plain_label(text: str) -> str:
    """Step labels are written for markup surfaces (the plan card renders them through rich),
    so literal brackets arrive escaped as `\\[`. Every checklist surface is plain text; decode
    once at intake so no renderer or result document ever shows the backslash. Only labels
    carrying the escape are decoded: an unescaped `[word]` was never written for markup, and
    `Text.from_markup` would eat it as a style tag."""
    if "\\[" not in text:
        return text
    from rich.text import Text

    return Text.from_markup(text).plain


class StepChecklist:
    """A step checklist where every row freezes to one plain line per OUTCOME.

    This frozen form is the default every handler shares: `done`/`skipped`/`failed` print their
    row the moment they happen, and `close()` prints whatever never reached a terminal state as
    pending -- so the transcript carries every row in declaration order whether the run finished,
    failed midway, or was a dry run that opened and closed without running anything. There is
    deliberately no state behind this display: it renders what the caller reports and persists
    nothing, so "already done?" stays a question answered from disk, never from a ledger.

    A row may carry children (a bench and its per-bench steps): declare it as a 3-tuple
    `(label, annotation, children)` and address a child as `(parent, child)`. Children freeze
    indented two spaces, each ABOVE its parent's line as it completes -- chronological and
    append-only, interleaved with the run's own effect lines -- and the parent freezes last,
    carrying the bench's outcome glyph as the summary beneath its own steps. A flat list is the
    degenerate tree and renders exactly as it always has.

    A row may be driven again (a step that runs once per bench reports start/done per pass).
    The scrollback is append-only, so "last signal wins" renders as: `start` re-opens the row in
    the live region, a repeat of an outcome already frozen prints nothing, and a DIFFERENT
    outcome (`✔` then `✖` on a later pass) freezes a second line, because that is new truth the
    operator must see.

    Transitions are display, not control flow: an out-of-range index or a transition after close
    is ignored rather than raised, because aborting a live migration over a rendering slip would
    be worse than a stale row.
    """

    def __init__(
        self,
        rows: "Sequence[tuple[str, str | None] | tuple[str, str | None, Sequence[tuple[str, str | None]]]]",
        emit_line: "Callable[[str], None] | None" = None,
        forward: "StepChecklist | None" = None,
    ) -> None:
        self._rows: list[tuple[str, str | None]] = []
        self._children: list[list[tuple[str, str | None]]] = []
        for row in rows:
            self._rows.append((plain_label(row[0]), row[1]))
            self._children.append(
                [(plain_label(text), annotation) for text, annotation in row[2]] if len(row) > 2 else []
            )
        self._states: dict[tuple[int, int | None], str] = dict.fromkeys(self._keys(), "pending")
        self._frozen: dict[tuple[int, int | None], str | None] = dict.fromkeys(self._keys())
        self._reasons: dict[tuple[int, int | None], str | None] = dict.fromkeys(self._keys())
        self._emit_line = emit_line
        self._forward = forward
        self._closed = False

    @property
    def is_tree(self) -> bool:
        return any(self._children)

    def _keys(self):
        for parent in range(len(self._rows)):
            yield (parent, None)
            for child in range(len(self._children[parent])):
                yield (parent, child)

    def _key(self, index: ChecklistIndex) -> "tuple[int, int | None] | None":
        if isinstance(index, tuple):
            if len(index) != 2:
                return None
            parent, child = index
        else:
            parent, child = index, None
        if not 0 <= parent < len(self._rows):
            return None
        if child is not None and not 0 <= child < len(self._children[parent]):
            return None
        return (parent, child)

    def child_view(self, parent: int) -> "ChecklistChildView":
        """This checklist scoped to one parent's children, int-indexed -- so the per-bench run
        can reuse the same drive machinery the flat services tier uses, unchanged."""
        return ChecklistChildView(self, parent)

    def add_child(self, parent: int, text: str, annotation: str | None = None) -> int:
        """Append a child under `parent` mid-run and return its index -- for rows whose labels
        only exist once execution reaches them (what a failed bench's undo actually restores).
        Ignored (returns -1) after close or once the parent is terminal: a closed sub-list has
        already frozen its summary line, and a row nothing can ever drive would freeze as a `·`
        lie at close."""
        key = self._key(parent)
        if self._closed or key is None or key[1] is not None or self._frozen[key] is not None:
            return -1
        self._children[key[0]].append((plain_label(text), annotation))
        child_key = (key[0], len(self._children[key[0]]) - 1)
        self._states[child_key] = "pending"
        self._frozen[child_key] = None
        self._reasons[child_key] = None
        self._refresh()
        if self._forward is not None:
            self._forward.add_child(parent, text, annotation)
        return child_key[1]

    def row_suffix(self, index: ChecklistIndex) -> str:
        """The row without its glyph: label, static annotation, then any skip reason."""
        key = self._key(index)
        parent, child = key
        text, annotation = self._rows[parent] if child is None else self._children[parent][child]
        parts = [text]
        if annotation:
            parts.append(f"({annotation})")
        if self._reasons[key]:
            parts.append(f"({self._reasons[key]})")
        return "   ".join(parts)

    def frozen_line(self, index: ChecklistIndex) -> str:
        key = self._key(index)
        glyph = CHECKLIST_GLYPHS.get(self._states[key], CHECKLIST_GLYPHS["pending"])
        indent = "" if key[1] is None else "  "
        return f"{indent} {glyph}  {self.row_suffix(key)}"

    def start(self, index: ChecklistIndex) -> None:
        key = self._key(index)
        if self._closed or key is None:
            return
        self._states[key] = "running"
        parent, child = key
        if child is not None and self._states[(parent, None)] == "pending":
            # A child starting means its bench is underway: promote the parent so the region
            # expands even if the wiring never starts the parent row itself.
            self._states[(parent, None)] = "running"
        self._refresh()
        if self._forward is not None:
            self._forward.start(index)

    def done(self, index: ChecklistIndex) -> None:
        if self._finish(index, "done") and self._forward is not None:
            self._forward.done(index)

    def skipped(self, index: ChecklistIndex, reason: str) -> None:
        if self._finish(index, "skipped", reason) and self._forward is not None:
            self._forward.skipped(index, reason)

    def failed(self, index: ChecklistIndex) -> None:
        if self._finish(index, "failed") and self._forward is not None:
            self._forward.failed(index)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Never-run rows freeze parent-first, children indented beneath: with no chronology to
        # honor they read as the remaining plan, where a mid-run freeze reads as a log.
        leftover = []
        for parent in range(len(self._rows)):
            for key in [(parent, None)] + [(parent, child) for child in range(len(self._children[parent]))]:
                if self._frozen[key] is None:
                    self._states[key] = "pending"
                    leftover.append(key)
        self._freeze(leftover)
        if self._forward is not None:
            self._forward.close()
        self._on_close()

    def _finish(self, index: ChecklistIndex, state: str, reason: str | None = None) -> bool:
        key = self._key(index)
        if self._closed or key is None:
            return False
        if reason:
            self._reasons[key] = reason
        self._states[key] = state
        if self._frozen[key] != state:
            parent, child = key
            if child is None:
                self._resolve_children(parent)
            self._frozen[key] = state
            self._freeze([key])
        self._refresh()
        return True

    def _resolve_children(self, parent: int) -> None:
        """A parent's terminal transition closes its sub-list, children first. Children that
        never ran freeze as `·` only when a sibling DID run (a failure mid-bench still leaves a
        complete transcript); a bench skipped outright (parked, busy) keeps its one approved
        line -- its steps were never entered, and five `·` rows under every parked bench would
        bury the reason the operator actually needs."""
        keys = [(parent, child) for child in range(len(self._children[parent]))]
        unfrozen = [key for key in keys if self._frozen[key] is None]
        if not unfrozen:
            return
        touched = any(self._frozen[key] is not None or self._states[key] != "pending" for key in keys)
        for key in unfrozen:
            self._states[key] = "pending"
            self._frozen[key] = "pending"
        if touched:
            self._freeze(unfrozen)

    def _freeze(self, keys: "Sequence[tuple[int, int | None]]") -> None:
        if self._emit_line is None:
            return
        for key in keys:
            self._emit_line(self.frozen_line(key))

    def _refresh(self) -> None:
        """Animated renderers repaint their live region here; the frozen default has none."""

    def _on_close(self) -> None:
        """Animated renderers tear their live region down here; the frozen default has none."""


class ChecklistChildView:
    """One parent's children behind the four flat transition methods.

    `close()` is a deliberate no-op: the view spans one bench inside a still-open checklist,
    and leftover children are the parent's own terminal transition to resolve.
    """

    def __init__(self, checklist: StepChecklist, parent: int) -> None:
        self._checklist = checklist
        self._parent = parent

    def start(self, index: int) -> None:
        self._checklist.start((self._parent, index))

    def done(self, index: int) -> None:
        self._checklist.done((self._parent, index))

    def skipped(self, index: int, reason: str) -> None:
        self._checklist.skipped((self._parent, index), reason)

    def failed(self, index: int) -> None:
        self._checklist.failed((self._parent, index))

    def add(self, text: str, annotation: str | None = None) -> int:
        return self._checklist.add_child(self._parent, text, annotation)

    def close(self) -> None:
        pass


class OutputHandler(ABC):
    """
    Abstract base class for handling output in business logic.

    This interface provides a unified API for different output mechanisms
    (CLI, API, testing, etc.) without coupling business logic to any specific
    presentation layer.
    """

    def __init__(self, verbose: bool = False):
        """
        Initialize output handler with verbosity settings.

        Args:
            verbose: Show info level messages (equivalent to verbosity 1)
        """
        self.verbosity: int = 1 if verbose else 0
        self.progress_mode: str = "auto"
        self.result_fields: list[str] | None = None
        self._spinner_active = False
        self._current_text: str | None = None

        self._interactive: bool | None = None  # None = not initialized
        self._tty_available: bool = sys.stdin.isatty() and sys.stdout.isatty() and not running_in_ci()

    @property
    def verbose(self) -> bool:
        """True once the operator has asked for more than results and warnings.

        A property, not a field: the handler is built before the command line is parsed, so the
        level can only arrive later, through `set_verbosity`. Storing a bool at construction is
        what made `-v` reach nothing -- the renderer kept the default forever.
        """
        return self.verbosity > 0

    @verbose.setter
    def verbose(self, value: bool) -> None:
        self.verbosity = 1 if value else 0

    def set_verbosity(self, level: int) -> None:
        """0 results and warnings, 1 effects (`-v`), 2 reasoning (`-vv`)."""
        self.verbosity = level

    def set_progress_mode(self, mode: "str") -> None:
        """`auto`, `plain` or `none`. Separate from verbosity: this is HOW progress is drawn, not
        how much is said, and the two were conflated while terminal sniffing was the only answer."""
        self.progress_mode = mode

    def set_result_fields(self, fields: list[str] | None) -> None:
        """Names a `--json` result is trimmed to. Empty means the whole record."""
        self.result_fields = fields or None

    @abstractmethod
    def start(self, text: str, limit: str | None = None) -> None:
        """
        Start a new operation with a status message.

        Args:
            text: The initial status message to display
        """
        self._spinner_active = True
        self._current_text = text

    @abstractmethod
    def change_head(self, text: str, style: str | None = None, limit: str | None = None) -> None:
        """
        Update the current operation status message.

        Args:
            text: The new status message
            style: Optional style hint (implementation-specific)
        """

    @abstractmethod
    def update_head(self, text: str, limit: str | None = None) -> None:
        """
        Update the head text (similar to change_head but with different semantics).

        Args:
            text: The new head text
        """

    @abstractmethod
    def stop(self) -> None:
        """
        Stop the current operation status display.
        """
        self._spinner_active = False

    @abstractmethod
    def print(self, text: str, emoji_code: str = ":zap:", prefix: str | None = None, **kwargs) -> None:
        """
        Print a message.

        Args:
            text: The message to print
            emoji_code: Optional emoji code (implementation-specific)
            prefix: Optional prefix for the message
            **kwargs: Additional implementation-specific arguments
        """

    @abstractmethod
    def effect(self, text: str, changed: bool = True, emoji_code: str = ":zap:", **kwargs) -> None:
        """A mutation fm made (or deliberately didn't), typed for `--events json`.

        Renders identically to `print` -- same emoji, same style -- so nothing on screen
        changes; only the event stream tells the two apart. A method rather than a `print`
        kwarg on purpose: the name makes the classification visible in a diff. `changed=False`
        is for a deliberate non-change a watcher still needs ("left schema as it is").
        """

    @abstractmethod
    def debug(self, text: str, emoji_code: str = ":bug:", **kwargs) -> None:
        """
        Display debug message (only shown if verbose=True).

        Args:
            text: Debug message
            emoji_code: Optional emoji code
            **kwargs: Additional implementation-specific arguments
        """

    @abstractmethod
    def info(self, text: str, emoji_code: str = ":information:", **kwargs) -> None:
        """
        Display info message (only shown if verbose=True).

        Args:
            text: Info message
            emoji_code: Optional emoji code
            **kwargs: Additional implementation-specific arguments
        """

    @abstractmethod
    def display_error(self, text: str, emoji_code: str = ":no_entry:") -> None:
        """
        Report a failure. This is the ONLY way to report one -- it never raises.

        A call site that must stop after reporting raises immediately afterward, in its own
        code: `display_error(...)` then `raise typer.Exit(N)`. That keeps the decision to stop
        visible at the call site instead of hidden inside the handler.
        """

    @abstractmethod
    def error(self, text: str, exception: Exception, emoji_code: str = ":no_entry:") -> None:
        """
        Re-raise a CAUGHT exception after logging its traceback to fm.log.

        Reserved for a call site holding a genuine caught exception whose detail is worth
        keeping. `typer.Exit` carries no traceback, so passing one here is control flow
        wearing an error's clothes -- use display_error() + a visible `raise` for that instead.

        Raises:
            Exception: always re-raises `exception`.
        """

    @abstractmethod
    def warning(self, text: str, emoji_code: str = ":warning:") -> None:
        """
        Display a warning message.

        Args:
            text: The warning message
            emoji_code: Optional emoji code (implementation-specific)
        """

    def step_checklist(
        self, rows: "Sequence[tuple[str, str | None] | tuple[str, str | None, Sequence[tuple[str, str | None]]]]"
    ) -> StepChecklist:
        """A live step checklist; this default renders only its frozen lines.

        Rows are `(label, annotation|None)`, both bare text: the renderer supplies glyphs and
        parentheses. A row declared as a 3-tuple carries children -- a bench and its per-bench
        steps -- addressed as `(parent, child)`. Each terminal transition goes through `print`,
        so a handler with no live region (and anything logging through one) still records every
        transition, one plain line each, in the order they happened.
        """
        return StepChecklist(rows, self._checklist_line)

    def step_noop(self, step: str, reason: str | None = None) -> None:  # noqa: B027 -- deliberately concrete: display is the checklist's job
        """A step that ran its check and found nothing to do. Display already happened -- the
        checklist froze the skip row -- so the default is a no-op; the sink facade overrides this
        to put the fact on the event stream, where a skipped step would otherwise be invisible."""

    def _checklist_line(self, line: str) -> None:
        self.print(line, emoji_code="")

    @abstractmethod
    def live_lines(
        self,
        data: Iterable[tuple[str, bytes]],
        stdout: bool = True,
        stderr: bool = True,
        lines: int = 4,
        padding: tuple[int, int, int, int] = (0, 0, 0, 2),
        stop_string: str | None = None,
        log_prefix: str = "=>",
        line_filters: "Sequence[str] | None" = None,
    ) -> None:
        """
        Display live streaming output from a process.

        Args:
            data: Iterable yielding (source, line) tuples where source is "stdout" or "stderr"
            stdout: Whether to display stdout lines
            stderr: Whether to display stderr lines
            lines: Maximum number of lines to display
            padding: Padding around displayed lines (top, right, bottom, left)
            stop_string: String that stops display when found
            log_prefix: Prefix for each line
        """

    @abstractmethod
    def update_live(self, renderable: Any = None, padding: tuple[int, int, int, int] = (0, 0, 0, 0)) -> None:
        """
        Update the live display with new content.

        Args:
            renderable: Content to display (implementation-specific)
            padding: Padding around content (top, right, bottom, left)
        """

    def set_interactive_mode(self, non_interactive_flag: bool) -> None:
        """
        Set interactive mode from global --non-interactive flag and TTY detection.

        This implements priority level 2 & 3 of the interactive mode system:
        - Priority 1 (the command's --yes flag) handled in prompt_ask()
        - Priority 2: Global --non-interactive flag (this method)
        - Priority 3: Auto-detect TTY (fallback)

        Args:
            non_interactive_flag: True if --non-interactive was passed
        """
        if non_interactive_flag:
            self._interactive = False
        else:
            self._interactive = self._tty_available

    def is_interactive(self) -> bool:
        """
        Check if prompts should be shown.

        Returns:
            True if interactive mode is enabled (prompts allowed)
        """
        if self._interactive is None:
            return self._tty_available
        return self._interactive

    @abstractmethod
    def prompt_ask(
        self,
        prompt: str = "",
        choices: list | None = None,
        default: str | None = None,
        force_yes: bool = False,
        required_flag: str | None = None,
        **kwargs,
    ) -> str:
        """
        Prompt the user for input with 3-level priority system.

        Priority system:
        1. If force_yes=True → return "yes" (the command's --yes flag; --force is never a prompt bypass)
        2. If not interactive → return default or raise NonInteractiveError
        3. Else → show prompt (interactive mode)

        Args:
            prompt: Question to ask the user
            choices: List of valid choices (optional)
            default: Default value if non-interactive (required for non-interactive)
            force_yes: Force "yes" response (the command's --yes flag)
            required_flag: Flag name to suggest in error message (e.g., "--yes")
                          If set and non-interactive, raises NonInteractiveError with this suggestion
            **kwargs: Implementation-specific prompt arguments

        Returns:
            The user's input as a string

        Raises:
            NonInteractiveError: If non-interactive and no default provided, or if required_flag is set
        """

    @abstractmethod
    def prompt_fuzzy(
        self,
        prompt: str,
        choices: list[str],
        default: str | None = None,
        required_flag: str | None = None,
        **kwargs,
    ) -> str:
        """
        Prompt the user with fuzzy search selection (respects interactive mode).

        Uses same priority system as prompt_ask():
        1. If not interactive → return default or raise NonInteractiveError
        2. Else → show fuzzy search prompt (interactive mode)

        Args:
            prompt: Message to display to user
            choices: List of options for fuzzy search
            default: Default value if non-interactive (optional)
            required_flag: Flag name to suggest in error message (e.g., "bench_name positional argument")
                          If set and non-interactive, raises NonInteractiveError with this suggestion
            **kwargs: Implementation-specific fuzzy prompt arguments (vi_mode, qmark, etc.)

        Returns:
            Selected choice as string

        Raises:
            NonInteractiveError: If non-interactive and no default provided, or if required_flag is set
        """

    @property
    def is_spinner_active(self) -> bool:
        return self._spinner_active

    @property
    @abstractmethod
    def should_stream_docker(self) -> bool:
        """
        Determine if docker output should be streamed based on output context.

        Returns True when docker operations should stream their output (e.g., spinner active in TTY),
        False when operations should run quietly with no intermediate output.

        Returns:
            bool: True to stream docker output, False to suppress it
        """

    _json_results: bool = False

    # What a `--json` run must answer with when a command refuses through `display_error` plus a
    # bare exit: that path never reaches the envelope, so stdout was empty and the caller got an
    # exit code with no reason. Measured on `fmx domain remove` and on a failed `fmx restart`.
    _last_refusal: str | None = None
    _result_emitted: bool = False

    def note_refusal(self, text: str) -> None:
        self._last_refusal = text

    def note_result_emitted(self) -> None:
        self._result_emitted = True

    @property
    def last_refusal(self) -> str | None:
        return self._last_refusal

    @property
    def result_emitted(self) -> bool:
        return self._result_emitted

    def set_json_results(self, enabled: bool = True) -> None:
        """Ask this handler for a command's RESULT as JSON on stdout (a command's own `--json`).

        Distinct from `fm --events json`, which replaces rendering wholesale with an event
        stream. This only changes what `print_data` emits; prose keeps going to stderr, so
        stdout stays parseable without silencing anything.
        """
        self._json_results = enabled

    @property
    def wants_structured_data(self) -> bool:
        """Whether the active handler wants raw data instead of a rendered card.

        A call site holding a rich card it already built for a human (e.g.
        `site_manager/modules/bench_info.py`, which has no `ctx` to consult) needs to ask,
        right where it decides what to hand `print_data`, whether the active handler would
        rather receive the underlying data instead.
        """
        return self._json_results

    @abstractmethod
    def print_data(self, data: Any, **kwargs) -> None:
        """
        Print structured data to stdout (pipeable).

        Use for data that users want to pipe or process:
        - Tables (fm list)
        - JSON output
        - Query results

        Args:
            data: Data to print
            **kwargs: Format-specific options
        """

    def data_raw(self, text: str) -> None:
        """A command's own result as EXACT bytes, one call per line, on stdout.

        The channel for copy targets and pipeable text: paths, hostnames, JSON dumps. Rich must
        not touch these -- a table cell truncates or folds a long path, and markup eats anything
        shaped like `[INFO]` -- which is why call sites used to reach for `typer.echo` and so
        wrote straight past the stream contract, the file log and the --events stream. Use
        `print_data` when the result is a structure fm renders, and this when it is text the
        caller will copy or pipe.
        """
        self.print_data(text)

    def relay(self, text: str, *, stream: str = "stdout") -> None:
        """One line of ANOTHER program's output, passed through verbatim.

        Distinct from `data_raw`, which is fm's own result: a relayed line keeps the child's own
        stdout/stderr split, and rich must not touch it -- a docker log containing `[INFO]` is
        not markup, and a colourised path is not a path any more. Call sites used to reach for
        `print()` here, which wrote past the file log and the --events stream, and (because rich
        redirects both streams while a spinner runs) landed on stderr or stdout depending on
        whether a spinner happened to be active.
        """
        self.data_raw(text)

    @contextmanager
    def handoff(self):
        """Release the terminal for a child process that takes it over.

        For `os.execvp` and inherited-stdio subprocesses: fm is about to stop existing, or stop
        drawing, so the spinner must be torn down and the cursor restored FIRST. `fm compose`
        exec'd docker with the live spinner still running and left the cursor hidden.
        """
        self.stop()
        yield

