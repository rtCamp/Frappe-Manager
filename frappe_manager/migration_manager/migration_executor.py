from pathlib import Path

import typer

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_BENCHES_DIRECTORY
from frappe_manager.logger import get_logger
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.bench_migration_state import get_bench_migration_version
from frappe_manager.migration_manager.migration_base import (
    PLAN_AREAS,
    BenchChecklist,
    ChecklistDrive,
    StepDeclaration,
    declared_steps,
)
from frappe_manager.migration_manager.migration_constants import MIGRATION_DOCS_URL, MINIMUM_SUPPORTED_VERSION
from frappe_manager.migration_manager.migration_discovery import MigrationDiscovery
from frappe_manager.migration_manager.migration_error_handler import MigrationErrorHandler
from frappe_manager.migration_manager.migration_exceptions import (
    MigrationExceptionInBench,
)
from frappe_manager.migration_manager.migration_helpers import MigrationBench, MigrationBenches
from frappe_manager.migration_manager.migration_orchestrator import MigrationOrchestrator
from frappe_manager.migration_manager.migration_validator import BenchFilter, MigrationValidator
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.output_manager import blocks
from frappe_manager.output_manager.context_managers import temporary_stop
from frappe_manager.output_manager.base import plain_label
from frappe_manager.output_manager.plan import Fact, Plan, Section
from frappe_manager.site_manager.bench_config import BenchConfig
from frappe_manager.utils.helpers import get_current_fm_version

# What each `--on-failure` choice does, named in the plan's "if it fails" section so the
# operator reads the consequence of the CURRENT run's setting, not a generic list of modes.
_ON_FAILURE_OUTCOMES = {
    "prompt": "ask what to do with a failed bench",
    "rollback": "revert everything that ran",
    "archive": "set failed benches aside and keep the rest migrated",
    "halt": "leave everything exactly as it stopped and report",
}

# A services migration that is refused only because another migration finished moments ago
# is a false negative the operator just has to retype; this bounds how long the exclusive
# host grab waits for that case before giving up like everything else in `process_lock`
# does -- a holder that is genuinely still running is still refused, just a few seconds
# later rather than instantly.
_HOST_LOCK_WAIT_SECONDS = 5.0

# The engine step's checklist annotation: with the skip reason
# (`migration_base.CHECKLIST_SKIP_REASON`), the only text the checklist adds beyond the
# steps' own `does` labels.
ONE_WAY_ANNOTATION = "one-way: the datadir is upgraded in place; the route back is the pre-upgrade backup"

# The approved wording for a busy bench's frozen row -- deliberately generic: the full
# `busy_reason` (operation and PID) was already printed when the lock was refused, and the row
# is a standing list entry, not the place to repeat a PID that may be gone by the time it is read.
BENCH_BUSY_ROW_REASON = "busy: held by another command"


def _parked_switch_reason(bench_name: str) -> str | None:
    """Why `bench_name` must be dropped from this migration run: an `fmx switch` parked mid-flight
    (`[deployments.in_progress]`), found with a plain bench_config.toml read -- no live `Bench`,
    no docker call, the same weight `get_bench_migration_version` already pays per target bench.

    A parked bench's compose already names the switch's TARGET image (rendered before `_migrate`
    ever runs, see `DeployOrchestrator.deploy`), while its containers may still be the switch's
    FROM image. The generic bench-tier steps stop and restart a bench straight off whatever is on
    disk (`migrate_1_0_0.py` `_service_rename_bench`), with no idea a park is in progress -- so a
    migrate here recreates the containers onto the switch's target without running ITS migrate or
    health check, and never calls `_record`, so `deployments.current` keeps naming the OLD image
    forever while the containers are already on the new one. Returning early here, before this
    bench's compose is touched, is cheaper than teaching every later step to recognise the park.

    A config that fails to parse answers None (nothing safe to conclude, not "parked"): the
    bench-tier migration steps already have to tolerate that shape on their own terms, and this
    check exists only to add the parked-switch case, not to duplicate general config validation.
    """
    config_path = CLI_BENCHES_DIRECTORY / bench_name / CLI_BENCH_CONFIG_FILE_NAME
    if not config_path.is_file():
        return None
    try:
        config = BenchConfig.import_from_toml(config_path)
    except Exception:
        return None
    in_progress = config.deployments.in_progress if config.deployments else None
    if in_progress is None:
        return None
    return (
        f"parked mid-switch to {in_progress.app_image} (started {in_progress.started_at}). Finish it "
        f"(fmx switch {bench_name} {in_progress.app_image}), go back (fmx switch {bench_name} --previous), "
        f"or accept it as-is (fmx switch {bench_name} --dismiss) before migrating it."
    )


# Recorder state -> the result document's step outcome vocabulary. `running` maps to the same
# word the screen's backfilled `·` carries: the run ended before this row resolved.
_STEP_OUTCOMES = {"ran": "ran", "skipped": "skipped", "failed": "failed", "not_run": "not_run", "running": "not_run"}


