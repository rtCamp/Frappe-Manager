"""The `data_raw` channel: a command's own result as exact bytes, on stdout, through the handler.

The channel exists because call sites reaching for `typer.echo` wrote straight past the stream
contract, the file log and the --events stream -- which is how `fm --events json domain list` came to emit
lines that are not JSON into its own JSONL stream.
"""

import io
import json
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.output_manager.sink_handler import SinkOutputHandler
from frappe_manager.output_manager.sinks import EventSink


@pytest.mark.unit
class TestDataRawIsVerbatimOnStdout:
    def test_text_reaches_stdout_not_stderr(self):
        """Data is the caller's result, so it must survive `fm ... > file` and `| jq`."""
        output = RichOutputHandler()
        output.stdout = Console(file=io.StringIO())
        output.stderr = Console(file=io.StringIO())

        output.data_raw("mybench.localhost  primary")

        assert "mybench.localhost  primary" in output.stdout.file.getvalue()
        assert output.stderr.file.getvalue() == ""

    def test_markup_is_not_interpreted(self):
        """A relayed value containing `[INFO]` renders as nothing when rich markup is on."""
        output = RichOutputHandler()
        output.stdout = Console(file=io.StringIO())

        output.data_raw("[INFO] /srv/bench/site")

        assert "[INFO] /srv/bench/site" in output.stdout.file.getvalue()

    def test_a_long_path_is_not_broken_across_lines(self):
        """A wrapped path is a corrupted path once it is copied out of the terminal."""
        path = "/home/frappe/frappe/sites/" + "a" * 120 + "/workspace/frappe-bench"
        output = RichOutputHandler()
        output.stdout = Console(file=io.StringIO(), width=80)

        output.data_raw(path)

        assert path in output.stdout.file.getvalue().replace("\n", "")
        assert path in [line.strip() for line in output.stdout.file.getvalue().splitlines()]


@pytest.mark.unit
class TestRelayUnderAResultFlag:
    def test_a_childs_stdout_moves_to_stderr_so_the_document_is_alone(self):
        """Measured on `fmx create --json`: 640 lines of yarn and esbuild landed in front of the
        result, because a relayed line otherwise keeps the child's own stream split."""
        output = RichOutputHandler()
        output.stdout = Console(file=io.StringIO())
        output.stderr = Console(file=io.StringIO())
        output.set_json_results()

        output.relay("=> yarn install v1.22.22")

        assert output.stdout.file.getvalue() == ""
        assert "yarn install" in output.stderr.file.getvalue()

    def test_without_the_flag_the_split_is_preserved(self):
        """A person watching a build wants the child's stdout on stdout."""
        output = RichOutputHandler()
        output.stdout = Console(file=io.StringIO())
        output.stderr = Console(file=io.StringIO())

        output.relay("=> yarn install v1.22.22")

        assert "yarn install" in output.stdout.file.getvalue()


@pytest.mark.unit
class TestDataRawReachesEveryDestination:
    def test_json_mode_emits_one_parseable_event(self):
        """In --events json the JSONL stream owns stdout; a raw write there corrupts it."""
        stream = io.StringIO()
        output = SinkOutputHandler(terminal=None, sinks=[EventSink(stream)])

        output.data_raw("mybench.localhost  primary")

        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        event = json.loads(lines[0])
        assert event["event"] == "result"
        assert event["text"] == "mybench.localhost  primary"

    def test_the_live_handler_forwards_to_its_terminal(self):
        """The channel exists so a result reaches EVERY surface; a handler that keeps it from the
        terminal is the same hole the old wrapper had with emit_exit."""
        terminal = MagicMock()
        output = SinkOutputHandler(terminal=terminal, sinks=[])

        output.data_raw("mybench.localhost  primary")

        terminal.data_raw.assert_called_once_with("mybench.localhost  primary")
