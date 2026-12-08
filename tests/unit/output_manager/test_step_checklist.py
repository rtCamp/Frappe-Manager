"""The step checklist: every row freezes to one plain line per outcome, above the live region.

The migration checklist is a claim about what ran. Its rules: a terminal transition
(done/skipped/failed) freezes its row the moment it happens; the minus glyph always carries a
reason, because a no-op shown as `✔` claims work that never happened; whatever never ran freezes
as `·` at close, so the transcript is complete after a failure and a dry run is the same
checklist with no transitions; and everything printed through the existing calls lands ABOVE
the region, in order.
"""

import re
from io import StringIO

from rich.console import Console
from rich.live import Live

from frappe_manager.output_manager.base import CHECKLIST_GLYPHS, StepChecklist
from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.output_manager.silent_output import SilentOutputHandler
from frappe_manager.output_manager.sink_handler import SinkOutputHandler
from frappe_manager.output_manager.theme import build_theme

ROWS = [
    ("back up fmx's own configuration", None),
    ("move the engine to the pinned tag", "one-way: the datadir is upgraded in place"),
    ("rename the shared services", None),
]

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def _handler(*, interactive: bool) -> RichOutputHandler:
    handler = RichOutputHandler()
    handler._interactive = interactive  # direct: set_interactive_mode takes a NON-interactive flag
    handler.stderr = Console(file=StringIO(), theme=build_theme(), force_terminal=interactive, width=200)
    handler.stdout = Console(file=StringIO(), theme=build_theme(), force_terminal=interactive, width=200)
    return handler


def _animated_handler() -> RichOutputHandler:
    handler = _handler(interactive=True)
    # The Live built in __init__ points at the singleton console; rebind it to the test console.
    handler.live = Live(handler.spinner, console=handler.stderr, transient=True, auto_refresh=False)
    return handler


def _stderr(handler: RichOutputHandler) -> str:
    return ANSI.sub("", handler.stderr.file.getvalue())


def _render(renderable) -> str:
    buffer = StringIO()
    Console(file=buffer, width=200, no_color=True, highlight=False, theme=build_theme()).print(renderable)
    return buffer.getvalue()


class TestFrozenLineForm:
    """The line format itself, independent of any renderer."""

    def _lines_and_handle(self):
        lines: list[str] = []
        return lines, StepChecklist(ROWS, lines.append)

    def test_done_renders_its_glyph(self):
        """A completed row freezes as `✔` the moment `done` is reported."""
        lines, handle = self._lines_and_handle()
        handle.start(0)
        handle.done(0)
        assert lines == [" ✔  back up fmx's own configuration"]

    def test_skipped_always_carries_its_reason(self):
        """The minus glyph never stands alone: the reason rides the row in parentheses."""
        lines, handle = self._lines_and_handle()
        handle.skipped(2, "nothing to do")
        assert lines == [" −  rename the shared services   (nothing to do)"]  # noqa: RUF001 -- U+2212, the skip glyph

    def test_failed_renders_its_glyph_and_keeps_the_annotation(self):
        """A failed row freezes as `✖` and keeps its static annotation."""
        lines, handle = self._lines_and_handle()
        handle.start(1)
        handle.failed(1)
        assert lines == [" ✖  move the engine to the pinned tag   (one-way: the datadir is upgraded in place)"]

    def test_close_freezes_what_never_ran_as_pending(self):
        """A dry run is the same checklist with no transitions: close prints every row as `·`."""
        lines, handle = self._lines_and_handle()
        handle.close()
        assert [line[:4] for line in lines] == [" ·  "] * len(ROWS)
        assert "one-way: the datadir is upgraded in place" in lines[1]

    def test_every_row_freezes_exactly_once(self):
        """A failure mid-run still yields a complete transcript: one line per row, in order."""
        lines, handle = self._lines_and_handle()
        handle.done(0)
        handle.start(1)
        handle.failed(1)
        handle.close()
        glyphs = [line.strip().split()[0] for line in lines]
        assert glyphs == ["✔", "✖", "·"]

    def test_close_is_idempotent_and_ends_the_display(self):
        """A second close emits nothing, and transitions after close change nothing."""
        lines, handle = self._lines_and_handle()
        handle.close()
        frozen = list(lines)
        handle.close()
        handle.done(0)
        handle.skipped(1, "nothing to do")
        assert lines == frozen

    def test_redriving_a_row_freezes_once_per_outcome(self):
        """A per-bench step reports start/done per pass; a repeated outcome prints nothing new."""
        lines, handle = self._lines_and_handle()
        handle.start(0)
        handle.done(0)
        handle.start(0)
        handle.done(0)
        handle.done(99)  # out of range: ignored, not raised
        assert lines == [" ✔  back up fmx's own configuration"]

    def test_a_changed_outcome_freezes_a_second_line(self):
        """`✔` then `✖` on a later pass is new truth: both lines stand, the last one wins."""
        lines, handle = self._lines_and_handle()
        handle.done(0)
        handle.start(0)
        handle.failed(0)
        handle.close()
        assert lines[0].startswith(" ✔  back up")
        assert lines[1].startswith(" ✖  back up")
        assert not any(line.startswith(" ·  back up") for line in lines)

    def test_skipped_glyph_is_a_minus_sign_not_a_checkmark(self):
        """The B149 lie guard: skipped has its own glyph, distinct from done."""
        assert CHECKLIST_GLYPHS["skipped"] == "−"  # noqa: RUF001 -- pinning U+2212 exactly
        assert CHECKLIST_GLYPHS["skipped"] != CHECKLIST_GLYPHS["done"]


