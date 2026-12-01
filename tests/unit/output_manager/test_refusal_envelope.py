"""A command that refuses with `display_error` plus a bare exit still answers a `--json` run.

That path reaches neither the usage-error branch nor the exception handlers, so stdout was empty
and the caller had an exit code and no reason -- measured on `fmx domain remove` with a bad
address and on a `fmx restart` whose site check failed.
"""

import json

import pytest

from frappe_manager import main as main_module
from frappe_manager.output_manager.rich_output import RichOutputHandler


def _printed(handler, code: int) -> list[str]:
    lines: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(main_module, "get_global_output_handler", lambda: handler)
        patch.setattr("builtins.print", lambda *args, **kwargs: lines.append(args[0]))
        main_module._emit_refusal_envelope(code)
    return lines


@pytest.mark.unit
class TestABareRefusal:
    def test_the_reason_reaches_stdout_as_an_envelope(self):
        handler = RichOutputHandler()
        handler.set_json_results()
        handler.note_refusal("fmx domain remove takes one address")

        envelope = json.loads(_printed(handler, 2)[0])

        assert envelope["ok"] is False
        assert envelope["error"] == "fmx domain remove takes one address"
        assert envelope["exit_code"] == 2

    def test_markup_never_reaches_the_parser(self):
        handler = RichOutputHandler()
        handler.set_json_results()
        handler.note_refusal("[fm.info][bold]mysite :[/bold][/fm.info] not running")

        envelope = json.loads(_printed(handler, 1)[0])

        assert envelope["error"] == "mysite : not running"

    def test_a_command_that_already_answered_is_not_answered_twice(self):
        """The result is the answer; a late envelope would put two documents on one stdout."""
        handler = RichOutputHandler()
        handler.set_json_results()
        handler.note_refusal("something went wrong")
        handler.note_result_emitted()

        assert _printed(handler, 1) == []

    def test_a_success_says_nothing(self):
        handler = RichOutputHandler()
        handler.set_json_results()
        handler.note_refusal("a warning shown earlier")

        assert _printed(handler, 0) == []

    def test_without_the_flag_nothing_is_printed(self):
        """A person already read the refusal on stderr; a JSON document would be noise."""
        handler = RichOutputHandler()
        handler.note_refusal("fmx domain remove takes one address")

        assert _printed(handler, 2) == []
