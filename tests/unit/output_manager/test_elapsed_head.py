import io
import time

from rich.console import Console
from rich.text import Text

from frappe_manager.output_manager.rich_output import RichOutputHandler, _ElapsedSpinner


def _frame(spinner: _ElapsedSpinner) -> str:
    console = Console(file=io.StringIO(), width=100, force_terminal=True)
    console.print(spinner.render(time.monotonic()))
    return console.file.getvalue().strip()


def test_short_step_shows_no_counter():
    """A step that finishes quickly stays a plain head: a counter on every line is noise."""
    spinner = _ElapsedSpinner(text=Text("Stopping bench services"), name="dots2")
    spinner.restart_clock()

    assert "·" not in _frame(spinner)


def test_long_step_grows_a_counter_and_names_its_limit():
    """Past the threshold the head carries elapsed time and the bound it will give up at, so a
    long wait is distinguishable from a hang."""
    spinner = _ElapsedSpinner(text=Text("Draining RQ workers"), name="dots2")
    spinner.restart_clock("120s")
    spinner.head_started_at -= 18

    assert "Draining RQ workers · 18s/120s" in _frame(spinner)


def test_step_without_a_known_limit_shows_elapsed_only():
    """Not every wait has a deadline to quote; those still show elapsed rather than nothing."""
    spinner = _ElapsedSpinner(text=Text("Stopping bench services"), name="dots2")
    spinner.restart_clock()
    spinner.head_started_at -= 9

    assert "Stopping bench services · 9s" in _frame(spinner)


def test_each_head_times_itself(monkeypatch):
    """The counter measures the CURRENT step, not the whole command: a new head restarts it, or
    every later step would inherit the first one's age."""
    handler = RichOutputHandler()
    monkeypatch.setattr(type(handler), "_is_interactive", property(lambda self: True))
    handler.start("Stopping shop", limit="120s")
    handler.spinner.head_started_at -= 30

    handler.change_head("Stopping bench services", limit="10s each")

    assert handler.spinner.head_limit == "10s each"
    assert "·" not in _frame(handler.spinner)
