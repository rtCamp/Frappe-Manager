"""`finalize_success` is reached ONLY on total success; that is the one safe place to run a
migration's post-success housekeeping (e.g. compressing a bulky pre-upgrade backup), since
nothing after it still needs the rollback ladder such housekeeping would otherwise feed.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migration_error_handler import MigrationErrorHandler


def _executor(migrations, global_services_need_migration=False):
    executor = MagicMock()
    executor.migrations = migrations
    executor.global_services_need_migration = global_services_need_migration
    return executor


def test_every_selected_migration_gets_its_post_success_hook():
    migrations = [MagicMock(), MagicMock()]
    handler = MigrationErrorHandler(_executor(migrations))

    handler.finalize_success()

    for migration in migrations:
        migration.on_migration_success.assert_called_once()


def test_the_hook_runs_even_when_the_services_tier_was_not_part_of_the_run():
    """A bench-only run never stamps the host ledger, but a bench-tier migration may still have
    its own post-success work to do."""
    migration = MagicMock()
    handler = MigrationErrorHandler(_executor([migration], global_services_need_migration=False))

    handler.finalize_success()

    migration.on_migration_success.assert_called_once()
