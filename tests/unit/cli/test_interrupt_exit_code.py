"""An interrupt exits 130 everywhere, not just on `fmx ngrok`.

`_run_app` used to give up standalone mode only for a machine-readable run; the human path took
click's own standalone `Abort` handler, which hardcodes exit 1. Standalone mode is given up on
both paths now so this module can catch `Abort` itself and answer 130 on either one. `--json`
must also still answer one parseable document on an interrupt rather than leaving stdout empty
with just an exit code.
"""

import json

import pytest

from frappe_manager.output_manager import set_global_output_handler

pytestmark = pytest.mark.unit


class _Machine:
    wants_structured_data = True
    result_emitted = False

    def note_result_emitted(self):
        self.result_emitted = True

    def stop(self):
        pass


class _AbortingCommand:
    """Stands in for `get_command(app)` on the machine-readable path: `main()` behaves like
    typer's own does with `standalone_mode=False` -- an `Abort` escapes as itself instead of
    becoming `sys.exit(1)`."""

    rich_markup_mode = None

    def main(self, standalone_mode: bool = True):
        from typer.exceptions import Abort

        assert standalone_mode is False
        raise Abort()


def _aborting_app(**kwargs):
    """Stands in for `app` on the human path: `_run_app` calls it directly as
    `app(standalone_mode=False)`."""
    from typer.exceptions import Abort

    assert kwargs == {"standalone_mode": False}
    raise Abort()


def test_an_abort_on_the_human_path_exits_130(monkeypatch):
    """Click's own standalone `Abort` handler would exit 1 here; `_run_app` must not delegate
    to it for this exception."""
    from frappe_manager import main as main_module

    monkeypatch.setattr(main_module, "_argv_asks_for_json", lambda: False)
    monkeypatch.setattr(main_module, "_argv_streams_events", lambda: False)

    with pytest.raises(SystemExit) as exc:
        main_module._run_app(_aborting_app)

    assert exc.value.code == 130


def test_an_abort_under_json_exits_130_and_still_answers_one_document(monkeypatch, capsys):
    """A `--json` run must answer one parseable document even on an interrupt -- this used
    to leave stdout empty with no envelope at all."""
    from frappe_manager import main as main_module

    monkeypatch.setattr(main_module, "_argv_asks_for_json", lambda: True)
    monkeypatch.setattr(main_module, "_argv_streams_events", lambda: False)
    monkeypatch.setattr(main_module, "_argv_asks_for_help", lambda: False)
    monkeypatch.setattr("typer.main.get_command", lambda _app: _AbortingCommand())

    set_global_output_handler(_Machine())

    with pytest.raises(SystemExit) as exc:
        main_module._run_app(object())

    assert exc.value.code == 130

    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is False
    assert envelope["exit_code"] == 130
    assert envelope["error_type"] == "Interrupted"


def test_an_abort_under_events_is_streamed_as_an_error_event_not_silence(monkeypatch):
    """`--events json` owns stdout for the JSONL stream; an Abort must reach it as an `error`
    event rather than being swallowed on its way to the plain exit."""
    from frappe_manager import main as main_module

    monkeypatch.setattr(main_module, "_argv_asks_for_json", lambda: False)
    monkeypatch.setattr(main_module, "_argv_streams_events", lambda: True)
    monkeypatch.setattr("typer.main.get_command", lambda _app: _AbortingCommand())

    captured = {}

    class _Stream:
        wants_structured_data = True

        def emit_failure(self, message, next_commands, kind, subject=None, path=None, details=None):
            captured["message"] = message
            captured["kind"] = kind

        def stop(self):
            pass

    set_global_output_handler(_Stream())

    with pytest.raises(SystemExit) as exc:
        main_module._run_app(object())

    assert exc.value.code == 130
    assert captured == {"message": "Interrupted", "kind": "Interrupted"}


def test_a_keyboard_interrupt_returned_as_130_also_exits_130_on_the_human_path(monkeypatch):
    """Typer's own standalone dispatch turns a bare `KeyboardInterrupt` into `Exit(130)` before
    `_run_app` ever sees an exception -- `app(standalone_mode=False)` just returns 130."""
    from frappe_manager import main as main_module

    monkeypatch.setattr(main_module, "_argv_asks_for_json", lambda: False)
    monkeypatch.setattr(main_module, "_argv_streams_events", lambda: False)

    def app(**_kwargs):
        return 130

    with pytest.raises(SystemExit) as exc:
        main_module._run_app(app)

    assert exc.value.code == 130