class _RecordedChecklist:
    """Forwards every transition to the display handle while recording it, so the --json
    result document's rows ARE the rows the operator watched -- nothing recomputed, and the
    screen and the document can only agree, by construction."""

    def __init__(self, inner, rows):
        self.inner = inner
        self.rows = []
        for row in rows:
            children = row[2] if len(row) > 2 else None
            self.rows.append(
                {
                    "label": plain_label(row[0]),
                    "state": "not_run",
                    "reason": None,
                    "children": None
                    if children is None
                    else [
                        {"label": plain_label(label), "state": "not_run", "reason": None, "synthetic": False}
                        for label, _annotation in children
                    ],
                }
            )

    def _entry(self, index):
        if isinstance(index, tuple):
            parent, child = index
            children = self.rows[parent]["children"] if 0 <= parent < len(self.rows) else None
            return children[child] if children is not None and 0 <= child < len(children) else None
        return self.rows[index] if 0 <= index < len(self.rows) else None

    def mark(self, index, state, reason=None):
        entry = self._entry(index)
        # First terminal state wins, like the display's own frozen rows.
        if entry is not None and entry["state"] not in ("ran", "skipped", "failed"):
            entry["state"] = state
            entry["reason"] = reason

    def start(self, index):
        self.mark(index, "running")
        self.inner.start(index)

    def done(self, index):
        self.mark(index, "ran")
        self.inner.done(index)

    def skipped(self, index, reason):
        self.mark(index, "skipped", reason)
        self.inner.skipped(index, reason)

    def failed(self, index):
        self.mark(index, "failed")
        self.inner.failed(index)

    def child_view(self, parent):
        return _RecordedChildView(self, parent, self.inner.child_view(parent))

    def close(self):
        self.inner.close()


class _RecordedChildView:
    """The per-bench view the drive and the bench loop hold: int child indexes, recorded on the
    shared recorder. Rows `add`ed at undo time are synthetic -- they belong to the rollback
    object, never the steps array."""

    def __init__(self, recorder, parent, inner_view):
        self.recorder = recorder
        self.parent = parent
        self.inner = inner_view

    def start(self, index):
        self.recorder.mark((self.parent, index), "running")
        self.inner.start(index)

    def done(self, index):
        self.recorder.mark((self.parent, index), "ran")
        self.inner.done(index)

    def skipped(self, index, reason):
        self.recorder.mark((self.parent, index), "skipped", reason)
        self.inner.skipped(index, reason)

    def failed(self, index):
        self.recorder.mark((self.parent, index), "failed")
        self.inner.failed(index)

    def add(self, text, annotation=None):
        index = self.inner.add(text, annotation)
        children = self.recorder.rows[self.parent]["children"]
        if children is not None:
            children.append({"label": text, "state": "not_run", "reason": None, "synthetic": True})
        return index

    def close(self):
        pass