class TestNonAnimatedDegradation:
    """Without animation each transition prints its frozen line once; nothing repaints."""

    def test_transitions_print_one_frozen_line_each(self):
        handler = _handler(interactive=False)
        handle = handler.step_checklist(ROWS)
        handle.start(0)
        assert _stderr(handler) == ""  # running has no frozen form; only terminal states print
        handle.done(0)
        handle.skipped(2, "nothing to do")
        handle.close()
        lines = [line for line in _stderr(handler).splitlines() if line.strip()]
        assert lines[0].startswith(" ✔  back up")
        assert "(nothing to do)" in lines[1]
        assert lines[2].startswith(" ·  move the engine")
        assert len(lines) == 3

    def test_frozen_lines_follow_json_stderr_routing(self):
        """Under `--json` stdout carries one document; checklist rows stay on stderr."""
        handler = _handler(interactive=False)
        handler.set_json_results(True)
        handle = handler.step_checklist(ROWS)
        handle.done(0)
        handle.close()
        assert "✔" in _stderr(handler)
        assert handler.stdout.file.getvalue() == ""

    def test_a_bracketed_label_survives_rich(self):
        """Rows are emitted as Text, never markup: `[build]` must reach the operator verbatim."""
        handler = _handler(interactive=False)
        handle = handler.step_checklist([("apply the [build] pin to [mariadb]", None)])
        handle.done(0)
        handle.close()
        assert "apply the [build] pin to [mariadb]" in _stderr(handler)


class TestAnimatedRegion:
    """The checklist rides the handler's one Live; nothing the handler already does drops it."""

    def test_done_rows_freeze_above_as_plain_text(self):
        """Frozen rows leave the region through `_emit` and persist in the scrollback."""
        handler = _animated_handler()
        handle = handler.step_checklist(ROWS)
        handle.start(0)
        handle.done(0)
        handle.close()
        assert " ✔  back up fmx's own configuration" in _stderr(handler)

    def test_existing_calls_print_above_the_region_in_emission_order(self):
        """`print`/`effect`/`warning` keep their names and land above the open region, in order."""
        handler = _animated_handler()
        handle = handler.step_checklist(ROWS)
        handle.done(0)
        handler.print("alpha-marker")
        handler.effect("beta-marker")
        handler.warning("gamma-marker")
        handle.done(1)
        handle.close()
        output = _stderr(handler)
        positions = [
            output.index(" ✔  back up"),
            output.index("alpha-marker"),
            output.index("beta-marker"),
            output.index("gamma-marker"),
            output.index(" ✔  move the engine"),
        ]
        assert positions == sorted(positions)

    def test_change_head_while_open_does_not_drop_the_region(self):
        """A step's own spinner text repaints beside the checklist, never instead of it."""
        handler = _animated_handler()
        handle = handler.step_checklist(ROWS)
        handle.start(0)
        handler.start("step detail")
        handler.change_head("deeper detail")
        assert handler._region is handle
        rendered = _render(handler._live_renderable())
        assert "back up fmx's own configuration" in rendered  # the running row
        assert "rename the shared services" in rendered  # a pending row
        assert "deeper detail" in rendered  # the head, below the checklist
        handler.stop()
        handle.close()

    def test_running_row_renders_as_a_live_spinner(self):
        """The running glyph is a spinner frame, not a frozen character."""
        handler = _animated_handler()
        handle = handler.step_checklist(ROWS)
        handle.start(1)
        rendered = _render(handler._region.region_renderable())
        assert any(frame in rendered for frame in SPINNER_FRAMES)
        assert "move the engine to the pinned tag" in rendered
        assert "✔" not in rendered
        handle.close()

    def test_inner_spinner_stop_keeps_the_live_alive_until_close(self):
        """`stop()` ends the step's spinner; only `close()` ends the region's Live."""
        handler = _animated_handler()
        handle = handler.step_checklist(ROWS)
        handler.start("step detail")
        handler.stop()
        assert handler.live.is_started
        handle.close()
        assert not handler.live.is_started
        handle.close()  # idempotent after the Live is gone
        assert handler._region is None


class TestOtherHandlers:
    """Swapping the handler changes rendering, never whether transitions are recorded."""

    def test_sink_handler_records_every_transition_for_the_file(self):
        class Collect:
            def __init__(self):
                self.records = []

            def emit(self, record):
                self.records.append(record)

        sink = Collect()
        output = SinkOutputHandler(terminal=None, sinks=[sink])
        handle = output.step_checklist(ROWS)
        handle.done(0)
        handle.skipped(2, "nothing to do")
        handle.close()
        frozen = [record.text for record in sink.records if record.kind == "print"]
        assert len(frozen) == 3
        assert frozen[0].startswith(" ✔  ")
        assert "(nothing to do)" in frozen[1]

    def test_sink_handler_forwards_to_its_terminal(self):
        terminal = _handler(interactive=False)
        output = SinkOutputHandler(terminal=terminal, sinks=[])
        handle = output.step_checklist(ROWS)
        handle.done(0)
        handle.close()
        assert " ✔  back up fmx's own configuration" in _stderr(terminal)

    def test_silent_handler_stays_silent_but_functional(self):
        handle = SilentOutputHandler().step_checklist(ROWS)
        handle.start(0)
        handle.done(0)
        handle.close()
        handle.close()
