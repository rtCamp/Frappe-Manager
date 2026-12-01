"""`fmx --events json` keeps stdout parseable, including when the command line is wrong.

Measured before this held: a missing argument sent the whole help page to stdout -- 26 of 28
lines on `services restart`, 94 of 96 on `ssl add` -- and the stream never said what was wrong,
because the probe deciding whether a run wants machine output matched only the literal `--json`.
"""

import io
import json

import pytest
import typer

from frappe_manager import main as main_module
from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.output_manager.sink_handler import SinkOutputHandler
from frappe_manager.output_manager.sinks import EventSink


def _probe_app() -> typer.Typer:
    """A real typer app, so the help and usage rendering under test is typer's own."""
    app = typer.Typer()

    @app.callback()
    def root(events: str = typer.Option(None, "--events")) -> None: ...

    @app.command()
    def greet(name: str, json_output: bool = typer.Option(False, "--json")) -> None: ...

    return app


def _raise(error: Exception):
    def _run(_app):
        raise error

    return _run


@pytest.fixture
def stream(monkeypatch):
    """The JSONL stream a caller reads, with the global handler writing to it."""
    buffer = io.StringIO()
    handler = SinkOutputHandler(terminal=None, sinks=[EventSink(buffer)])
    monkeypatch.setattr(main_module, "get_global_output_handler", lambda: handler)
    return buffer


@pytest.fixture(autouse=True)
def restore_typer_rendering(monkeypatch):
    """`_render_help_on_stderr` rebinds typer module globals for the life of the process."""
    from typer import rich_utils
    from typer._click import decorators

    monkeypatch.setattr(rich_utils, "_get_rich_console", rich_utils._get_rich_console)
    monkeypatch.setattr(decorators, "echo", decorators.echo)


@pytest.mark.unit
class TestAWrongCommandLine:
    def test_it_becomes_one_error_event_naming_the_help_to_run(self, monkeypatch, stream, capsys):
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "greet"])

        with pytest.raises(SystemExit) as exit_info:
            main_module._run_app(_probe_app())

        assert exit_info.value.code == 2
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        error = next(event for event in events if event["event"] == "error")
        assert "Missing argument" in error["error"]
        assert error["level"] == "error"
        # Click builds the path from argv[0], which is the test runner here; what matters is that
        # the hint names THIS command's help rather than the root's.
        assert error["next"][0].endswith("greet --help'")

    def test_the_class_says_which_mistake_it_was(self, monkeypatch, stream, capsys):
        """Click's own class: every usage error used to report fm's wrapper, so an unknown flag
        and a missing argument were the same value in the one field safe to branch on."""
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "greet", "--nosuch"])

        with pytest.raises(SystemExit):
            main_module._run_app(_probe_app())

        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        error = next(event for event in events if event["event"] == "error")
        assert error["exception"] == "NoSuchOption"

    def test_the_usage_page_never_reaches_stdout(self, monkeypatch, stream, capsys):
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "greet"])

        with pytest.raises(SystemExit):
            main_module._run_app(_probe_app())

        captured = capsys.readouterr()
        assert captured.out == ""

    def test_the_human_path_keeps_clicks_own_rendering(self, monkeypatch, capsys):
        """No machine channel asked for: fm must not touch standalone mode or where help goes."""
        monkeypatch.setattr("sys.argv", ["fmx", "greet"])

        with pytest.raises(SystemExit) as exit_info:
            _probe_app()()

        assert exit_info.value.code == 2
        assert "Usage" in capsys.readouterr().err


@pytest.mark.unit
class TestAnAskedForHelpPage:
    def test_it_goes_to_stderr_so_the_stream_stays_pure(self, monkeypatch, stream, capsys):
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "greet", "--help"])

        main_module._run_app(_probe_app())

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Usage" in captured.err

    def test_every_stdout_line_is_json(self, monkeypatch, stream, capsys):
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "greet", "--help"])

        main_module._run_app(_probe_app())

        for line in stream.getvalue().splitlines():
            json.loads(line)

    def test_the_result_flag_answers_with_the_catalogue_instead(self, monkeypatch, capsys):
        """Under `--json` the help IS the document, so stdout carries data rather than a page."""
        monkeypatch.setattr("sys.argv", ["fmx", "greet", "--json", "--help"])

        main_module._run_app(_probe_app())

        captured = capsys.readouterr()
        assert json.loads(captured.out)["result"]["name"] == "greet"
        assert "Usage" not in captured.out


