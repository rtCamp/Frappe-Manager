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


BENCH_STEPS = [
    ("bring admin tools and config up to date", None),
    ("rename the web service", None),
    ("cap the log files", None),
    ("realign compose with the release", None),
    ("republish the site map", None),
]

# The approved parent wording carries the version arrow IN the label (no parentheses); a static
# annotation would wrap it. Parked/busy reasons arrive through `skipped`, like every skip.
TREE_ROWS = [
    ("a.localhost   v0.20.0 -> v1.0.0.dev0", None, BENCH_STEPS),
    ("midswitch", None, BENCH_STEPS),
    ("b.localhost   v0.20.0 -> v1.0.0.dev0", None, BENCH_STEPS),
]


def _tree_handle():
    lines: list[str] = []
    return lines, StepChecklist(TREE_ROWS, lines.append)


class TestTreeFrozenForm:
    """Parent rows with children: children freeze indented, the parent freezes last as summary."""

    def test_child_rows_freeze_indented_two_spaces(self):
        """A child's frozen line carries the two-space tree indent before its glyph."""
        lines, handle = _tree_handle()
        handle.start((0, 0))
        handle.done((0, 0))
        assert lines == ["   ✔  bring admin tools and config up to date"]

    def test_children_freeze_before_their_parent_chronologically(self):
        """The parent line is the bench's summary: it freezes after every child, in run order."""
        lines, handle = _tree_handle()
        for child in range(4):
            handle.start((0, child))
            handle.done((0, child))
        handle.skipped((0, 4), "nothing to do")
        handle.done(0)
        assert [line[:4] for line in lines[:4]] == ["   ✔"] * 4
        assert lines[4] == "   −  republish the site map   (nothing to do)"  # noqa: RUF001 -- U+2212, the skip glyph
        assert lines[5] == " ✔  a.localhost   v0.20.0 -> v1.0.0.dev0"

    def test_a_skipped_parent_with_no_child_driven_freezes_one_line(self):
        """A parked/busy bench keeps the approved one-line form; its never-entered steps stay silent."""
        lines, handle = _tree_handle()
        handle.skipped(1, "parked mid-switch to localhost/midswitch/app:v3")
        assert lines == [" −  midswitch   (parked mid-switch to localhost/midswitch/app:v3)"]  # noqa: RUF001 -- U+2212

    def test_a_failed_bench_backfills_its_never_run_children_before_the_parent(self):
        """A failure mid-bench still leaves a complete transcript: remaining steps freeze as `·` above the ✖ parent."""
        lines, handle = _tree_handle()
        handle.done((0, 0))
        handle.start((0, 1))
        handle.failed((0, 1))
        handle.failed(0)
        glyphs = [line.strip().split()[0] for line in lines]
        assert glyphs == ["✔", "✖", "·", "·", "·", "✖"]
        assert all(line.startswith("   ") for line in lines[:5])
        assert lines[5].startswith(" ✖  a.localhost")

    def test_close_freezes_never_run_children_under_their_parents(self):
        """With no chronology to honor, close prints the remaining plan: parent first, children indented beneath."""
        lines, handle = _tree_handle()
        handle.close()
        assert len(lines) == 3 * (1 + len(BENCH_STEPS))
        for parent in range(3):
            block = lines[parent * 6 : parent * 6 + 6]
            assert block[0].startswith(" ·  ")
            assert [line[:4] for line in block[1:]] == ["   ·"] * 5

    def test_a_childless_parent_freezes_byte_identical_to_the_flat_form(self):
        """Empty-children 3-tuples are the flat checklist: the services tier's output cannot move."""
        flat_lines: list[str] = []
        flat = StepChecklist(ROWS, flat_lines.append)
        tree_lines: list[str] = []
        tree = StepChecklist([(text, annotation, []) for text, annotation in ROWS], tree_lines.append)
        for handle in (flat, tree):
            handle.start(0)
            handle.done(0)
            handle.skipped(1, "nothing to do")
            handle.close()
        assert tree_lines == flat_lines

    def test_child_view_maps_int_indexes_and_its_close_is_a_noop(self):
        """The per-bench drive sees flat int indexes; closing the view never closes the checklist."""
        lines, handle = _tree_handle()
        view = handle.child_view(2)
        view.start(0)
        view.done(0)
        view.skipped(1, "nothing to do")
        view.close()
        handle.done(2)
        assert lines[0] == "   ✔  bring admin tools and config up to date"
        assert "(nothing to do)" in lines[1]
        assert [line[:4] for line in lines[2:5]] == ["   ·"] * 3  # untouched steps backfill first
        assert lines[5].startswith(" ✔  b.localhost")
        handle.close()  # the real close still freezes the untouched benches
        assert any(line.startswith(" ·  a.localhost") for line in lines)

    def test_add_child_appends_mid_run_and_refuses_once_the_parent_is_terminal(self):
        """Undo rows only exist at undo time: they append while the bench is open, never after."""
        lines, handle = _tree_handle()
        view = handle.child_view(0)
        index = view.add("restore bench_config.toml")
        assert index == len(BENCH_STEPS)
        view.start(index)
        view.done(index)
        handle.failed(0)
        assert lines[0] == "   ✔  restore bench_config.toml"
        assert handle.add_child(0, "too late") == -1
        handle.close()
        assert handle.add_child(2, "after close") == -1


