"""The last line of a failed migration is the one an operator reads. It used to print
"v1.0.0 rollback successful" / "Rollback complete" unconditionally -- regardless of what each
migration's `down()` actually managed to put back. These tests pin the three outcomes that line
must now distinguish: everything reverted, something named did not, nothing could be.
"""

from unittest.mock import MagicMock

import pytest
import typer

from frappe_manager.migration_manager.migration_error_handler import MigrationErrorHandler
from frappe_manager.migration_manager.migration_exceptions import TerminalRollbackFailure
from frappe_manager.migration_manager.migration_orchestrator import MigrationOrchestrator, RollbackSummary
from frappe_manager.migration_manager.version import Version


class FakeMigration:
    """A migration double carrying REAL `rollback_reverted`/`rollback_incomplete` lists, the
    way `MigrationBase`'s own lazy properties would, so `down()` can report a mixed outcome."""

    def __init__(self, version: Version, *, reverted=(), incomplete=(), raises=None):
        self.version = version
        self.rollback_reverted = list(reverted)
        self.rollback_incomplete = list(incomplete)
        self.down_called = False
        # Mirrors `MigrationBase.down()`'s own contract: the lists above are still filled in
        # before this raises, the same as a real ladder appending to `rollback_incomplete`
        # ahead of its own `TerminalRollbackFailure`.
        self._raises = raises

    def down(self):
        self.down_called = True
        if self._raises is not None:
            raise self._raises


def _handler(*, undo_stack, rollback_version, prev_version, global_services_need_migration=True):
    executor = MagicMock()
    executor.undo_stack = undo_stack
    executor.rollback_version = rollback_version
    executor.prev_version = prev_version
    executor.global_services_need_migration = global_services_need_migration
    executor.output = MagicMock()
    return MigrationErrorHandler(executor)


def test_rollback_summary_outcome_is_complete_when_nothing_is_incomplete():
    summary = RollbackSummary()
    assert summary.outcome == "complete"
    summary.reverted.append("the services compose file")
    assert summary.outcome == "complete"


def test_rollback_summary_outcome_is_partial_when_something_reverted_and_something_did_not():
    summary = RollbackSummary(reverted=["the services compose file"], incomplete=["the global database"])
    assert summary.outcome == "partial"


def test_rollback_summary_outcome_is_none_when_nothing_reverted_at_all():
    summary = RollbackSummary(incomplete=["the global database", "shop.localhost (not answering)"])
    assert summary.outcome == "none"


def test_orchestrator_rollback_migrations_aggregates_every_migrations_outcome():
    """A multi-migration undo stack: one migration rolls back cleanly, the other leaves the
    database unrestored -- the returned summary must carry BOTH, not just the last one."""
    clean = FakeMigration(Version("0.20.0"), reverted=["the services compose file"])
    dirty = FakeMigration(Version("1.0.0"), reverted=["the services compose file"], incomplete=["the global database"])
    executor = MagicMock()
    executor.rollback_version = Version("0.19.0")
    orchestrator = MigrationOrchestrator(executor)
    orchestrator.undo_stack = [clean, dirty]

    summary = orchestrator.rollback_migrations()

    assert clean.down_called
    assert dirty.down_called
    assert summary.outcome == "partial"
    assert "the global database" in summary.incomplete
    assert summary.reverted.count("the services compose file") == 2


def test_orchestrator_tolerates_a_bare_mock_migration_double():
    """A `Mock()`-based test double (used throughout the existing suite) auto-vivifies
    `rollback_reverted`/`rollback_incomplete` as Mock objects, not lists -- the orchestrator
    must not crash trying to aggregate those, and must treat the run as complete."""
    migration = MagicMock()
    migration.version = Version("0.20.0")
    executor = MagicMock()
    executor.rollback_version = Version("0.19.0")
    orchestrator = MigrationOrchestrator(executor)
    orchestrator.undo_stack = [migration]

    summary = orchestrator.rollback_migrations()

    assert summary.outcome == "complete"


def test_orchestrator_rollback_migrations_finishes_an_older_migration_past_a_terminal_failure():
    """`TerminalRollbackFailure` from a newer migration's `down()` must not abort the loop --
    the summary carries both the pending failure and the older migration's own outcome."""
    older = FakeMigration(Version("0.20.0"), reverted=["the services compose file"])
    newer = FakeMigration(Version("1.0.0"), raises=TerminalRollbackFailure("ladder exhausted"))
    executor = MagicMock()
    executor.rollback_version = Version("0.19.0")
    orchestrator = MigrationOrchestrator(executor)
    orchestrator.undo_stack = [older, newer]

    summary = orchestrator.rollback_migrations()

    assert older.down_called
    assert newer.down_called
    assert summary.pending_failure is not None
    assert summary.pending_failure.messages == ["ladder exhausted"]
    assert "the services compose file" in summary.reverted