@pytest.mark.unit
class TestTheErrorEvent:
    def test_the_hint_and_the_class_ride_the_event_and_absence_adds_no_field(self):
        """`next` and the class are what a reader acts on; null fields on every other error are noise."""
        buffer = io.StringIO()
        handler = SinkOutputHandler(terminal=None, sinks=[EventSink(buffer)])

        handler.emit_failure("Missing argument 'BENCH'.", ["Run 'fmx info --help'"], "MissingParameter")
        handler.display_error("Something else failed")

        with_hint, without_hint = (json.loads(line) for line in buffer.getvalue().splitlines())
        assert with_hint["next"] == ["Run 'fmx info --help'"]
        assert with_hint["exception"] == "MissingParameter"
        assert "next" not in without_hint

    def test_a_commands_own_json_still_answers_under_the_stream(self):
        """`--events json` detaches the terminal, and asking it alone whether anyone wanted a
        document answered no -- so every verb built behind that guard emitted nothing, and the
        two flags together lost the result they are meant to compose into."""
        buffer = io.StringIO()
        handler = SinkOutputHandler(terminal=None, sinks=[EventSink(buffer)])
        handler.set_json_results()

        assert handler.wants_structured_data is True

        handler.print_data({"bench": "mybench"})

        event = json.loads(buffer.getvalue().splitlines()[-1])
        assert event["event"] == "result"
        assert event["data"] == {"bench": "mybench"}

    def test_no_envelope_is_printed_into_the_stream(self, monkeypatch, capsys):
        """A command's `--json` makes the handler want structured data, and under `--events json`
        that used to print the ten-line envelope into the middle of a JSONL stream."""
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "restart", "mybench", "--json"])
        handler = SinkOutputHandler(terminal=RichOutputHandler())
        handler.set_json_results()

        assert main_module._emit_json_error(RuntimeError("boom"), handler) is False
        assert capsys.readouterr().out == ""

    def test_a_refusal_does_not_print_an_envelope_into_the_stream_either(self, monkeypatch, stream, capsys):
        """`display_error` plus a bare exit takes its own path; the refusal is already an event."""
        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "domain", "remove", "bad", "--json"])
        handler = SinkOutputHandler(terminal=None, sinks=[EventSink(stream)])
        handler.set_json_results()
        monkeypatch.setattr(main_module, "get_global_output_handler", lambda: handler)
        handler.display_error("mybench/nosuch is not a domain on this bench")

        main_module._emit_refusal_envelope(1)

        assert capsys.readouterr().out == ""
        for line in stream.getvalue().splitlines():
            json.loads(line)

    def test_fms_own_failure_carries_its_recovery_onto_the_stream(self, monkeypatch, stream):
        """It carried only the reason, so one failure was actionable as a `--json` result and a
        dead end as an event -- the reader `--events json` exists for."""
        from frappe_manager.exceptions import FrappeManagerException

        monkeypatch.setattr("sys.argv", ["fmx", "--events", "json", "info", "nosuch"])
        failure = FrappeManagerException("nosuch : Bench not found", suggestions=["Run 'fmx list'"])
        monkeypatch.setattr(main_module, "_run_app", _raise(failure))
        monkeypatch.setattr(main_module.atexit, "register", lambda *a, **k: None)

        with pytest.raises(SystemExit):
            main_module.cli_entrypoint()

        error = next(
            json.loads(line) for line in stream.getvalue().splitlines() if json.loads(line)["event"] == "error"
        )
        assert error["next"] == ["Run 'fmx list'"]
        assert error["exception"] == "FrappeManagerException"
