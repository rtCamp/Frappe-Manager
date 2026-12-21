"""`MigrationV100._engine_state_snapshot`: the pre/post-upgrade database-state record a
rollback compares (migrate_1_0_0.py, `_rollback_datadir_bind_mount`/`_rollback_engine_volume`).

MariaDB reports `information_schema.tables.table_rows` as SQL NULL for a table whose statistics
were never gathered (just created, or never ANALYZEd), and the mariadb client prints that
literally as "NULL". `int("NULL")` raises `ValueError`, so a real upgrade died here the first
time it hit one. The fix records `None` for it rather than coercing to 0 -- a table nobody has
counted and a table verified empty are different facts, even in a rollback's health check.
"""

from unittest.mock import MagicMock

from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100


def _database_manager(databases: list[str], rows: list[str]):
    manager = MagicMock()
    manager.get_all_databases.return_value = databases
    manager.db_run_query.return_value = MagicMock(stdout=rows)
    return manager


def test_a_null_row_count_is_recorded_as_unknown_not_zero():
    step = MigrationV100(output_handler=MagicMock())
    manager = _database_manager(["app"], ["app\ttabA\t5", "app\ttabB\tNULL"])

    snapshot = step._engine_state_snapshot(manager)

    assert snapshot["tables"]["app"]["tabA"] == 5
    assert snapshot["tables"]["app"]["tabB"] is None


def test_two_snapshots_both_missing_stats_for_the_same_table_still_compare_equal():
    """The rollback's own verification is `_engine_state_snapshot(restored) ==
    pre_upgrade_record`: a table whose stats were never gathered either side of the restore
    must not read as a mismatch purely because nobody has counted it yet."""
    step = MigrationV100(output_handler=MagicMock())
    before = step._engine_state_snapshot(_database_manager(["app"], ["app\ttabB\tNULL"]))
    after = step._engine_state_snapshot(_database_manager(["app"], ["app\ttabB\tNULL"]))

    assert before == after


def test_an_unknown_row_count_never_silently_matches_a_verified_zero():
    """Coercing NULL to 0 would make this pair compare equal, hiding a real change (the
    restored table gained/lost rows) behind "stats not gathered yet"."""
    step = MigrationV100(output_handler=MagicMock())
    unknown = step._engine_state_snapshot(_database_manager(["app"], ["app\ttabB\tNULL"]))
    verified_empty = step._engine_state_snapshot(_database_manager(["app"], ["app\ttabB\t0"]))

    assert unknown != verified_empty
    assert unknown["tables"]["app"]["tabB"] is None
    assert verified_empty["tables"]["app"]["tabB"] == 0