class MigrationExecutor:
    """
    Migration executor class.

    This class is responsible for executing migrations.
    """

    def __init__(
        self,
        fm_config_manager: FMConfigManager,
        skip_backup: bool = False,
        skip_config_backup: bool = False,
        skip_db_backup: bool = False,
        exclude_benches: list[str] | None = None,
        auto_proceed: bool = False,
        dry_run: bool = False,
        rerun: bool = False,
        on_failure: str = "prompt",
        target_benches: list[str] | None = None,
        migrate_global_services: bool = False,
        output_handler: OutputHandler | None = None,
    ):
        self.fm_config_manager: FMConfigManager = fm_config_manager
        self.rerun = rerun
        self.dry_run = dry_run
        # The services-tier ledger, via the one getter both migration gates use -- NEVER the
        # informational top-level `version` field. One source of truth: if the gate said
        # "behind", discovery here must agree, and vice versa.
        self.prev_version = self.fm_config_manager.get_system_migration_version()
        self.rollback_version = self.prev_version
        self.current_version = Version(get_current_fm_version())
        self.migrations_path = Path(__file__).parent / "migrations"
        self.logger = get_logger(component="migration")
        self.migrations = []
        self.undo_stack = []
        self.migrate_benches = {}
        self.skip_backup = skip_backup
        self.skip_config_backup = skip_config_backup
        self.skip_db_backup = skip_db_backup
        # No CLI flag feeds this anymore (backup skipping is by KIND now, not by bench), but
        # the frozen v0.19.0 migration reads it off the executor; it stays as an inert empty
        # list so upgrade chains keep working.
        self.skip_backup_for: list[str] = []
        self.exclude_benches = exclude_benches or []
        self.auto_proceed = auto_proceed
        self.on_failure = on_failure
        self.target_benches = target_benches
        self.migrate_global_services = migrate_global_services
        self.global_services_need_migration = False
        self.output = output_handler or get_global_output_handler()
        # Per-bench grips this run could not take, filled by `execute()`'s bench-tier path.
        # Read back by `commands/migrate.py` to report "busy" -- never "already up to date"
        # -- for a bench this run skipped rather than touched.
        self.locked_out_benches: dict[str, str] = {}
        # Benches parked mid-`fmx switch` (`[deployments.in_progress]`), filled the same way and
        # for the same reason: migrating one would recreate its containers straight off the
        # switch's own half-rewritten compose -- see `_parked_switch_reason` -- which runs no
        # migrate/health-check for the switch's target image and never updates `deployments.current`,
        # silently "finishing" the switch out from under its own ledger (B7's shape).
        self.parked_benches: dict[str, str] = {}
        # The originally requested target order: `_execute_with_bench_grips` rebinds
        # `target_benches` to drop parked/busy benches, but the bench checklist still shows
        # every requested bench, frozen or migrating, in the order the operator asked for.
        self._requested_bench_order: list[str] = list(target_benches) if target_benches else []
        # Row wording for a parked bench (the reason's first clause); the full sentence with
        # the three ways out stays in `parked_benches` for the refusal and the results table.
        self._parked_row_reasons: dict[str, str] = {}
        # (name, from_version) rows `_execute` resolves; `_open_bench_checklist` reads it.
        self._bench_scope: list[tuple[str, Version]] = []
        # (tier, recorder, bench checklist|None, bench meta|None) once a live checklist opened;
        # the --json closing result document is built from it and from nothing else.
        self._run_record = None
        # Set by the error handler's `_rollback_all`: tells the result document a rollback RAN,
        # which "nothing reverted, nothing incomplete" alone cannot (that is also what a halt
        # and a vacuously complete rollback look like).
        self.rollback_ran = False
        self._effective_prev_version = self.prev_version

        bench_filter = BenchFilter(target_benches=target_benches, exclude_benches=self.exclude_benches)
        self.validator = MigrationValidator(
            prev_version=self.prev_version,
            current_version=self.current_version,
            bench_filter=bench_filter,
            output_handler=self.output,
        )
        self.discovery = MigrationDiscovery(self.migrations_path, output_handler=self.output)
        self.orchestrator = MigrationOrchestrator(self)
        self.error_handler = MigrationErrorHandler(self)

    def _get_minimum_bench_version(self) -> Version:
        """Get the minimum migration version across all target benches.

        Returns the lowest version that needs migration. This is used to determine
        which migration classes need to be loaded.

        DEPRECATED: Use validator.get_minimum_bench_version() instead.
        """
        return self.validator.get_minimum_bench_version()

    def _check_benches_need_migration(self) -> bool:
        """Check if any benches need migration to current version.

        DEPRECATED: Use validator.check_benches_need_migration() instead.
        """
        return self.validator.check_benches_need_migration()

    def execute(self):
        """Take the grip this run's tier needs, run the migration, release it.

        The SERVICES tier rewrites shared state -- the ledger, the shared compose, the
        shared database -- so everything else on the host must stay out: it takes the host
        lock EXCLUSIVE, waiting up to `_HOST_LOCK_WAIT_SECONDS` rather than refusing
        outright, since the common loser is a migration that finished moments ago.

        The BENCH tier only ever touches the benches named in `target_benches`: its own
        directory, its own ledger entry, its own backups. It takes the host lock SHARED --
        an ordinary command's own grip, so neither refuses the other -- plus each target
        bench's OWN lock EXCLUSIVE, non-blocking: a bench already busy is dropped from THIS
        run rather than refusing the whole batch, so 'migrate all' still migrates every
        bench that isn't.
        """
        if self.migrate_global_services:
            return self._execute_with_exclusive_host_grip()
        return self._execute_with_bench_grips()

    def _execute_with_exclusive_host_grip(self) -> bool:
        from frappe_manager.utils import process_lock

        lock_path = process_lock.migration_lock_path()
        host_lock = process_lock.acquire_with_wait(
            lock_path, exclusive=True, holder="migration", timeout=_HOST_LOCK_WAIT_SECONDS
        )
        if host_lock is None:
            self.output.display_error(
                "fmx is busy: "
                + process_lock.busy_reason(
                    lock_path,
                    default="another fmx command",
                    alive_suffix=(
                        f"is running on this host. Waited {_HOST_LOCK_WAIT_SECONDS:.0f}s for it to finish; "
                        "let it finish, then re-run."
                    ),
                )
            )
            return False
        try:
            return self._execute()
        finally:
            host_lock.close()

    def _execute_with_bench_grips(self) -> bool:
        from frappe_manager.utils import process_lock

        host_lock_path = process_lock.migration_lock_path()
        host_lock = process_lock.acquire(host_lock_path, exclusive=False, holder="migration")
        if host_lock is None:
            self.output.display_error(
                "fmx is busy: "
                + process_lock.busy_reason(
                    host_lock_path,
                    default="a services migration",
                    alive_suffix="is migrating fmx's global services & configuration on this host. Let it finish, then re-run.",
                )
            )
            return False

        bench_locks = []
        try:
            if self.target_benches:
                still_targeted = []
                for bench_name in self.target_benches:
                    parked_reason = _parked_switch_reason(bench_name)
                    if parked_reason is not None:
                        self.parked_benches[bench_name] = parked_reason
                        self._parked_row_reasons[bench_name] = parked_reason.split(" (started", 1)[0]
                        self.output.display_error(f"Bench {bench_name} is {parked_reason}")
                        continue
                    bench_path = process_lock.bench_lock_path(bench_name)
                    handle = process_lock.acquire(bench_path, exclusive=True, holder="migration")
                    if handle is None:
                        reason = process_lock.busy_reason(
                            bench_path,
                            default="another fmx operation",
                            alive_suffix="is running on it. Skipping it this run.",
                        )
                        self.locked_out_benches[bench_name] = reason
                        self.output.display_error(f"Bench {bench_name} is busy: {reason}")
                        continue
                    bench_locks.append(handle)
                    still_targeted.append(bench_name)

                # Rebinds, never mutates, the list `BenchFilter` was built from: a bench this
                # run could not lock must vanish from validation and the plan too, not only
                # from the per-step loop that reads `target_benches` directly -- mutating the
                # original list in place would also shrink `commands/migrate.py`'s own copy,
                # which still needs every requested name to report the busy ones by.
                self.target_benches = still_targeted
                self.validator.bench_filter = BenchFilter(
                    target_benches=self.target_benches, exclude_benches=self.exclude_benches
                )

            return self._execute()
        finally:
            for handle in bench_locks:
                handle.close()
            host_lock.close()

    def _running_target_benches(self) -> list[str]:
        """Targets that are up, and will therefore have their containers recreated mid-migration.

        Worth naming in the plan rather than after the prompt: it is the one consequence an
        operator can avoid by answering no and stopping them first.
        """
        if not self.target_benches:
            return []

        benches_manager = MigrationBenches(CLI_BENCHES_DIRECTORY)
        all_benches = benches_manager.get_all_benches()
        running = []
        for bench_name in self.target_benches:
            if bench_name not in all_benches:
                continue
            bench = MigrationBench(bench_name, all_benches[bench_name].parent, output=self.output)
            if bench.running or bench.workers_running:
                running.append(bench_name)
        return running

    def _build_plan(
        self,
        effective_prev_version: Version,
        bench_scope: list[tuple[str, Version]],
        running: list[str],
        numbered_steps: bool = True,
    ) -> Plan:
        """The one `Plan` behind both the pre-migration card and `--dry-run --json`: a fact
        added here reaches both, so the two can never show something the other forgot.
        `numbered_steps=False` leaves the numbered list out of the CARD only -- the services
        dry run renders the checklist in its place -- while the headline count comes from the
        same rows either way; the `--json` document always keeps them.
        """
        step_rows = self._plan_step_rows()
        steps = len(step_rows)
        # `effective_prev_version`, not `self.prev_version`: the latter is the SERVICES
        # ledger, so a bench-only upgrade read "re-running v1.0.0" while the bench in the
        # scope below was plainly moving from v0.19.0. The effective version is the lowest
        # thing actually being migrated, which is what the arrow is about.
        move = (
            f"[fm.warn]re-running v{self.current_version}[/fm.warn]"
            if effective_prev_version >= self.current_version
            else f"[fm.warn]v{effective_prev_version}[/fm.warn] → [fm.ok]v{self.current_version}[/fm.ok]"
        )
        plan = Plan(
            "migration plan",
            f"{move} [fm.muted]· {steps} step{'s' if steps != 1 else ''} · may take a while[/fm.muted]",
            from_version=str(effective_prev_version),
            to_version=str(self.current_version),
            services=self.global_services_need_migration,
            benches=[{"bench": name, "from_version": str(version)} for name, version in bench_scope],
        )

        scope = plan.section("scope")
        if self.global_services_need_migration:
            scope.fact("services", "fmx configuration, shared services (mariadb, nginx-proxy)")

        labelled = False
        for bench_name, bench_version in bench_scope:
            scope.fact(
                "benches" if not labelled else "",
                f"{bench_name}  [fm.muted]v{bench_version} →[/fm.muted] v{self.current_version}",
            )
            labelled = True

        if numbered_steps:
            for description, cost in step_rows:
                plan.step(description, cost)

        if running:
            warning = plan.section("warning")
            warning.fact("restart", f"{', '.join(running)} [fm.muted]· containers recreated[/fm.muted]")
            warning.fact("", f"[fm.muted]to avoid it: fmx stop {running[0]}, then migrate[/fm.muted]")

        self._add_step_declarations(plan, running)

        plan.section("docs").fact("manual", MIGRATION_DOCS_URL)
        return plan

    def _kept_steps(self) -> list[tuple]:
        """(migration, declaration) for every row the plan's numbered list and the checklist
        both show, in display order: each declared step THIS run's own `facts` check kept
        (the same check `_add_step_declarations` makes for `will change`/`untouched` -- a step
        whose facts say it will not run this time must not be listed as something this run
        does), or one fallback pair (declaration None) for a migration that does not declare
        every step."""
        kept = []
        for migration in self.migrations:
            if not getattr(migration, "declares_every_step", False):
                kept.append((migration, None))
                continue
            for declaration, facts_fn in declared_steps(migration):
                if not declaration.in_plan:
                    continue
                if facts_fn is not None and facts_fn() is None:
                    continue
                kept.append((migration, declaration))
        return kept

    def _plan_step_rows(self) -> list[tuple[str, str | None]]:
        """(description, cost) rows for the plan's numbered steps list: a migration declaring
        every step contributes each kept step's `does` -- else one row naming the migration
        itself, so a partial per-step list never reads as the whole plan (the same reasoning
        `declares_every_step` already applies to `untouched`), and never a bare version number
        standing in for an action. The headline above is built from `len()` of what this
        returns, so the two can never disagree on what "step" counts.
        """
        rows: list[tuple[str, str | None]] = []
        for migration, declaration in self._kept_steps():
            if declaration is None:
                rows.append((f"apply the v{migration.version} migration", None))
            else:
                rows.append((declaration.does, declaration.cost))
        return rows

    def _checklist_rows(self) -> tuple[list[tuple[str, str | None]], dict[StepDeclaration, int], dict[int, int]]:
        """The checklist's (label, annotation) rows: the SAME kept steps `_plan_step_rows`
        projects, so the dry run's static checklist, the live run's and the plan can never
        disagree -- plus the row-index maps the drive needs (by declaration, and by instance
        id for a non-declaring migration's one fallback row)."""
        rows: list[tuple[str, str | None]] = []
        step_rows: dict[StepDeclaration, int] = {}
        migration_rows: dict[int, int] = {}
        for migration, declaration in self._kept_steps():
            if declaration is None:
                migration_rows[id(migration)] = len(rows)
                rows.append((f"apply the v{migration.version} migration", None))
                continue
            step_rows[declaration] = len(rows)
            annotation = ONE_WAY_ANNOTATION if declaration.irreversible and declaration.area == "database" else None
            rows.append((declaration.does, annotation))
        return rows, step_rows, migration_rows

    def _open_services_checklist(self) -> ChecklistDrive | None:
        """Open the live checklist and hand every selected migration the drive. Services tier
        only: the bench tier opens its own tree instead (`_open_bench_checklist`)."""
        if not self.migrate_global_services:
            return None
        step_checklist = getattr(self.output, "step_checklist", None)
        if step_checklist is None:
            return None
        rows, step_rows, migration_rows = self._checklist_rows()
        if not rows:
            return None
        recorded = _RecordedChecklist(step_checklist(rows), rows)
        drive = ChecklistDrive(recorded, step_rows, migration_rows)
        self._run_record = ("services", recorded, None, None)
        for migration in self.migrations:
            migration._checklist_drive = drive
        return drive

    def _bench_child_rows(self) -> tuple[list[tuple[str, str | None]], dict[int, dict[StepDeclaration, int]]]:
        """One shared child-row list every migrating bench's parent repeats, plus the
        declaration -> row map per migration (keyed by id, an upgrade chain's migrations each
        drive only their own children). Row order is each migration's `bench_checklist_steps`
        -- its `migrate_bench` call order -- never the declarations' plan `order` ints."""
        children: list[tuple[str, str | None]] = []
        child_rows: dict[int, dict[StepDeclaration, int]] = {}
        for migration in self.migrations:
            names = getattr(migration, "bench_checklist_steps", ())
            # Same defensive read as the orchestrator's `_outcome_list`: a bare Mock() migration
            # auto-vivifies the attribute as a Mock, which is truthy and not iterable.
            if not isinstance(names, (tuple, list)) or not names:
                continue
            rows_for = child_rows.setdefault(id(migration), {})
            for name in names:
                declaration = getattr(getattr(migration, name), "_step_declaration", None)
                if declaration is None:
                    continue
                rows_for[declaration] = len(children)
                children.append((declaration.does, None))
        return children, child_rows

    def _open_bench_checklist(self) -> BenchChecklist | None:
        """The bench tier's tree: parent rows in the originally requested order -- a migrating
        bench carries its version arrow and the per-bench child steps, a parked or busy bench
        freezes − at once with the approved reason -- so the list's shape is settled before the
        first bench runs, and the bench loop only ever resolves rows that already exist."""
        if self.migrate_global_services or not self.migrations or not self._requested_bench_order:
            return None
        step_checklist = getattr(self.output, "step_checklist", None)
        if step_checklist is None:
            return None
        children, child_rows = self._bench_child_rows()
        scope_versions = dict(self._bench_scope)
        rows: list[tuple] = []
        parent_rows: dict[str, int] = {}
        frozen: list[tuple[int, str, str]] = []
        # One meta entry per row, same order: the --json result document walks the two together.
        bench_meta: list[dict] = []
        for name in self._requested_bench_order:
            if name in self.parked_benches:
                frozen.append((len(rows), name, self._parked_row_reasons.get(name, "parked mid-switch")))
                rows.append((name, None))
                bench_meta.append(
                    {"bench": name, "from_version": str(get_bench_migration_version(CLI_BENCHES_DIRECTORY / name))}
                )
            elif name in self.locked_out_benches:
                frozen.append((len(rows), name, BENCH_BUSY_ROW_REASON))
                rows.append((name, None))
                bench_meta.append(
                    {"bench": name, "from_version": str(get_bench_migration_version(CLI_BENCHES_DIRECTORY / name))}
                )
            elif name in scope_versions:
                parent_rows[name] = len(rows)
                rows.append((f"{name}   v{scope_versions[name]} -> v{self.current_version}", None, children))
                bench_meta.append({"bench": name, "from_version": str(scope_versions[name])})
        if not parent_rows:
            return None
        recorded = _RecordedChecklist(step_checklist(rows), rows)
        for index, name, reason in frozen:
            recorded.skipped(index, reason)
            self.output.step_noop(name, reason)
        checklist = BenchChecklist(recorded, parent_rows, child_rows, self.migrations[-1], self.output)
        self._run_record = ("bench", recorded, checklist, bench_meta)
        for migration in self.migrations:
            migration._bench_checklist = checklist
        return checklist

    def _run_migrations(self):
        """`execute_migrations` under the live checklist its tier owns -- the services tier's
        flat step list, the bench tier's per-bench tree -- or bare for a handler without the
        capability."""
        drive = self._open_services_checklist()
        checklist = self._open_bench_checklist() if drive is None else None
        if drive is None and checklist is None:
            self.orchestrator.execute_migrations()
            return
        try:
            self.orchestrator.execute_migrations()
        finally:
            # Detach and close BEFORE the error handler can run: frozen rows (including a ✖)
            # stay as plain text, failure output continues below them, and the rollback opens
            # its own checklist (`MigrationBase.down`).
            for migration in self.migrations:
                migration._checklist_drive = None
                migration._bench_checklist = None
            (drive if drive is not None else checklist).close()

    @staticmethod
    def _step_document_entry(row: dict, failed_reason: str | None) -> dict:
        """One recorded row as a document step. `reason` only where it means something: the
        skip's own reason, or the failure's exception message (the same sentence the console
        prints) -- never on `ran` or `not_run`."""
        outcome = _STEP_OUTCOMES[row["state"]]
        entry = {"step": row["label"], "outcome": outcome}
        if outcome == "skipped" and row["reason"]:
            entry["reason"] = row["reason"]
        elif outcome == "failed" and failed_reason:
            entry["reason"] = failed_reason
        return entry

    def checklist_result_document(self, ok: bool, failure: Exception | None = None) -> dict | None:
        """The closing `--json` document, read off the checklist's own recorded transitions --
        the rows the operator watched, never a second computation. None when no live checklist
        opened (dry runs keep their plan document; nothing-to-do runs print nothing new)."""
        if self._run_record is None:
            return None
        tier, recorded, checklist, bench_meta = self._run_record
        failed_reason = str(failure) if failure is not None and str(failure) else None
        if tier == "services":
            document = {
                "kind": "result",
                "ok": ok,
                "from_version": str(self._effective_prev_version),
                "to_version": str(self.current_version),
                "steps": [self._step_document_entry(row, failed_reason) for row in recorded.rows],
            }
            if not ok and self.rollback_ran:
                reverted: list[str] = []
                incomplete: list[str] = []
                for migration in self.undo_stack:
                    for source, target in (("rollback_reverted", reverted), ("rollback_incomplete", incomplete)):
                        value = getattr(migration, source, None)
                        if isinstance(value, list):
                            target.extend(value)
                outcome = "complete" if not incomplete else ("incomplete" if reverted else "failed")
                document["rollback"] = {"outcome": outcome, "reverted": reverted, "incomplete": incomplete}
            return document

        benches = []
        for row, meta in zip(recorded.rows, bench_meta, strict=True):
            state = row["state"]
            outcome = {"ran": "migrated", "skipped": "skipped", "failed": "failed"}.get(state, "not_run")
            entry: dict = {"bench": meta["bench"], "from_version": meta["from_version"]}
            if outcome == "migrated":
                entry["to_version"] = str(self.current_version)
            entry["outcome"] = outcome
            if outcome == "skipped" and row["reason"]:
                entry["reason"] = row["reason"]
            elif outcome == "failed":
                bench_reason = checklist.bench_reasons.get(meta["bench"])
                if bench_reason:
                    entry["reason"] = bench_reason
            # A bench whose steps were never entered carries NO steps array, same as the
            # screen's one-line parked/busy/pending rows.
            if row["children"] is not None and outcome in ("migrated", "failed"):
                bench_reason = checklist.bench_reasons.get(meta["bench"]) if outcome == "failed" else None
                entry["steps"] = [
                    self._step_document_entry(child, bench_reason)
                    for child in row["children"]
                    if not child["synthetic"]
                ]
            if outcome == "failed":
                rollback = checklist.bench_rollbacks.get(meta["bench"])
                if rollback is not None:
                    entry["rollback"] = rollback
            benches.append(entry)
        return {"kind": "result", "ok": ok, "benches": benches}

    def _emit_result_document(self, ok: bool, failure: Exception | None = None) -> None:
        """Live `--json` runs only: the dry run's document is the plan, and the live plan path
        never prints a data document, so this is the run's single one."""
        if not self.output.wants_structured_data or self.dry_run:
            return
        document = self.checklist_result_document(ok, failure)
        if document is not None:
            self.output.print_data(document)

    def _add_step_declarations(self, plan: Plan, running: list[str]) -> None:
        """One pass over every selected migration's `@step` declarations, building the
        sections the engine step's own facts (`database`) and every other declared step share:
        `will change`, one block per area, `downtime`, `if it fails`, and `untouched` -- the
        complement of `PLAN_AREAS` against the areas actually declared THIS run, so a step
        whose own check says it will not run (no `facts` row) never counts as declaring one.
        """
        contributions: list[tuple[StepDeclaration, list]] = []
        for migration in self.migrations:
            for declaration, facts_fn in declared_steps(migration):
                if not declaration.in_plan:
                    continue
                if facts_fn is None:
                    # No `changes`/`cost` beyond `does`: that text is already the row `will
                    # change` prints for this area, so a second row here would just repeat the
                    # label as its own value instead of adding anything.
                    if declaration.changes is None and declaration.cost is None:
                        rows = []
                    else:
                        value = declaration.changes or declaration.does
                        rows = [Fact(declaration.does, f"{value} ({declaration.cost})" if declaration.cost else value)]
                else:
                    rows = facts_fn()
                    if rows is None:
                        continue
                contributions.append((declaration, rows))

        if not contributions:
            self._add_untouched_section(plan, set())
            return

        will_change = plan.section("will change")
        seen_areas: list[str] = []
        area_sections: dict[str, Section] = {}
        for declaration, rows in contributions:
            if declaration.area not in seen_areas:
                seen_areas.append(declaration.area)
                will_change.fact(declaration.area, declaration.changes or declaration.does)
            area_section = area_sections.get(declaration.area)
            if area_section is None:
                area_section = plan.section(declaration.area)
                area_sections[declaration.area] = area_section
            area_section.facts.extend(rows)

        stopping = [d for d, _ in contributions if d.stops_benches]
        if stopping:
            downtime = plan.section("downtime")
            names = ", ".join(running) if running else "every targeted bench"
            for declaration in stopping:
                downtime.fact(declaration.area, f"{names} -- down while '{declaration.does}' runs")

        on_failure = plan.section("if it fails")
        on_failure.fact("on failure", _ON_FAILURE_OUTCOMES.get(self.on_failure, self.on_failure))
        on_failure.fact("", "a different outcome is --on-failure's choice, not fixed")

        # `irreversible` names a step whose own change has no built-in undo -- recovery is the
        # KEPT backup alone. --skip-backup/--skip-db-backup is the one switch that removes that
        # backup, so the combination (not the flag by itself) is what actually leaves this run
        # with no route back; "if it fails" is where an operator already reads the consequence
        # of the current run's settings, which is why the sentence lives here and not a second
        # time in the `database` block above.
        if (self.skip_backup or self.skip_db_backup) and any(
            d.irreversible and d.area == "database" for d, _ in contributions
        ):
            on_failure.say("The database change cannot be undone: --skip-db-backup leaves no backup to restore.")

        self._add_untouched_section(plan, set(seen_areas))

    def _add_untouched_section(self, plan: Plan, declared_areas: set[str]) -> None:
        """Only ever rendered by a migration that says it declared ALL of its steps.

        The complement is only checkable when the declarations are complete: a migration
        that does not declare every step may still rewrite benches or services from one that
        carries no declaration at all, so listing `benches` here because nothing declared it
        would tell an operator their benches are safe while the run is about to rewrite them
        anyway. An absent section says nothing; a wrong one is worse.
        """
        if not all(getattr(migration, "declares_every_step", False) for migration in self.migrations):
            return
        untouched_areas = [area for area in PLAN_AREAS if area not in declared_areas]
        if not untouched_areas:
            return
        untouched = plan.section("untouched")
        for area in untouched_areas:
            untouched.fact(area, "no selected step declared a change here")

    def _execute(self):  # noqa: PLR0911 - each early return is a distinct terminal outcome (nothing-to-do, unknown version, dry run, abort, failure policy)
        """The migration run itself; `execute` holds the host grip around it."""

        global_services_version_outdated = self.rerun or (self.prev_version < self.current_version)
        global_services_need_migration = self.migrate_global_services and global_services_version_outdated
        self.global_services_need_migration = global_services_need_migration
        benches_need_migration = self.rerun or self._check_benches_need_migration()

        if not global_services_need_migration and not benches_need_migration:
            # Returns BEFORE discovery, so neither dry-run message below is reachable from here.
            # Callers own saying "nothing to do": `commands/migrate.py` reports it per bench and
            # `commands/services/migrate.py` pre-checks the tier.
            return True

        effective_prev_version = self.prev_version
        if benches_need_migration:
            min_bench_version = self._get_minimum_bench_version()
            effective_prev_version = min(self.prev_version, min_bench_version)

        # --rerun needs a floor below current_version because discovery's strict `<` would
        # otherwise exclude the current version's migrations. The floor is the release's own
        # .devN marker (PEP 440 sorts it just below the release), so only this release's
        # migrations re-run; never computed by decrementing minor, which underflows on x.0.0.
        if self.rerun and effective_prev_version >= self.current_version:
            floor = Version(f"{self.current_version.base_version}.dev0")
            effective_prev_version = min(effective_prev_version, floor)
        self._effective_prev_version = effective_prev_version

        # 0.0.0 (unknown) refuses exactly like below-minimum does: the validator prints the
        # message that names what to fix. It is checked HERE, before discovery, because
        # discovery from 0.0.0 selects every migration ever shipped.
        if effective_prev_version == Version("0.0.0") or effective_prev_version < MINIMUM_SUPPORTED_VERSION:
            self.validator.validate_version_support(effective_prev_version)
            return False

        self.migrations = self.discovery.discover_migrations(effective_prev_version, self.current_version, self)

        # Computed once: `--dry-run --json` and the card's "benches" fact must read the same
        # scope, never two independent loops over `target_benches` that could drift apart.
        bench_scope: list[tuple[str, Version]] = []
        if benches_need_migration and self.target_benches:
            benches_manager = MigrationBenches(CLI_BENCHES_DIRECTORY)
            all_benches = benches_manager.get_all_benches()
            for bench_name in self.target_benches:
                if bench_name in self.exclude_benches or bench_name not in all_benches:
                    continue
                bench_version = get_bench_migration_version(all_benches[bench_name].parent)
                if bench_version >= self.current_version:
                    continue
                bench_scope.append((bench_name, bench_version))
            self._bench_scope = bench_scope

        if self.migrations:
            running = self._running_target_benches()
            # The services dry run swaps the plan's numbered list for the same checklist the
            # live run drives, rendered static: rows from the same source (`_checklist_rows`),
            # so the two can never disagree. Bench-tier dry runs keep the numbered list.
            static_checklist = (
                self.dry_run
                and self.migrate_global_services
                and not self.output.wants_structured_data
                and getattr(self.output, "step_checklist", None) is not None
            )
            plan = self._build_plan(effective_prev_version, bench_scope, running, numbered_steps=not static_checklist)

            # The caller wraps this whole run in a spinner, and a spinner is a LIVE region: it
            # repaints over whatever is beneath it. Rendered inside one, the card's first rows
            # came out with `Starting migration...` sitting on top of them, and questionary
            # redrew the prompt a second time. Both go outside the live region instead.
            with temporary_stop(self.output):
                if self.output.wants_structured_data:
                    # A `--json` caller gets the plan document instead of the card, never both,
                    # so stdout stays one document rather than a card's text sitting ahead of it.
                    if self.dry_run:
                        self.output.print_data(plan.document())
                else:
                    self.output.print_data(plan.render())

                if self.dry_run:
                    # The scriptable plan viewer: the plan above IS the output, and the
                    # non-interactive path without --yes is a refusal by design, so this is the
                    # only way automation can see it. Exit clean, touch nothing, never prompt.
                    if static_checklist:
                        self.output.step_checklist(self._checklist_rows()[0]).close()
                    self.output.print("Dry run: nothing migrated", emoji_code="")
                    return True

                if not self.auto_proceed:
                    continue_migration = self.output.prompt_ask(
                        prompt="Do you want to proceed?",
                        choices=[
                            {"name": "yes - Start migration", "value": "yes"},
                            {"name": "no - Abort and revert to previous fmx version (default)", "value": "no"},
                        ],
                        default="no",
                        required_flag="--yes",
                    )
                else:
                    continue_migration = "yes"
                    self.output.print("Proceeding with migration (--yes)", emoji_code="")

            if continue_migration == "no":
                blocks.aborted(self.output, "nothing was migrated")
                blocks.hint(
                    self.output,
                    command=f"uv tool install frappe-manager=={self.prev_version.version!s}",
                    because=f"reverts to v{self.prev_version.version!s}",
                )
                return False

        if self.dry_run:
            # Reached when something needed migrating but discovery selected nothing to show; the
            # shown-plan path returned above. NOT the already-current case, which the gate at the
            # top of this method returns before discovery ever runs.
            if self.output.wants_structured_data:
                self.output.print_data(self._build_plan(effective_prev_version, bench_scope, []).document())
            self.output.print("Dry run: nothing migrated", emoji_code="")
            return True

        # The undo stack is synced BEFORE each error handler runs, not only on success: a
        # migration that FAILED is exactly the one whose `down()` must run, and it is on the
        # orchestrator's stack (appended before `up()`). Syncing only on the success path left
        # the executor's copy empty on failure, so `_rollback_all` iterated nothing and
        # "Rollback complete." was printed with every backup unrestored and the half-migrated
        # state left in place.
        try:
            self._run_migrations()
        except MigrationExceptionInBench as e:
            self.undo_stack = self.orchestrator.undo_stack
            ok = self.error_handler.handle_bench_migration_failure(e)
            self._emit_result_document(ok, failure=e)
            return ok
        except KeyboardInterrupt:
            # KeyboardInterrupt is a BaseException, so `except Exception` above never sees it --
            # this handler exists so Ctrl+C mid-migration still gets a rollback, halt and record
            # instead of abandoning a half-migrated host. Routed through the same --on-failure
            # policy as any other failure, then re-raised so the exit status stays an interrupt
            # (a second Ctrl+C during the prompt still raises straight through).
            self.undo_stack = self.orchestrator.undo_stack
            self.output.info("Interrupted mid-migration (Ctrl+C)")
            self.error_handler.handle_system_migration_failure(Exception("interrupted by Ctrl+C"))
            raise
        except typer.Exit:
            # A funnel refusal (parked-datadir guard in start_service/restart_service/
            # start_disabled_database_service, reached here via _ensure_global_services_running)
            # already printed its own reason and touched nothing -- undo_stack is still empty, so
            # routing it through handle_system_migration_failure would print a second, generic
            # "Migration failed" and attempt a rollback of a run that never started.
            raise
        except Exception as e:
            self.undo_stack = self.orchestrator.undo_stack
            ok = self.error_handler.handle_system_migration_failure(e)
            self._emit_result_document(ok, failure=e)
            return ok

        self.undo_stack = self.orchestrator.undo_stack
        self.error_handler.finalize_success()
        self._emit_result_document(ok=True)
        # A HINT, never a prune: fm cleanup is command-triggered only (`fm prune`,
        # `fm services prune`). Migrations never delete backups as a side effect --
        # the operator decides when history goes.
        self._hint_backup_growth()
        return True

    def _hint_backup_growth(self):
        """After a successful run, say how much old backup history the touched locations
        carry beyond the configured retention, and which command trims it. Print-only."""
        from frappe_manager.migration_manager.backup_manager import CLI_MIGARATIONS_DIR
        from frappe_manager.utils.prune import dir_size, format_size, stale_sessions

        keep = self.fm_config_manager.prune.keep_backup_sessions
        hints: list[tuple[str, list[Path]]] = []
        if self.global_services_need_migration:
            hints.append(("fmx services prune", stale_sessions(CLI_MIGARATIONS_DIR / "migrations", keep)))
        for bench_name, bench_data in self.migrate_benches.items():
            if bench_data["exception"] is None:
                root = CLI_BENCHES_DIRECTORY / bench_name / "backups" / "migrations"
                hints.append((f"fmx prune {bench_name}", stale_sessions(root, keep)))

        for command, stale in hints:
            if not stale:
                continue
            size = sum(dir_size(p) for p in stale)
            blocks.hint(
                self.output,
                command=command,
                because=f"{len(stale)} backup session(s) beyond the configured keep of {keep} ({format_size(size)})",
            )

    def set_bench_data(
        self,
        bench: MigrationBench,
        exception=None,
        migration_version: Version | None = None,
        traceback_str: str | None = None,
    ):
        self.migrate_benches[bench.name] = {
            "object": bench,
            "exception": exception,
            "last_migration_version": migration_version,
            "traceback": traceback_str,
        }

    def rollback(self):
        """
        Rollback the migration.

        DEPRECATED: Use orchestrator.rollback_migrations() instead.
        This method is kept for backward compatibility.
        """
        self.orchestrator.undo_stack = self.undo_stack
        self.orchestrator.rollback_migrations()