class TestTreeRegion:
    """The running bench expands in the region; pending benches stay collapsed behind the cap."""

    def test_a_running_parent_expands_its_unfinished_children(self):
        """Starting a child promotes its bench to a spinner row with the remaining steps under it."""
        handler = _animated_handler()
        handle = handler.step_checklist(
            [
                ("a.localhost", None, [("first step", None), ("second step", None), ("third step", None)]),
                ("b.localhost", None, [("other bench step", None)]),
            ]
        )
        handle.done((0, 0))
        handle.start((0, 1))
        rendered = _render(handler._region.region_renderable())
        assert any(frame in rendered for frame in SPINNER_FRAMES)
        assert "a.localhost" in rendered
        assert "second step" in rendered  # the running child, beside its own spinner frame
        assert "   ·  third step" in rendered  # a pending child, indented under its bench
        assert "first step" not in rendered  # frozen above; the region never repeats it
        assert " ·  b.localhost" in rendered  # collapsed: present without its steps
        assert "other bench step" not in rendered
        handle.close()

    def test_the_pending_tail_collapses_past_the_cap_and_its_count_tracks_completion(self):
        """On a 20-bench host the region stays short, and the summary count falls as benches finish."""
        handler = _animated_handler()
        rows = [(f"bench{i:02}.localhost", None, [("step", None)]) for i in range(20)]
        handle = handler.step_checklist(rows)
        handle.done(0)
        handle.start(1)
        rendered = _render(handler._region.region_renderable())
        assert "...and 14 more benches" in rendered
        assert "bench05" in rendered
        assert "bench06" not in rendered
        handle.done(1)
        handle.start(2)
        assert "...and 13 more benches" in _render(handler._region.region_renderable())
        handle.close()

    def test_the_tail_never_hides_fewer_than_two_benches(self):
        """Five waiting benches all show; the tail appears at six and swallows at least two."""
        handler = _animated_handler()
        rows = [(f"bench{i}.localhost", None, [("step", None)]) for i in range(7)]
        handle = handler.step_checklist(rows)
        handle.start(0)
        rendered = _render(handler._region.region_renderable())  # six waiting: tail hides two
        assert "...and 2 more benches" in rendered
        assert "bench4" in rendered
        handle.done(0)
        handle.start(1)
        rendered = _render(handler._region.region_renderable())  # five waiting: no tail at all
        assert "more benches" not in rendered
        assert "bench6" in rendered
        handle.close()

    def test_a_flat_region_never_collapses(self):
        """The cap is a tree behavior: the services tier's region shows every row, as always."""
        handler = _animated_handler()
        handle = handler.step_checklist([(f"row {i}", None) for i in range(20)])
        handle.start(0)
        rendered = _render(handler._region.region_renderable())
        assert "more benches" not in rendered
        assert "row 19" in rendered
        handle.close()

    def test_existing_calls_print_above_an_open_tree_region_in_emission_order(self):
        """The open-region ordering invariant survives nesting: frozen child rows and prints interleave chronologically."""
        handler = _animated_handler()
        handle = handler.step_checklist(TREE_ROWS)
        handle.done((0, 0))
        handler.effect("alpha-marker")
        handle.done((0, 1))
        handler.print("beta-marker")
        handle.done(0)
        handle.close()
        output = _stderr(handler)
        positions = [
            output.index("   ✔  bring admin tools"),
            output.index("alpha-marker"),
            output.index("   ✔  rename the web service"),
            output.index("beta-marker"),
            output.index(" ✔  a.localhost"),
        ]
        assert positions == sorted(positions)


class TestTreeOtherHandlers:
    """Degradation holds for trees: every frozen line is printed once, recorded, and forwarded."""

    def test_non_animated_prints_each_frozen_child_line_once_indented(self):
        handler = _handler(interactive=False)
        handle = handler.step_checklist(TREE_ROWS)
        handle.start((0, 0))
        handle.done((0, 0))
        handle.done(0)
        output = _stderr(handler)
        assert output.count("   ✔  bring admin tools and config up to date") == 1
        handle.close()

    def test_sink_records_child_rows_and_forwards_the_tree(self):
        class Collect:
            def __init__(self):
                self.records = []

            def emit(self, record):
                self.records.append(record)

        sink = Collect()
        terminal = _handler(interactive=False)
        output = SinkOutputHandler(terminal=terminal, sinks=[sink])
        handle = output.step_checklist(TREE_ROWS)
        handle.done((0, 0))
        handle.add_child(0, "restore bench_config.toml")
        handle.done((0, len(BENCH_STEPS)))
        handle.done(0)
        handle.close()
        frozen = [record.text for record in sink.records if record.kind == "print"]
        assert frozen[0] == "   ✔  bring admin tools and config up to date"
        assert "   ✔  restore bench_config.toml" in frozen
        assert "   ✔  restore bench_config.toml" in _stderr(terminal)  # add_child reached the forward too

    def test_silent_handler_accepts_a_tree(self):
        handle = SilentOutputHandler().step_checklist(TREE_ROWS)
        handle.start((0, 0))
        handle.done((0, 0))
        handle.child_view(0).done(1)
        handle.done(0)
        handle.close()


class TestMarkupEscapedLabels:
    def test_escaped_brackets_freeze_without_the_backslash(self):
        """A does text written for markup surfaces ('\\[schema]') freezes as plain '[schema]': no renderer shows the escape."""
        lines: list[str] = []
        checklist = StepChecklist([(r"rename \[migration_state] to \[schema]", None)], emit_line=lines.append)
        checklist.done(0)
        checklist.close()
        assert "[migration_state]" in lines[0] and "\\" not in lines[0]

    def test_unescaped_brackets_pass_through_untouched(self):
        """A label never written for markup keeps its brackets: the decoder only fires on the escape."""
        lines: list[str] = []
        checklist = StepChecklist([("keep [raw] brackets", None)], emit_line=lines.append)
        checklist.done(0)
        checklist.close()
        assert "keep [raw] brackets" in lines[0]
