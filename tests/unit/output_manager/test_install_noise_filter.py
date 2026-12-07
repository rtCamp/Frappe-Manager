"""Frappe's own `traceback.print_stack()` + "Error in query:" noise (operator decision, 7
December 2026): `bench new-site`/`install-app`/`migrate` print a ~70-line stack that reads
exactly like a crash every time a query runs against a table that does not exist yet. It is
harmless -- the command's own exit code says whether anything actually failed -- so it is held
back from the screen unless the operator asked for `-v`, while every line still reaches fm.log
and a failure still shows everything.

Real samples: CI job /tmp/j4/146445019218.log ~1409-1479 (B11, MariaDB) and
/tmp/j4/146445019378.log around its line 1219 (X7, Postgres).
"""

from unittest.mock import patch

import pytest

from frappe_manager.output_manager.install_noise import InstallNoiseFilter
from frappe_manager.output_manager.rich_output import RichOutputHandler

MARIADB_NOISE = [
    '  File "<frozen runpy>", line 203, in _run_module_as_main',
    '  File "<frozen runpy>", line 88, in _run_code',
    '  File "/workspace/frappe-bench/apps/frappe/frappe/utils/bench_helper.py", line 186, in <module>',
    "    main()",
    '  File "/workspace/frappe-bench/apps/frappe/frappe/database/database.py", line 373, in sql',
    "    traceback.print_stack()",
    "Error in query:",
    "('SELECT `module`,`custom`,`is_tree` FROM `tabDocType` WHERE `name`=%(param1)s ORDER BY "
    "`creation` DESC LIMIT 1', {'param1': 'System Settings'})",
]

POSTGRES_NOISE = [
    '  File "<frozen runpy>", line 203, in _run_module_as_main',
    '  File "<frozen runpy>", line 88, in _run_code',
    '  File "/workspace/frappe-bench/apps/frappe/frappe/database/postgres/database.py", line 249, in sql',
    "    return super().sql(modify_query(query), modify_values(values), *args, **kwargs)",
    '  File "/workspace/frappe-bench/apps/frappe/frappe/database/database.py", line 314, in sql',
    "    traceback.print_stack()",
    "Error in query:",
    'relation "tabDefaultValue" does not exist',
    'LINE 1: SELECT "defkey","defvalue" FROM "tabDefaultValue" WHERE "par...',
    "                                        ^",
]

REAL_EXCEPTION_TRACEBACK = [
    "Traceback (most recent call last):",
    '  File "foo.py", line 1, in <module>',
    "    bar()",
    '  File "foo.py", line 2, in bar',
    '    raise ValueError("boom")',
    "ValueError: boom",
]


def _run(block: list[str], *, surround: bool = True) -> list[str]:
    noise_filter = InstallNoiseFilter()
    lines = ["before", *block, "after"] if surround else block
    shown: list[str] = []
    for line in lines:
        shown.extend(line for _source, line in noise_filter.feed("stderr", line))
    shown.extend(line for _source, line in noise_filter.flush())
    return shown


class TestInstallNoiseFilterShape:
    def test_mariadb_block_is_dropped_entirely(self):
        assert _run(MARIADB_NOISE) == ["before", "after"]

    def test_postgres_block_is_dropped_entirely(self):
        assert _run(POSTGRES_NOISE) == ["before", "after"]

    def test_real_exception_traceback_passes_through_unchanged(self):
        assert _run(REAL_EXCEPTION_TRACEBACK) == ["before", *REAL_EXCEPTION_TRACEBACK, "after"]

    def test_frame_sequence_without_print_stack_terminal_passes_through(self):
        """Some other stack ending normally (no `traceback.print_stack()` body, no 'Traceback'
        header either) is still never swallowed -- only the exact shape is."""
        block = [
            '  File "a.py", line 1, in <module>',
            "    do_thing()",
            '  File "a.py", line 2, in do_thing',
            "    1 / 0",
            "ZeroDivisionError: division by zero",
        ]
        assert _run(block) == ["before", *block, "after"]

    def test_print_stack_not_followed_by_error_in_query_passes_through(self):
        """`traceback.print_stack()` as the literal body line but anything other than the exact
        'Error in query:' label next: not the known-safe shape, so shown unchanged."""
        block = [
            '  File "a.py", line 1, in <module>',
            "    traceback.print_stack()",
            "Something else entirely",
        ]
        assert _run(block) == ["before", *block, "after"]

    def test_unterminated_block_at_end_of_stream_is_flushed_not_dropped(self):
        """The stream ending mid-candidate (no trailing 'after') must not lose content: only a
        FULLY matched shape is ever discarded."""
        block = MARIADB_NOISE[:-1]  # cut right before the closing SQL-tuple line
        assert _run(block, surround=False) == block

    def test_postgres_block_without_caret_passes_through(self):
        """Message + LINE marker but no caret line: not the exact shape, shown unchanged."""
        block = [*POSTGRES_NOISE[:-1], "not a caret line"]
        assert _run(block, surround=False) == block

    def test_source_tag_is_preserved_through_buffering(self):
        noise_filter = InstallNoiseFilter()
        shown = []
        for line in ["before", *MARIADB_NOISE, "after"]:
            shown.extend(noise_filter.feed("stderr", line))
        shown.extend(noise_filter.flush())
        assert [source for source, _ in shown] == ["stderr", "stderr"]