def test_orchestrator_rollback_migrations_still_aborts_immediately_on_a_genuine_bug():
    """A non-`TerminalRollbackFailure` exception is an unexpected bug, not an exhausted
    ladder's correct terminal outcome -- the existing abort-the-whole-rollback behavior for
    those must survive: the older migration on the stack is never reached."""
    older = FakeMigration(Version("0.20.0"))
    broken = FakeMigration(Version("1.0.0"), raises=RuntimeError("programming error"))
    executor = MagicMock()
    executor.rollback_version = Version("0.19.0")
    orchestrator = MigrationOrchestrator(executor)
    orchestrator.undo_stack = [older, broken]

    with pytest.raises(RuntimeError):
        orchestrator.rollback_migrations()

    assert broken.down_called
    assert not older.down_called


def test_rollback_all_reports_success_plainly_when_everything_reverted():
    clean = FakeMigration(Version("0.20.0"), reverted=["the services compose file"])
    handler = _handler(undo_stack=[clean], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    handler._rollback_all(show_cli_downgrade_instructions=False)

    handler.executor.output.effect.assert_any_call("Rollback complete", emoji_code="")
    handler.executor.output.display_error.assert_not_called()


def test_rollback_all_names_the_database_when_something_else_reverted_and_it_did_not():
    dirty = FakeMigration(
        Version("1.0.0"),
        reverted=["the services compose file"],
        incomplete=["the global database (no pre-upgrade backup kept)"],
    )
    handler = _handler(undo_stack=[dirty], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    handler._rollback_all(show_cli_downgrade_instructions=False)

    message = handler.executor.output.display_error.call_args_list[0].args[0]
    assert "incomplete" in message
    assert "the global database (no pre-upgrade backup kept)" in message
    assert not any(
        call.args and call.args[0] == "Rollback complete" for call in handler.executor.output.effect.call_args_list
    )


def test_rollback_all_reports_failure_when_nothing_could_be_reverted():
    nothing_reverted = FakeMigration(
        Version("1.0.0"), reverted=[], incomplete=["the global database (no pre-upgrade backup kept)"]
    )
    handler = _handler(undo_stack=[nothing_reverted], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    handler._rollback_all(show_cli_downgrade_instructions=False)

    message = handler.executor.output.display_error.call_args_list[0].args[0]
    assert "failed" in message
    assert "nothing could be restored" in message


def test_rollback_all_displays_an_exhausted_ladders_message_last_and_exits_1():
    """A ladder that raises `TerminalRollbackFailure` must still let the outcome line and the
    CLI downgrade instructions print -- the rest of the unwind -- and only then show its own
    message and exit 1, so that message is the true last thing the operator reads."""
    exhausted = FakeMigration(
        Version("1.0.0"),
        reverted=[],
        incomplete=["the global database engine (ladder exhausted, see below)"],
        raises=TerminalRollbackFailure("Nothing destroyed: recover by hand from X, Y, Z."),
    )
    handler = _handler(undo_stack=[exhausted], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    with pytest.raises(typer.Exit):
        handler._rollback_all(show_cli_downgrade_instructions=True)

    assert exhausted.down_called
    outcome_messages = [c.args[0] for c in handler.executor.output.display_error.call_args_list]
    # The generic outcome line ("Rollback failed: ...") is printed BEFORE the ladder's own
    # detailed message -- the deferred message is the last display_error call, not the first.
    assert "nothing could be restored" in outcome_messages[0]
    assert outcome_messages[-1] == "Nothing destroyed: recover by hand from X, Y, Z."
    assert len(outcome_messages) == 2


def test_rollback_all_still_rolls_back_an_older_migration_after_a_newer_ladder_is_exhausted():
    """Two migrations on the undo stack: the newer one's engine ladder exhausts itself, but
    the older migration still on the stack must not be abandoned -- its own `down()` has
    nothing to do with the engine and must still run."""
    older = FakeMigration(Version("0.20.0"), reverted=["the services compose file"])
    newer = FakeMigration(
        Version("1.0.0"),
        incomplete=["the global database engine (ladder exhausted, see below)"],
        raises=TerminalRollbackFailure("Nothing destroyed: recover by hand."),
    )
    handler = _handler(undo_stack=[older, newer], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    with pytest.raises(typer.Exit):
        handler._rollback_all(show_cli_downgrade_instructions=False)

    assert older.down_called
    assert newer.down_called


def test_rollback_all_keeps_both_terminal_messages_when_the_remaining_unwind_also_fails():
    """A second failure during the same unwind (e.g. the restored stack itself refusing to
    start) must be reported ALONGSIDE the ladder's own outcome, never in place of it."""
    ladder_failure = TerminalRollbackFailure("The datadir ladder exhausted itself at X.")
    stack_failure = TerminalRollbackFailure("The restored global stack would not start.")
    combined = ladder_failure.combine(stack_failure)
    exhausted = FakeMigration(Version("1.0.0"), incomplete=["the global database engine"], raises=combined)
    handler = _handler(undo_stack=[exhausted], rollback_version=Version("0.19.0"), prev_version=Version("0.19.0"))

    with pytest.raises(typer.Exit):
        handler._rollback_all(show_cli_downgrade_instructions=False)

    messages = [c.args[0] for c in handler.executor.output.display_error.call_args_list]
    assert "The datadir ladder exhausted itself at X." in messages
    assert "The restored global stack would not start." in messages
    # The first failure's message is not overwritten by the second's.
    assert messages.index("The datadir ladder exhausted itself at X.") < messages.index(
        "The restored global stack would not start."
    )
