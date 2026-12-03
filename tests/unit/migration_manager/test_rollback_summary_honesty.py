"""The last line of a failed migration is the one an operator reads. It used to print
"v1.0.0 rollback successful" / "Rollback complete" unconditionally -- regardless of what each
migration's `down()` actually managed to put back. These tests pin the three outcomes that line
must now distinguish: everything reverted, something named did not, nothing could be.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migration_error_handler import MigrationErrorHandler
from frappe_manager.migration_manager.migration_orchestrator import MigrationOrchestrator, RollbackSummary
from frappe_manager.migration_manager.version import Version


class FakeMigration:
    """A migration double carrying REAL `rollback_reverted`/`rollback_incomplete` lists, the
    way `MigrationBase`'s own lazy properties would, so `down()` can report a mixed outcome."""

    def __init__(self, version: Version, *, reverted=(), incomplete=()):
        self.version = version
        self.rollback_reverted = list(reverted)
        self.rollback_incomplete = list(incomplete)
        self.down_called = False

    def down(self):
        self.down_called = True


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
