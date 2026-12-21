"""Every handler answers `current_head`, because callers read it to put a head back.

The migration's archive steps change the head for a long compression and restore the step's own
afterwards. Only the rich handler carried that attribute, so the same code raised
"'SinkOutputHandler' object has no attribute 'current_head'" the moment output went through a
sink -- which `--events json` always does. Measured: it killed `fmx services migrate` outright
on a CI runner, before any migration work began.
"""

from frappe_manager.output_manager.sink_handler import SinkOutputHandler


def test_a_head_can_be_read_back_and_restored():
    handler = SinkOutputHandler()
    handler.start("Backing up the datadir")

    restore = handler.current_head
    handler.change_head("Compressing the 4.2 GB datadir backup")
    assert handler.current_head == "Compressing the 4.2 GB datadir backup"

    handler.change_head(restore)
    assert handler.current_head == "Backing up the datadir"


def test_a_handler_that_has_shown_nothing_answers_rather_than_raising():
    """`None`, not AttributeError: the attribute existing at all is the contract."""
    assert SinkOutputHandler().current_head is None
