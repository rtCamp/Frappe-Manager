"""A global option typed after the command says where it belongs.

Measured on two blind agent trials: both lost a call to `fmx CMD --non-interactive`, because a
global is only global BEFORE the command and click's refusal says only that it does not exist.
"""

import pytest
import typer

from frappe_manager import main as main_module


def _probe_app() -> typer.Typer:
    """A real typer app: the option resolution under test is click's own, not a stand-in."""
    app = typer.Typer()

    @app.callback()
    def root(non_interactive: bool = typer.Option(False, "--non-interactive")) -> None: ...

    @app.command()
    def greet(name: str, loud: bool = typer.Option(False, "--loud")) -> None: ...

    return app


def _message(app, argv: list[str]) -> str:
    """What the operator reads, rendered through the error's own formatter."""
    from typer._click.exceptions import UsageError
    from typer.main import get_command

    main_module._teach_misplaced_globals()
    try:
        get_command(app).main(argv, standalone_mode=False)
    except UsageError as error:
        return error.format_message()
    raise AssertionError("expected a usage error")


@pytest.fixture(autouse=True)
def restore_the_patched_class():
    """The hint is patched onto the exception CLASS, which outlives one test."""
    from typer._click.exceptions import NoSuchOption

    original = NoSuchOption.format_message
    yield
    NoSuchOption.format_message = original


@pytest.mark.unit
class TestAGlobalOptionTypedAfterTheCommand:
    def test_the_message_says_it_is_global_and_where_it_goes(self):
        app = _probe_app()

        message = _message(app, ["greet", "bob", "--non-interactive"])

        assert "No such option: --non-interactive" in message
        assert "--non-interactive is a global option" in message
        assert "fmx --non-interactive greet" in message

    def test_an_option_that_exists_nowhere_keeps_its_plain_message(self):
        """The hint claims the option exists one level up; saying that of a typo would mislead."""
        app = _probe_app()

        message = _message(app, ["greet", "bob", "--nosuch"])

        assert message.strip() == "No such option: --nosuch"

    def test_teaching_twice_does_not_stack_the_hint(self):
        """The patch lands on a class that outlives one invocation."""
        app = _probe_app()
        main_module._teach_misplaced_globals()

        message = _message(app, ["greet", "bob", "--non-interactive"])

        assert message.count("is a global option") == 1


@pytest.mark.unit
class TestTheHintReachesAParser:
    def test_the_json_error_carries_it_before_the_help_hint(self, monkeypatch, capsys):
        """An agent reads `next` to decide what to run; the fix it needs must be the first entry."""
        import json

        from frappe_manager.output_manager.rich_output import RichOutputHandler
        from frappe_manager.output_manager.sink_handler import SinkOutputHandler

        app = _probe_app()
        handler = SinkOutputHandler(terminal=RichOutputHandler())
        handler.set_json_results()
        monkeypatch.setattr("sys.argv", ["fmx", "greet", "bob", "--non-interactive"])
        monkeypatch.setattr(main_module, "get_global_output_handler", lambda: handler)
        monkeypatch.setattr(main_module, "_argv_asks_for_json", lambda: True)
        monkeypatch.setattr(main_module, "_argv_asks_for_help", lambda: False)

        with pytest.raises(SystemExit):
            main_module._run_app(app)

        envelope = json.loads(capsys.readouterr().out)
        assert envelope["error_type"] == "NoSuchOption"
        assert "--non-interactive is a global option" in envelope["next"][0]
        assert envelope["next"][1].endswith("--help'")
