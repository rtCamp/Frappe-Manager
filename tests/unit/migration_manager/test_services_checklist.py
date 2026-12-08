"""The services tier drives a live step checklist: rows come from the same kept steps as the
plan, the @step wrapper re-derives "already done?" from each step's own facts at call time
(B131/B239 -- no persisted step state), and the bench tier never gets a handle at all.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from frappe_manager.migration_manager.migration_base import (
    CHECKLIST_SKIP_REASON,
    ChecklistDrive,
    MigrationBase,
    declared_steps,
    step,
)
from frappe_manager.migration_manager.migration_executor import ONE_WAY_ANNOTATION, MigrationExecutor
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100
from frappe_manager.migration_manager.version import Version


class _Handle:
    """Records every transition the drive sends; stands in for the renderer's handle."""

    def __init__(self):
        self.events = []

    def start(self, index):
        self.events.append(("start", index))

    def done(self, index):
        self.events.append(("done", index))

    def skipped(self, index, reason):
        self.events.append(("skipped", index, reason))

    def failed(self, index):
        self.events.append(("failed", index))

    def close(self):
        self.events.append(("close",))


class _FactsStep(MigrationBase):
    version = Version("9.9.9")
    declares_every_step = True

    @step(area="database", order=1, does="upgrade the engine", irreversible=True, facts="_facts")
    def _upgrade(self):
        self.calls.append("upgrade")

    def _facts(self):
        return self.facts_value


class _PlainStep(MigrationBase):
    version = Version("9.9.9")
    declares_every_step = True

    @step(area="compose", order=2, does="rename shared services", cost="brief restart")
    def _rename(self):
        self.calls.append("rename")


class _NonDeclaring(MigrationBase):
    version = Version("9.9.1")


def _migration(cls, **attrs):
    migration = cls.__new__(cls)
    migration.calls = []
    for name, value in attrs.items():
        setattr(migration, name, value)
    return migration


def _executor(migrations, migrate_global_services=True, output=None):
    executor = MigrationExecutor.__new__(MigrationExecutor)
    executor.migrations = migrations
    executor.migrate_global_services = migrate_global_services
    executor.output = output if output is not None else MagicMock()
    executor.current_version = Version("9.9.9")
    executor.parked_benches = {}
    executor.locked_out_benches = {}
    executor._parked_row_reasons = {}
    executor._requested_bench_order = []
    executor._bench_scope = []
    return executor


def _declared_names(cls):
    """Step-method name -> declaration, in definition order, same walk as `declared_steps`."""
    names = {}
    for klass in reversed(cls.__mro__):
        for name, member in vars(klass).items():
            declaration = getattr(member, "_step_declaration", None)
            if declaration is not None:
                names[name] = declaration
    return names


def test_services_tier_call_sequence_follows_declaration_order():
    """Declaration order became a PROMISE when the checklist shipped: rows render sorted by
    `order` and are driven in call order, so the two sequences must agree or the live
    checklist jumps around its own rows."""
    migration = MigrationV100.__new__(MigrationV100)
    recorded = []
    for name, declaration in _declared_names(MigrationV100).items():
        setattr(migration, name, (lambda d: lambda *a, **k: recorded.append(d))(declaration))

    migration.migrate_services()

    called = set(recorded)
    expected = [declaration for declaration, _ in declared_steps(migration) if declaration in called]
    assert recorded, "migrate_services called no declared steps; the fixture stubbing is broken"
    assert recorded == expected, (
        "migrate_services calls its steps in a different order than their declared `order`s. "
        "The checklist made declaration order a promise of execution order for the services "
        "tier: renumber the @step `order`s or reorder the calls until they agree.\n"
        f"called:   {[d.does for d in recorded]}\n"
        f"declared: {[d.does for d in expected]}"
    )


def test_a_facts_none_step_is_skipped_with_the_reason_and_its_body_never_runs():
    """Facts are re-derived at CALL time; None means the handle hears `skipped` with the one
    generic reason, the step body is not entered (a no-op shown as done is the B149 lie), and
    the event stream hears the same fact -- a skipped step used to produce no events at all."""
    migration = _migration(_FactsStep, facts_value=None, output=MagicMock())
    handle = _Handle()
    declaration = declared_steps(migration)[0][0]
    migration._checklist_drive = ChecklistDrive(handle, {declaration: 0})

    migration._upgrade()

    assert handle.events == [("skipped", 0, CHECKLIST_SKIP_REASON)]
    assert CHECKLIST_SKIP_REASON == "nothing to do"
    assert migration.calls == []
    migration.output.step_noop.assert_called_once_with(declaration.does, CHECKLIST_SKIP_REASON)


def test_a_step_with_work_drives_start_then_done_around_its_body():
    migration = _migration(_FactsStep, facts_value=[("engine", "old -> new")])
    handle = _Handle()
    declaration = declared_steps(migration)[0][0]
    migration._checklist_drive = ChecklistDrive(handle, {declaration: 0})

    migration._upgrade()

    assert handle.events == [("start", 0), ("done", 0)]
    assert migration.calls == ["upgrade"]


def test_an_exception_freezes_the_row_as_failed_and_reraises_unchanged():
    """The drive marks ✖ and re-raises: today's failure path (error handler, rollback) still
    sees the original exception."""

    class _Raising(MigrationBase):
        version = Version("9.9.9")

        @step(area="compose", order=1, does="rename shared services")
        def _rename(self):
            raise RuntimeError("boom")

    migration = _Raising.__new__(_Raising)
    handle = _Handle()
    declaration = declared_steps(migration)[0][0]
    migration._checklist_drive = ChecklistDrive(handle, {declaration: 0})

    with pytest.raises(RuntimeError, match="boom"):
        migration._rename()

    assert handle.events == [("start", 0), ("failed", 0)]


