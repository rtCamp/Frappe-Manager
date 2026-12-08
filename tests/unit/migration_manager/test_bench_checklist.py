"""The bench tier drives a per-bench tree checklist: parent rows from the bench loop, child
rows from the same @step wrapper scoped to one bench iteration, parked/busy parents frozen with
the operator-approved wording, and the conditional republish row always resolving -- a row that
appears or disappears mid-run would change the list's shape while it is being read.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_base import (
    CHECKLIST_SKIP_REASON,
    BenchChecklist,
    ChecklistDrive,
    MigrationBase,
    step,
)
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench
from frappe_manager.migration_manager.migration_executor import BENCH_BUSY_ROW_REASON, MigrationExecutor
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100
from frappe_manager.migration_manager.version import Version


class _TreeHandle:
    """Records every transition, flat (int) and nested ((parent, child)); stands in for the
    renderer's tree handle. `base_children` seeds `add`'s indexes past the declared rows."""

    def __init__(self, rows=(), base_children=0):
        self.rows = list(rows)
        self.events = []
        self.base_children = base_children
        self._child_counts = {}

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

    def child_view(self, parent):
        return _ChildView(self, parent, base_children=self.base_children)


class _ChildView:
    def __init__(self, handle, parent, base_children=0):
        self.handle = handle
        self.parent = parent
        self.handle._child_counts.setdefault(parent, base_children)

    def start(self, index):
        self.handle.events.append(("start", (self.parent, index)))

    def done(self, index):
        self.handle.events.append(("done", (self.parent, index)))

    def skipped(self, index, reason):
        self.handle.events.append(("skipped", (self.parent, index), reason))

    def failed(self, index):
        self.handle.events.append(("failed", (self.parent, index)))

    def add(self, text, annotation=None):
        index = self.handle._child_counts[self.parent]
        self.handle._child_counts[self.parent] = index + 1
        self.handle.events.append(("add", (self.parent, index), text))
        return index

    def close(self):
        pass


def _declaration(name):
    return getattr(MigrationV100, name)._step_declaration


def test_migrate_bench_call_sequence_follows_bench_checklist_steps_order():
    """`bench_checklist_steps` is the PROMISE of `migrate_bench`'s call order: the tree renders
    child rows in tuple order and drives them in call order, so the two must agree or the live
    region jumps around its own rows (the services lesson -- writing the order test there found
    dir()-alphabetical ordering and a duplicated order)."""
    migration = MigrationV100.__new__(MigrationV100)
    # Condition TRUE so the conditional republish step is actually called.
    migration._newly_recorded_sites = {"bench": {"second.localhost"}}
    recorded = []
    for name in MigrationV100.bench_checklist_steps:
        declaration = _declaration(name)
        setattr(migration, name, lambda *a, _d=declaration, **k: recorded.append(_d))
    bench = MagicMock()
    bench.name = "bench"
    bench.running = True
    bench.path = Path("/bench")

    migration.migrate_bench(bench)

    expected = [_declaration(name) for name in MigrationV100.bench_checklist_steps]
    assert all(d is not None for d in expected), "every bench checklist step must carry a @step declaration"
    assert recorded == expected, (
        "migrate_bench calls its steps in a different order than bench_checklist_steps declares. "
        "The bench checklist made that tuple a promise of execution order: reorder the calls or "
        "the tuple until they agree.\n"
        f"called:   {[d.does for d in recorded]}\n"
        f"declared: {[d.does for d in expected]}"
    )


def _v100_with_drive(handle, *, republish_row=4):
    migration = MigrationV100.__new__(MigrationV100)
    migration.output = MagicMock()
    for name in MigrationV100.bench_checklist_steps[:-1]:
        setattr(migration, name, MagicMock())
    migration._checklist_drive = ChecklistDrive(handle, {_declaration("_republish_site_map"): republish_row})
    return migration


def test_the_republish_row_resolves_skipped_when_its_condition_holds_it_back():
    """Design point 1: the row is always present because the step exists -- when the mid-run
    condition says no work, it resolves to − (nothing to do) instead of vanishing, and the
    event stream hears the same fact."""
    handle = _TreeHandle()
    migration = _v100_with_drive(handle)
    migration._newly_recorded_sites = {}
    bench = MagicMock()
    bench.name = "bench"
    bench.running = True
    bench.path = Path("/bench")

    migration.migrate_bench(bench)

    assert handle.events == [("skipped", 4, CHECKLIST_SKIP_REASON)]
    migration.output.step_noop.assert_called_once_with(_declaration("_republish_site_map").does, CHECKLIST_SKIP_REASON)


def test_the_republish_row_runs_when_a_recorded_site_needs_routing():
    """The same row, same position, driven start/done when execution decides there IS work --
    never absent in either case."""
    from unittest.mock import patch

    handle = _TreeHandle()
    migration = _v100_with_drive(handle)
    migration._newly_recorded_sites = {"bench": {"second.localhost"}}
    migration.benches_dir = Path("/benches")
    bench = MagicMock()
    bench.name = "bench"
    bench.running = True
    bench.path = Path("/bench")

    with (
        patch("frappe_manager.services_manager.services.ServicesManager"),
        patch("frappe_manager.site_manager.site.Bench"),
    ):
        migration.migrate_bench(bench)

    assert handle.events == [("start", 4), ("done", 4)]
    migration.output.step_noop.assert_not_called()


class _TreeMigration(MigrationBase):
    """Keeps the real migrate_benches loop; two declared bench steps drive child rows."""

    version = Version("0.9.0")
    bench_checklist_steps = ("_prepare", "_apply")

    def __init__(self, output_handler, fail_for=(), fail_prepare_for=()):
        super().__init__(output_handler=output_handler)
        self.fail_for = set(fail_for)
        self.fail_prepare_for = set(fail_prepare_for)

    def bench_basic_backup(self, bench):
        pass

    @step(area="benches", order=1, does="prepare the bench")
    def _prepare(self, bench):
        if bench.name in self.fail_prepare_for:
            raise RuntimeError(f"boom preparing {bench.name}")

    @step(area="benches", order=2, does="apply the bench change")
    def _apply(self, bench):
        if bench.name in self.fail_for:
            raise RuntimeError(f"boom in {bench.name}")

    def migrate_bench(self, bench):
        self._prepare(bench)
        self._apply(bench)

    def undo_bench_migrate(self, bench):
        pass


def _executor_mock(target_benches):
    executor = MagicMock()
    executor.target_benches = target_benches
    executor.exclude_benches = []
    executor.rerun = False
    executor.migrate_benches = {}
    executor.skip_backup = False
    executor.skip_config_backup = False
    executor.skip_db_backup = False
    return executor


def _write_bench(benches_dir: Path, name: str) -> Path:
    bench_path = benches_dir / name
    bench_path.mkdir(parents=True, exist_ok=True)
    (bench_path / "docker-compose.yml").write_text("services: {}\n")
    return bench_path


def _loop_migration(tmp_path, bench_names, *, fail_for=()):
    migration = _TreeMigration(output_handler=MagicMock(), fail_for=fail_for)
    migration.benches_dir = tmp_path / "sites"
    migration.benches_dir.mkdir(parents=True, exist_ok=True)
    for name in bench_names:
        _write_bench(migration.benches_dir, name)
    # An ordered stand-in for MigrationBenches: the real one globs the directory, whose order
    # the OS decides, and these tests assert event ORDER across benches.
    migration.benches_manager = MagicMock()
    migration.benches_manager.get_all_benches.return_value = {
        name: migration.benches_dir / name / "docker-compose.yml" for name in bench_names
    }
    migration.backup_manager = BackupManager(
        name="0.9.0", benches_dir=tmp_path / "sites", backup_dir=tmp_path / "backups"
    )
    migration.migration_executor = _executor_mock(list(bench_names))
    return migration


def _wire_tree(migration, bench_names):
    handle = _TreeHandle(base_children=2)
    parent_rows = {name: index for index, name in enumerate(bench_names)}
    child_rows = {
        id(migration): {
            _TreeMigration._prepare._step_declaration: 0,
            _TreeMigration._apply._step_declaration: 1,
        }
    }
    migration._bench_checklist = BenchChecklist(handle, parent_rows, child_rows, migration, migration.output)
    return handle


def test_a_failed_bench_freezes_its_children_before_the_failed_parent_and_siblings_continue(tmp_path):
    """The failing step's child row freezes ✖ first, the inline undo's restore rows nest under
    the same still-open parent, the parent freezes ✖ only after them, and the next bench's
    parent still runs to ✔."""
    migration = _loop_migration(tmp_path, ["alpha", "beta"], fail_for=["alpha"])
    failed_backup = MagicMock()
    failed_backup.bench = "alpha"
    failed_backup.src = Path("/sites/alpha/bench_config.toml")
    migration.backup_manager = MagicMock(backups=[failed_backup])
    migration.backup_manager.restore.return_value = failed_backup
    handle = _wire_tree(migration, ["alpha", "beta"])

    with pytest.raises(MigrationExceptionInBench):
        migration.migrate_benches()

    assert handle.events == [
        ("start", 0),
        ("start", (0, 0)),
        ("done", (0, 0)),
        ("start", (0, 1)),
        ("failed", (0, 1)),
        ("add", (0, 2), f"restore {failed_backup.src}"),
        ("start", (0, 2)),
        ("done", (0, 2)),
        ("failed", 0),
        ("start", 1),
        ("start", (1, 0)),
        ("done", (1, 0)),
        ("start", (1, 1)),
        ("done", (1, 1)),
        ("done", 1),
    ]
    assert migration._checklist_drive is None, "the per-bench drive must not outlive its bench iteration"
    assert migration._rollback_checklist is None


def test_a_bench_loop_without_a_tree_runs_exactly_as_before(tmp_path):
    """No `_bench_checklist` set (a handler without the capability, or the services tier's
    no-target loop): the loop touches no handle and the wrapper stays inert."""
    migration = _loop_migration(tmp_path, ["alpha"])

    migration.migrate_benches()

    assert migration._bench_checklist is None
    assert migration._checklist_drive is None


def _bench_tier_executor(migrations, output=None):
    executor = MigrationExecutor.__new__(MigrationExecutor)
    executor.migrations = migrations
    executor.migrate_global_services = False
    executor.output = output if output is not None else MagicMock()
    executor.current_version = Version("1.0.0.dev0")
    executor.parked_benches = {}
    executor.locked_out_benches = {}
    executor._parked_row_reasons = {}
    executor._requested_bench_order = []
    executor._bench_scope = []
    return executor


def test_parked_and_busy_parents_freeze_skipped_with_the_approved_wording_and_no_child_scope():
    """The approved v1 rows, verbatim: a parked bench freezes − with its mid-switch target, a
    busy one with the one generic reason -- both settle before the first bench runs, neither
    ever opens a per-bench child scope, and both reach the event stream with the same words."""
    migration = MigrationV100.__new__(MigrationV100)
    output = MagicMock()
    handle = _TreeHandle()
    output.step_checklist.return_value = handle
    executor = _bench_tier_executor([migration], output=output)
    executor._requested_bench_order = ["a.localhost", "midswitch", "c.localhost", "b.localhost"]
    executor.parked_benches = {"midswitch": "parked mid-switch to localhost/midswitch/app:v3 (started x). ..."}
    executor._parked_row_reasons = {"midswitch": "parked mid-switch to localhost/midswitch/app:v3"}
    executor.locked_out_benches = {"c.localhost": "fmx restart (pid 123) is running on it. Skipping it this run."}
    executor._bench_scope = [("a.localhost", Version("0.20.0")), ("b.localhost", Version("0.20.0"))]

    checklist = executor._open_bench_checklist()

    rows = output.step_checklist.call_args[0][0]
    children = [(_declaration(name).does, None) for name in MigrationV100.bench_checklist_steps]
    assert rows == [
        ("a.localhost   v0.20.0 -> v1.0.0.dev0", None, children),
        ("midswitch", None),
        ("c.localhost", None),
        ("b.localhost   v0.20.0 -> v1.0.0.dev0", None, children),
    ]
    assert handle.events == [
        ("skipped", 1, "parked mid-switch to localhost/midswitch/app:v3"),
        ("skipped", 2, BENCH_BUSY_ROW_REASON),
    ]
    assert output.step_noop.call_args_list == [
        (("midswitch", "parked mid-switch to localhost/midswitch/app:v3"),),
        (("c.localhost", BENCH_BUSY_ROW_REASON),),
    ]
    assert checklist.parent_rows == {"a.localhost": 0, "b.localhost": 3}
    assert migration._bench_checklist is checklist
    assert checklist.open_bench(migration, "midswitch") is None
    assert checklist.open_bench(migration, "c.localhost") is None


def test_the_republish_child_row_is_declared_for_every_migrating_bench():
    """The conditional step's row exists in the declared tree -- resolution happens at run
    time, presence never does."""
    migration = MigrationV100.__new__(MigrationV100)
    executor = _bench_tier_executor([migration])
    executor._requested_bench_order = ["a.localhost"]
    executor._bench_scope = [("a.localhost", Version("0.20.0"))]

    children, child_rows = executor._bench_child_rows()

    assert children[-1] == (_declaration("_republish_site_map").does, None)
    assert len(children) == len(MigrationV100.bench_checklist_steps)
    assert child_rows[id(migration)][_declaration("_republish_site_map")] == len(children) - 1


def test_an_upgrade_chain_parent_freezes_only_with_the_final_migration(tmp_path):
    """On a chain the same bench is migrated once per migration: an earlier migration's
    completion must not freeze the ✔ while a later one still owes the bench work."""
    first = _loop_migration(tmp_path, ["alpha"])
    second = _loop_migration(tmp_path, ["alpha"])
    handle = _TreeHandle()
    parent_rows = {"alpha": 0}
    declarations = {
        _TreeMigration._prepare._step_declaration: 0,
        _TreeMigration._apply._step_declaration: 1,
    }
    checklist = BenchChecklist(
        handle, parent_rows, {id(first): declarations, id(second): declarations}, second, MagicMock()
    )
    first._bench_checklist = checklist
    second._bench_checklist = checklist

    first.migrate_benches()
    assert ("done", 0) not in handle.events, "the first migration must not freeze the parent"
    second.migrate_benches()
    assert handle.events[-1] == ("done", 0)


def _document_executor(tmp_path, monkeypatch, migration, *, requested, parked=None, scope=()):
    """An executor stub wired through the real `_open_bench_checklist`, so `_run_record` and
    the bench meta come from the same code a live run uses."""
    from frappe_manager.migration_manager import migration_executor as executor_module

    monkeypatch.setattr(executor_module, "CLI_BENCHES_DIRECTORY", tmp_path / "sites")
    output = MagicMock()
    output.step_checklist.return_value = _TreeHandle(base_children=len(_TreeMigration.bench_checklist_steps))
    executor = _bench_tier_executor([migration], output=output)
    executor._requested_bench_order = list(requested)
    executor.parked_benches = dict(parked or {})
    executor._parked_row_reasons = dict(parked or {})
    executor._bench_scope = [(name, Version(version)) for name, version in scope]
    executor.current_version = Version("1.0.0.dev0")
    return executor


def test_the_richest_failed_run_document_reads_the_checklist_and_nothing_else(tmp_path, monkeypatch):
    """One migrated, one parked, one failed with its rollback: the document's rows are the
    recorded checklist transitions verbatim -- `reason` only on skipped and failed, `not_run`
    mirroring the screen's backfilled rows, a skipped bench with NO steps key, synthetic
    restore rows excluded from steps, and the rollback three-way read off the migration's own
    reverted/incomplete lists."""
    migration = _loop_migration(tmp_path, ["good", "bad"], fail_for=["bad"])
    failed_backup = MagicMock()
    failed_backup.bench = "bad"
    failed_backup.src = Path("/sites/bad/bench_config.toml")
    migration.backup_manager = MagicMock(backups=[failed_backup])
    migration.backup_manager.restore.return_value = failed_backup
    migration.undo_bench_migrate = lambda bench: migration.rollback_reverted.append(
        f"admin tools compose for {bench.name}"
    )

    executor = _document_executor(
        tmp_path,
        monkeypatch,
        migration,
        requested=["good", "parked", "bad"],
        parked={"parked": "parked mid-switch to x/y:v3"},
        scope=[("good", "0.9.0"), ("bad", "0.9.0")],
    )
    checklist = executor._open_bench_checklist()
    assert checklist is not None

    with pytest.raises(MigrationExceptionInBench):
        migration.migrate_benches()

    failure = MigrationExceptionInBench("")
    document = executor.checklist_result_document(False, failure=failure)

    assert document == {
        "kind": "result",
        "ok": False,
        "benches": [
            {
                "bench": "good",
                "from_version": "0.9.0",
                "to_version": "1.0.0.dev0",
                "outcome": "migrated",
                "steps": [
                    {"step": "prepare the bench", "outcome": "ran"},
                    {"step": "apply the bench change", "outcome": "ran"},
                ],
            },
            {
                "bench": "parked",
                "from_version": "0.0.0",
                "outcome": "skipped",
                "reason": "parked mid-switch to x/y:v3",
            },
            {
                "bench": "bad",
                "from_version": "0.9.0",
                "outcome": "failed",
                "reason": "boom in bad",
                "steps": [
                    {"step": "prepare the bench", "outcome": "ran"},
                    {"step": "apply the bench change", "outcome": "failed", "reason": "boom in bad"},
                ],
                "rollback": {
                    "outcome": "complete",
                    "reverted": ["admin tools compose for bad"],
                    "incomplete": [],
                },
            },
        ],
    }
    # The nothing-recomputed property: the document's step rows ARE the declared checklist
    # child rows the display handle was handed, label for label.
    declared_rows = executor.output.step_checklist.call_args[0][0]
    declared_labels = [label for label, _annotation in declared_rows[0][2]]
    assert [entry["step"] for entry in document["benches"][0]["steps"]] == declared_labels
    assert [entry["step"] for entry in document["benches"][2]["steps"]] == declared_labels


def test_a_step_the_run_never_reached_is_not_run_with_no_reason(tmp_path, monkeypatch):
    """A bench failing on its FIRST step still documents every row: the second is `not_run`
    (the screen's backfilled `·`), reason absent -- the vocabulary only explains skips and
    failures."""
    migration = _loop_migration(tmp_path, ["bad"])
    migration.fail_prepare_for = {"bad"}
    migration.backup_manager = MagicMock(backups=[])

    executor = _document_executor(tmp_path, monkeypatch, migration, requested=["bad"], scope=[("bad", "0.9.0")])
    executor._open_bench_checklist()

    with pytest.raises(MigrationExceptionInBench):
        migration.migrate_benches()

    [bench_entry] = executor.checklist_result_document(False)["benches"]
    assert bench_entry["steps"] == [
        {"step": "prepare the bench", "outcome": "failed", "reason": "boom preparing bad"},
        {"step": "apply the bench change", "outcome": "not_run"},
    ]


def _services_doc_executor():
    migration = _TreeMigration(output_handler=MagicMock())
    executor = MigrationExecutor.__new__(MigrationExecutor)
    executor.migrations = [migration]
    executor.migrate_global_services = True
    executor.output = MagicMock()
    executor.output.step_checklist.return_value = _TreeHandle()
    executor._run_record = None
    executor._effective_prev_version = Version("0.20.0")
    executor.current_version = Version("1.0.0.dev0")
    executor.undo_stack = [migration]
    return executor, migration


def test_the_services_document_reads_the_recorded_rows_and_names_the_rollback():
    """The services tier's closing document: same recorder, one level up -- from/to versions,
    the fallback row's outcome, the failure's own message, and a rollback object reading the
    migrations' own reverted/incomplete lists."""
    executor, migration = _services_doc_executor()
    executor.rollback_ran = True

    drive = executor._open_services_checklist()
    assert drive is not None
    _tier, recorded, _checklist, _meta = executor._run_record
    recorded.start(0)
    recorded.failed(0)
    migration.rollback_reverted.append("services compose")

    document = executor.checklist_result_document(False, failure=RuntimeError("engine died"))

    assert document == {
        "kind": "result",
        "ok": False,
        "from_version": "0.20.0",
        "to_version": "1.0.0.dev0",
        "steps": [{"step": "apply the v0.9.0 migration", "outcome": "failed", "reason": "engine died"}],
        "rollback": {"outcome": "complete", "reverted": ["services compose"], "incomplete": []},
    }


def test_a_halted_failure_has_no_rollback_object():
    """`--on-failure halt` runs no rollback, and empty lists alone cannot say so -- only the
    error handler's own flag can."""
    executor, _migration = _services_doc_executor()
    executor.rollback_ran = False

    executor._open_services_checklist()

    assert "rollback" not in executor.checklist_result_document(False, failure=RuntimeError("boom"))
