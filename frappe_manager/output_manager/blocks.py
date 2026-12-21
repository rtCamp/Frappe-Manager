"""The shapes fmx is allowed to say, so a command names WHAT happened and never how it reads.

Five hundred callsites each wrote their own sentence, which is why every style sweep found the
same faults one instance at a time: a trailing full stop here, a gerund opening there, a value
printed before its label, a hint with no command in it. Punctuation, order and colour are decided
once, here, and a command passes facts.

The vocabulary is taken from what the callsites actually say, not invented:

``row``       a line in a plan or an inventory: an action and the thing it acts on.
``total``     the summary line under rows.
``aborted``   the operator said no, or a guard refused: what was NOT done.
``hint``      the command to run next, which is the only part of advice worth printing.
``fact``      a named value (a path, a URL, an image) outside a card.

``effect`` and ``change_head`` stay on the handler: they are the step channel, not a block.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from frappe_manager.output_manager.base import OutputHandler

# Rows line up under each other, so the action column is padded to a common width. 11 is the
# widest action in use (`volume rm`, `session`, `backup dir`) plus a space.
_ACTION_WIDTH = 11


def row(output: OutputHandler, action: str, target: str, *, indent: str = "  ") -> None:
    """One plan or inventory line: `rm          fm__shop__nginx`."""
    output.print(f"{action:<{_ACTION_WIDTH}} {target}", emoji_code="", prefix=indent)


def total(output: OutputHandler, label: str, value: str) -> None:
    """The summary line under a run of rows, aligned with their action column."""
    output.print(f"{label:<{_ACTION_WIDTH}} {value}", emoji_code="")


def aborted(output: OutputHandler, what_is_untouched: str = "nothing touched") -> None:
    """The operator declined, or a guard refused: say what was NOT done, never just 'Cancelled'.

    One phrasing everywhere. Five callsites said `Cancelled`, three `Aborted; nothing touched`
    and the rest something of their own, for the identical event.
    """
    output.print(f"Aborted; {what_is_untouched}", emoji_code=":x:")


def hint(output: OutputHandler, command: str, because: str | None = None) -> None:
    """The next command to run, and at most one clause saying why.

    The command comes FIRST: advice whose runnable part is buried at the end of a sentence is
    read as prose and not copied.
    """
    text = f"Run '{command}'" if not command.startswith("Run ") else command
    output.print(f"{text}{f' -- {because}' if because else ''}", emoji_code=":information:")


def fact(output: OutputHandler, label: str, value: str) -> None:
    """A named value outside a card: a path, a URL, an image reference."""
    output.print(f"{label}: {value}", emoji_code="")