def test_dry_run_rows_equal_live_rows_for_the_same_host_state():
    """The static dry-run checklist and the live run's are two projections of ONE kept-steps
    walk; their labels can never differ, and only the engine step carries the one-way text."""
    engine = _migration(_FactsStep, facts_value=[("engine", "old -> new")])
    executor = _executor([_migration(_NonDeclaring), engine, _migration(_PlainStep)])

    plan_rows = executor._plan_step_rows()
    live_rows, step_rows, migration_rows = executor._checklist_rows()

    assert [text for text, _ in plan_rows] == [text for text, _ in live_rows]
    assert live_rows[1] == ("upgrade the engine", ONE_WAY_ANNOTATION)
    assert live_rows[2] == ("rename shared services", None)
    assert len(step_rows) == 2 and len(migration_rows) == 1


def test_a_step_whose_facts_said_no_work_at_plan_time_has_no_row_in_either():
    engine = _migration(_FactsStep, facts_value=None)
    executor = _executor([engine, _migration(_PlainStep)])

    live_rows, step_rows, _ = executor._checklist_rows()

    assert executor._plan_step_rows() == [("rename shared services", "brief restart")]
    assert [text for text, _ in live_rows] == ["rename shared services"]
    assert len(step_rows) == 1


def test_the_bench_tier_drives_its_own_tree_and_the_wrapper_stays_inert_without_a_drive():
    """Deliberate flip of the old "bench tier never opens a checklist" pin, which pinned the
    v1 scope, not a property: `fmx migrate` now drives the per-bench TREE (its own opener,
    never the services one), and the @step wrapper still runs the body untouched -- without a
    drive it does not even consult facts."""
    migration = _migration(_PlainStep)
    migration.bench_checklist_steps = ("_rename",)
    executor = _executor([migration], migrate_global_services=False)
    executor._requested_bench_order = ["alpha"]
    executor._bench_scope = [("alpha", Version("9.9.0"))]

    assert executor._open_services_checklist() is None
    checklist = executor._open_bench_checklist()
    assert checklist is not None
    assert migration._bench_checklist is checklist
    assert executor.output.step_checklist.call_args[0][0] == [
        ("alpha   v9.9.0 -> v9.9.9", None, [("rename shared services", None)])
    ]

    bare = _migration(_FactsStep, facts_value=None)
    bare._upgrade()
    assert bare.calls == ["upgrade"]


def test_a_services_run_hands_every_migration_the_drive_and_a_fallback_row_spans_up():
    """A migration with no declarations is one row; its whole `up()` drives it."""
    handle = _Handle()
    output = MagicMock()
    output.step_checklist.return_value = handle
    migration = _migration(_NonDeclaring)
    executor = _executor([migration], output=output)

    drive = executor._open_services_checklist()

    assert output.step_checklist.call_args[0][0] == [("apply the v9.9.1 migration", None)]
    assert migration._checklist_drive is drive
    migration._run_up = lambda: migration.calls.append("up")
    migration.up()
    assert handle.events == [("start", 0), ("done", 0)]
    assert migration.calls == ["up"]


def test_run_migrations_closes_the_region_and_detaches_drives_even_on_failure():
    """The region closes BEFORE the error handler runs, so frozen rows stay plain text and
    the rollback can open its own checklist."""
    handle = _Handle()
    output = MagicMock()
    output.step_checklist.return_value = handle
    migration = _migration(_PlainStep)
    executor = _executor([migration], output=output)
    executor.orchestrator = MagicMock()
    executor.orchestrator.execute_migrations.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        executor._run_migrations()

    assert handle.events[-1] == ("close",)
    assert migration._checklist_drive is None


def _rollback_migration(global_services_need_migration=True):
    migration = _migration(_PlainStep)
    migration.migration_executor = SimpleNamespace(global_services_need_migration=global_services_need_migration)
    good = SimpleNamespace(src=Path("/tmp/services/docker-compose.yml"), allow_restore=True)
    parked = SimpleNamespace(src=Path("/tmp/parked-datadir"), allow_restore=False)
    missing = SimpleNamespace(src=Path("/tmp/fm_config.toml"), allow_restore=True)
    manager = MagicMock()
    manager.backups = [good, parked, missing]
    manager.restore.side_effect = lambda backup, force=True: None if backup is missing else backup
    migration.backup_manager = manager
    return migration, good, parked, missing


def test_rollback_rows_are_the_restorable_backups_and_restores_drive_them():
    """`down()`'s checklist walks what it restores: one row per `allow_restore` backup, done
    as a restore lands, failed when the backup is not where it was recorded."""
    migration, good, parked, missing = _rollback_migration()
    handle = _Handle()
    migration.output = MagicMock()
    migration.output.step_checklist.return_value = handle

    assert migration._open_rollback_checklist() is not None
    rows = migration.output.step_checklist.call_args[0][0]
    assert rows == [
        ("restore /tmp/services/docker-compose.yml", None),
        ("restore /tmp/fm_config.toml", None),
    ]

    migration._restore_and_track(good, str(good.src))
    migration._restore_and_track(missing, str(missing.src))

    assert handle.events == [("start", 0), ("done", 0), ("start", 1), ("failed", 1)]
    assert migration.rollback_incomplete == [str(missing.src)]


def test_a_bench_tier_rollback_opens_no_checklist():
    migration, _, _, _ = _rollback_migration(global_services_need_migration=False)
    migration.output = MagicMock()

    assert migration._open_rollback_checklist() is None
    migration.output.step_checklist.assert_not_called()