def _handler(*, verbose: bool) -> RichOutputHandler:
    handler = RichOutputHandler()
    handler._interactive = False  # the plain (non-animated) branch, same as a CI/non-TTY run
    handler.verbose = verbose
    return handler


def _printed_lines(mock_console) -> list[str]:
    return [call.args[0] for call in mock_console.call_args_list]


class TestLiveLinesHidesNoiseFromTheScreen:
    def test_noise_block_never_reaches_the_screen_by_default(self):
        handler = _handler(verbose=False)
        data = iter(
            [("stderr", (line + "\n").encode()) for line in ["before", *MARIADB_NOISE, "after"]],
        )

        with patch.object(handler.stderr, "print") as mock_stderr:
            handler.live_lines(data, stdout=False, stderr=True)

        printed = _printed_lines(mock_stderr)
        assert any("before" in p for p in printed)
        assert any("after" in p for p in printed)
        assert not any("Error in query" in p for p in printed)
        assert not any("print_stack" in p for p in printed)

    def test_verbose_shows_the_noise_block(self):
        handler = _handler(verbose=True)
        data = iter(
            [("stderr", (line + "\n").encode()) for line in ["before", *MARIADB_NOISE, "after"]],
        )

        with patch.object(handler.stderr, "print") as mock_stderr:
            handler.live_lines(data, stdout=False, stderr=True)

        printed = "\n".join(_printed_lines(mock_stderr))
        assert "Error in query" in printed
        assert "traceback.print_stack()" in printed

    def test_real_exception_traceback_always_reaches_the_screen(self):
        handler = _handler(verbose=False)
        data = iter(
            [("stderr", (line + "\n").encode()) for line in ["before", *REAL_EXCEPTION_TRACEBACK, "after"]],
        )

        with patch.object(handler.stderr, "print") as mock_stderr:
            handler.live_lines(data, stdout=False, stderr=True)

        printed = "\n".join(_printed_lines(mock_stderr))
        assert "Traceback (most recent call last):" in printed
        assert "ValueError: boom" in printed

    def test_unterminated_noise_candidate_is_shown_when_stream_ends(self):
        """A block cut short by the stream ending (no closing SQL-error line) must still reach
        the screen: flush() on exhaustion, not silent loss."""
        handler = _handler(verbose=False)
        block = MARIADB_NOISE[:-1]
        data = iter([("stderr", (line + "\n").encode()) for line in block])

        with patch.object(handler.stderr, "print") as mock_stderr:
            handler.live_lines(data, stdout=False, stderr=True)

        printed = "\n".join(_printed_lines(mock_stderr))
        assert "traceback.print_stack()" in printed


class TestNonZeroExitShowsFullCapturedOutput:
    """The noise filter only ever changes the live SCREEN. The accumulator a failed command's
    exception reads from (`stream_stdout_and_stderr`) builds `combined`/`stdout`/`stderr` from
    the raw stream, upstream of -- and never passed through -- the display filter, so a real
    failure's error output always carries the noise block too."""

    def test_failing_command_output_includes_the_noise_block_unfiltered(self):
        from frappe_manager.docker.docker_exceptions import DockerException
        from frappe_manager.utils.docker import stream_stdout_and_stderr

        # A quoted heredoc delimiter disables ALL shell interpretation of the body (the real
        # lines carry backticks and quotes that would otherwise trigger command substitution).
        script = "cat <<'NOISE_EOF' 1>&2\n" + "\n".join(MARIADB_NOISE) + "\nNOISE_EOF\n"
        script += "echo boom 1>&2\nexit 1\n"

        with pytest.raises(DockerException) as exc_info:
            list(stream_stdout_and_stderr(["/bin/sh", "-c", script]))

        combined = "\n".join(exc_info.value.output.combined)
        assert "Error in query:" in combined
        assert "traceback.print_stack()" in combined
        assert exc_info.value.output.exit_code == 1
