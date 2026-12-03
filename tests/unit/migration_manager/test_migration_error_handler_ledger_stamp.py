"""`MigrationErrorHandler._rollback_all` stamps `[schema].version` to what the rollback it just
ran actually LEFT STANDING, not to the floor `rollback_version` happened to reach on the way
there.

Measured live (fmx E2E case M3): a dev build's `current_version` (`1.0.0.dev0`) sorts BELOW the
release version its own migration targets (`1.0.0`), so one migration completing floats
`rollback_version` up to `current_version` -- and a SECOND migration at that same nominal `1.0.0`
then failing gets undone by `rollback_migrations()` too (its version is still `>` the floor), but
the ledger stamp used the stale, now-inflated `rollback_version` and claimed the host was fully
migrated over a host that had just been rolled all the way back. `fmx migrate all` then read the
services tier as current and ran straight into the bench tier instead of refusing.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migration_error_handler import MigrationErrorHandler
from frappe_manager.migration_manager.version import Version


class FakeMigration:
    """Just enough surface for `rollback_migrations()`: version and down()."""

    def __init__(self, version: Version):
        self.version = version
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


def test_two_migrations_sharing_a_version_both_undone_rewinds_to_prev_version():
    """The exact M3 shape: a real migration (1.0.0) succeeds and floats the floor to
    current_version (1.0.0.dev0, a dev build sorting below its own release); a second
    migration also nominally 1.0.0 then fails. Both get undone -- nothing is left at 1.0.0 --
    so the ledger must read prev_version, not the stale floor."""
    real_migration = FakeMigration(Version("1.0.0"))
    injected_drill = FakeMigration(Version("1.0.0"))
    handler = _handler(
        undo_stack=[real_migration, injected_drill],
        rollback_version=Version("1.0.0.dev0"),  # floored to current_version by the real migration's success
        prev_version=Version("0.20.0"),
    )

    handler._rollback_all(show_cli_downgrade_instructions=False)

    assert real_migration.down_called
    assert injected_drill.down_called
    handler.executor.fm_config_manager.set_system_migration_version.assert_called_once_with(Version("0.20.0"))
    assert handler.executor.rollback_version == Version("0.20.0")


def test_an_earlier_real_step_that_stays_applied_keeps_its_own_version():
    """Partial progress still works: a 0.20.0 step genuinely completes and is NOT undone (its
    version is below the floor), a later 1.0.0 step fails and is undone -- the ledger must stay
    at 0.20.0, matching what rollback_migrations() actually left standing."""
    kept_step = FakeMigration(Version("0.20.0"))
    undone_step = FakeMigration(Version("1.0.0"))
    handler = _handler(
        undo_stack=[kept_step, undone_step],
        rollback_version=Version("0.20.0"),
        prev_version=Version("0.19.0"),
    )

    handler._rollback_all(show_cli_downgrade_instructions=False)

    assert not kept_step.down_called
    assert undone_step.down_called
    handler.executor.fm_config_manager.set_system_migration_version.assert_called_once_with(Version("0.20.0"))


def test_the_first_migration_failing_rewinds_to_prev_version():
    """Nothing ever completed: the floor never advanced past prev_version, and the single
    migration in the stack is undone -- the ledger must read prev_version."""
    only_step = FakeMigration(Version("0.20.0"))
    handler = _handler(
        undo_stack=[only_step],
        rollback_version=Version("0.19.0"),  # never advanced: up() never completed
        prev_version=Version("0.19.0"),
    )

    handler._rollback_all(show_cli_downgrade_instructions=False)

    assert only_step.down_called
    handler.executor.fm_config_manager.set_system_migration_version.assert_called_once_with(Version("0.19.0"))


def test_a_bench_only_run_never_touches_the_host_ledger():
    step = FakeMigration(Version("0.20.0"))
    handler = _handler(
        undo_stack=[step],
        rollback_version=Version("0.19.0"),
        prev_version=Version("0.19.0"),
        global_services_need_migration=False,
    )

    handler._rollback_all(show_cli_downgrade_instructions=False)

    handler.executor.fm_config_manager.set_system_migration_version.assert_not_called()
