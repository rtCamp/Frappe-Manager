import functools
import re
from abc import ABC
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_BENCHES_DIRECTORY, CLI_DIR, COMMON_SITE_CONFIG_FILE
from frappe_manager.docker import DockerException
from frappe_manager.logger import get_logger
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.bench_migration_state import get_bench_migration_version
from frappe_manager.migration_manager.migration_constants import DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS
from frappe_manager.migration_manager.migration_exceptions import (
    MigrationExceptionInBench,
    TerminalRollbackFailure,
)
from frappe_manager.migration_manager.migration_helpers import (
    MigrationBench,
    MigrationBenches,
    MigrationServicesManager,
    consume_bench_was_running,
    record_bench_was_running,
)
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.output_manager import blocks
from frappe_manager.services_manager.database_service_manager import (
    DatabaseServerServiceInfo,
    DatabaseServiceManager,
    MariaDBManager,
)
from frappe_manager.services_manager.postgres_service_manager import PostgresManager
from frappe_manager.site_manager.bench_config import DatabaseEngine, read_sites_on_disk
from frappe_manager.site_manager.modules import db_tls
from frappe_manager.site_manager.modules.compose_shape import container_transit_path
from frappe_manager.utils.helpers import capture_and_format_exception
from frappe_manager.utils.prune import format_size
from frappe_manager.utils.site import host_bench_dir

# `untouched` in a migration plan is checked against this closed set. Adding an area here
# that no step ever declares is a true, checkable "nothing here changed" -- the alternative,
# a step asserting it left an area alone, is unverifiable boilerplate (see StepDeclaration).
PLAN_AREAS: tuple[str, ...] = ("database", "compose", "ssl", "proxy", "benches", "config")


@dataclass(frozen=True)
class StepDeclaration:
    """`order` is DISPLAY ONLY: the migration still calls its steps in its own hand-ordered,
    load-bearing sequence, and nothing here may be read to decide when or whether a step runs.

    `facts` names a zero-argument instance method, resolved by NAME rather than bound at
    decoration time because the method it points at is defined later in the same class body.
    It returns the step's own plan rows, or None when the step's own check (never this
    declaration) says it will not run this time. A step with no `facts` companion is assumed
    to always run and contributes one row built from `does`/`changes`/`cost` alone.
    """

    area: str
    order: int
    does: str
    cost: str | None = None
    changes: str | None = None
    irreversible: bool = False
    keeps: str | None = None
    undo: str | None = None
    stops_benches: bool = False
    facts: str | None = None
    # False only on a declaration that GROUPS already-declared member steps for the bench
    # checklist's per-bench rows: the plan (and the services checklist projected from the same
    # kept steps) already lists the members one by one, so listing the group too would count
    # the same work twice.
    in_plan: bool = True


def step(
    *,
    area: str,
    order: int,
    does: str,
    cost: str | None = None,
    changes: str | None = None,
    irreversible: bool = False,
    keeps: str | None = None,
    undo: str | None = None,
    stops_benches: bool = False,
    facts: str | None = None,
    in_plan: bool = True,
):
    """A step declares what it WOULD do, for the plan an operator reads before confirming --
    never when or whether it runs. Lives as a decorator so the declaration sits in the same
    diff as the behaviour it describes; the migration's own hand-ordered call sequence is what
    actually decides execution.
    """
    declaration = StepDeclaration(
        area=area,
        order=order,
        does=does,
        cost=cost,
        changes=changes,
        irreversible=irreversible,
        keeps=keeps,
        undo=undo,
        stops_benches=stops_benches,
        facts=facts,
        in_plan=in_plan,
    )

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            drive = getattr(self, "_checklist_drive", None)
            if drive is None:
                return fn(self, *args, **kwargs)
            return drive.drive_step(self, declaration, lambda: fn(self, *args, **kwargs))

        wrapper._step_declaration = declaration
        return wrapper

    return decorator


def declared_steps(migration: "MigrationBase") -> list[tuple[StepDeclaration, Callable | None]]:
    """Every `@step`-declared method on `migration`'s class, in `order`, paired with its facts
    companion bound to THIS instance. Read off the class bodies (base classes first), never an
    instance: the decorator stamps the function at class-body time, before any instance exists
    to stamp instead. Walked in definition order rather than `dir()`'s alphabetical order
    because the sort below is stable, making definition order the tie-break for two steps
    sharing an `order` -- the checklist drives rows in this order, so a tie must fall the way
    the class body reads, never the way the method names happen to sort.
    """
    declarations: dict[str, StepDeclaration] = {}
    for klass in reversed(type(migration).__mro__):
        for name, member in vars(klass).items():
            declaration = getattr(member, "_step_declaration", None)
            if declaration is not None:
                declarations[name] = declaration
    found = []
    for declaration in declarations.values():
        facts_fn = getattr(migration, declaration.facts) if declaration.facts else None
        found.append((declaration, facts_fn))
    return sorted(found, key=lambda pair: pair[0].order)


# The one generic skip annotation (operator-approved wording). Per-step prose variants are a
# separate approval away: `skipped(i, reason)` already takes arbitrary text, so only this
# constant would change.
CHECKLIST_SKIP_REASON = "nothing to do"


class ChecklistDrive:
    """Drives an open step checklist from the services tier's own execution.

    One-way arrow (B131/B239): the display reads execution's signals, execution never reads
    the display, and no step state is persisted anywhere -- "already done?" is re-derived
    from disk by each step's own `facts` check at the moment the step is called.
    """

    def __init__(self, handle, step_rows: dict[StepDeclaration, int], migration_rows: dict[int, int] | None = None):
        self.handle = handle
        self.step_rows = step_rows
        # A migration that declares no steps gets one fallback row -- its whole `up()` is the
        # step -- keyed by instance id, since it has no declarations to key on.
        self.migration_rows = migration_rows or {}

    def drive_step(self, migration, declaration: StepDeclaration, call: Callable):
        index = self.step_rows.get(declaration)
        if index is None:
            # No row: this step's facts said "no work" when the rows were built, so the plan
            # filtered it and there is nothing to display.
            return call()
        facts_fn = getattr(migration, declaration.facts) if declaration.facts else None
        if facts_fn is not None and facts_fn() is None:
            # Re-derived NOW, not read from the plan: an earlier step may have done the work
            # since the rows were built. The body is not called -- a no-op shown as done is
            # the B149 lie; − with its reason is the honest glyph.
            self.handle.skipped(index, CHECKLIST_SKIP_REASON)
            migration.output.step_noop(declaration.does, CHECKLIST_SKIP_REASON)
            return None
        self.handle.start(index)
        try:
            result = call()
        except BaseException:
            # Freeze the running row as ✖ (Ctrl+C included) and let today's failure path
            # continue unchanged below the region.
            self.handle.failed(index)
            raise
        self.handle.done(index)
        return result

    def skip_step(self, migration, declaration: StepDeclaration) -> None:
        """A step whose own call-site condition held it back: the row still resolves to − with
        its reason instead of vanishing. A row appearing or disappearing mid-run changes the
        list's shape while it is being read; one that resolves to skipped tells the truth that
        the step existed and found no work -- the display reads what execution decided."""
        index = self.step_rows.get(declaration)
        if index is None:
            return
        self.handle.skipped(index, CHECKLIST_SKIP_REASON)
        migration.output.step_noop(declaration.does, CHECKLIST_SKIP_REASON)

    def drive_migration(self, migration, call: Callable):
        index = self.migration_rows.get(id(migration))
        if index is None:
            return call()
        self.handle.start(index)
        try:
            result = call()
        except BaseException:
            self.handle.failed(index)
            raise
        self.handle.done(index)
        return result

    def close(self):
        self.handle.close()


class BenchChecklist:
    """The bench tier's tree checklist: one parent row per targeted bench, driven from the
    bench loop (`MigrationBase.migrate_benches`); children are the per-bench step rows, driven
    by the same @step wrapper through a `ChecklistDrive` scoped to one bench iteration
    (`open_bench`). Same one-way arrow as the services drive: a parent freezes when its bench
    actually completes or fails, never ahead of it.
    """

    def __init__(self, handle, parent_rows: dict[str, int], child_rows: dict[int, dict], final_migration, output):
        self.handle = handle
        self.parent_rows = parent_rows
        # Keyed by id(migration), like the services drive's fallback rows: an upgrade chain's
        # migrations share one per-bench child list, each driving only its own rows.
        self.child_rows = child_rows
        # Only the LAST migration's completion freezes the ✔: on a chain the same bench is
        # migrated once per migration, and freezing after the first would claim the bench
        # finished while later migrations still owe it work.
        self.final_migration = final_migration
        self.output = output
        # Filled as benches resolve, read by the executor's --json result document: the failed
        # bench's console reason, and what ITS inline undo actually put back -- a slice of the
        # migration's own rollback_reverted/rollback_incomplete, delimited by the marks taken
        # at open_bench so one migration's lists can serve several benches.
        self.bench_reasons: dict[str, str] = {}
        self.bench_rollbacks: dict[str, dict] = {}
        self._rollback_marks: dict[str, tuple[int, int]] = {}

    def open_bench(self, migration, bench_name: str) -> "ChecklistDrive | None":
        parent = self.parent_rows.get(bench_name)
        if parent is None:
            return None
        self._rollback_marks[bench_name] = (len(migration.rollback_reverted), len(migration.rollback_incomplete))
        self.handle.start(parent)
        return ChecklistDrive(self.handle.child_view(parent), self.child_rows.get(id(migration), {}))

    def bench_done(self, migration, bench_name: str) -> None:
        parent = self.parent_rows.get(bench_name)
        if parent is not None and migration is self.final_migration:
            self.handle.done(parent)

    def bench_failed(self, bench_name: str, migration=None, reason: str | None = None) -> None:
        parent = self.parent_rows.get(bench_name)
        if parent is not None:
            self.handle.failed(parent)
        if reason:
            self.bench_reasons[bench_name] = reason
        if migration is not None:
            reverted_mark, incomplete_mark = self._rollback_marks.get(bench_name, (0, 0))
            reverted = list(migration.rollback_reverted)[reverted_mark:]
            incomplete = list(migration.rollback_incomplete)[incomplete_mark:]
            # The B149 three-way, named: everything back, some things back, nothing back.
            outcome = "complete" if not incomplete else ("incomplete" if reverted else "failed")
            self.bench_rollbacks[bench_name] = {"outcome": outcome, "reverted": reverted, "incomplete": incomplete}

    def close(self) -> None:
        self.handle.close()


FM_IMAGE_PATTERN = re.compile(r"(ghcr\.io/rtcamp/frappe-manager-[^:]+):v[0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+)?")


class MigrationBase(ABC):
    version: Version = Version("0.0.0")
    benches_dir: Path = CLI_BENCHES_DIRECTORY
    skip: bool = False
    # Set True only by a migration whose every step carries a `@step` declaration. It is what
    # lets the plan print an `untouched` section: the complement is checkable only when the
    # declarations are complete, and claiming an area is untouched because nobody declared it
    # would be a promise made out of an omission.
    declares_every_step: bool = False
    migration_executor = None
    # Set by the executor for the span of the live run, one tier each: the @step wrapper reads
    # `_checklist_drive` to drive its row. The services tier sets it once for the whole run;
    # the bench tier sets it per bench iteration (`migrate_benches`), scoped to that bench's
    # child rows through `BenchChecklist.open_bench`. With neither set the wrapper is inert.
    _checklist_drive: "ChecklistDrive | None" = None
    # The bench tier's tree (`BenchChecklist`), set by the executor alongside the run; the
    # bench loop drives parent rows from it and opens the per-bench child scope above.
    _bench_checklist: "BenchChecklist | None" = None
    # Method names of the steps `migrate_bench` calls, in CALL order -- the bench checklist's
    # per-bench child rows. Row order comes from this tuple, never the declarations' `order`
    # ints, which carry plan positions (a step shared with the services tier sits at its
    # services call position there).
    bench_checklist_steps: tuple[str, ...] = ()
    # (handle, {id(backup): row}) while this migration's own `down()` has its rollback
    # checklist open; `_restore_and_track` drives a row as its restore completes.
    _rollback_checklist = None

    @property
    def rollback_incomplete(self) -> list[str]:
        """Named items THIS run's `down()` could not actually put back: a missing backup, an
        engine rung that warned instead of restoring, a bench that never came back up, a
        network never recreated. Filled by `down()` and whatever it calls, read by the
        orchestrator once `down()` returns, so the closing line can name what is still broken
        instead of the mere fact that rollback code ran.

        A lazy per-instance list rather than one set in `__init__`: several tests build a
        migration via `__new__` (bypassing `__init__` entirely) to exercise one rollback method
        in isolation, and a class-level mutable default would hand every instance the SAME list.
        """
        incomplete = self.__dict__.get("_rollback_incomplete")
        if incomplete is None:
            incomplete = self.__dict__["_rollback_incomplete"] = []
        return incomplete

    @property
    def rollback_reverted(self) -> list[str]:
        """The counterpart to `rollback_incomplete`: what `down()` verified it actually put
        back, so "some things reverted, X did not" can be told apart from "nothing could be
        reverted" instead of both collapsing into one generic failure line."""
        reverted = self.__dict__.get("_rollback_reverted")
        if reverted is None:
            reverted = self.__dict__["_rollback_reverted"] = []
        return reverted

    @property
    def _announced_restores(self) -> set[tuple[int, str]]:
        """Which (backup, label) pairs `_restore_and_track` has already announced this rollback.
        The restores themselves are DELIBERATELY repeated -- the generic loop in `down()` and the
        per-step undo methods each restore defensively, because none can afford to assume the
        others ran -- and only the console echo is deduplicated. Keyed on the pair, not either
        half alone: identity alone would let the generic loop's path-string announcement swallow
        the labelled line, and label alone could hide a different file sharing label text.
        Lazy for the same `__new__`-in-tests reason as the two lists above."""
        announced = self.__dict__.get("_announced_restore_keys")
        if announced is None:
            announced = self.__dict__["_announced_restore_keys"] = set()
        return announced

    def __init__(self, output_handler: OutputHandler | None = None):
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="migration")

        from frappe_manager.utils.helpers import get_current_fm_version, get_docker_image_tag

        self._current_fm_version = get_current_fm_version()
        self.is_dev_environment = self._detect_dev_environment()
        self.effective_image_tag = get_docker_image_tag()

    def _detect_dev_environment(self) -> bool:
        from packaging.version import Version as PV

        parsed = PV(self._current_fm_version)
        return parsed.is_devrelease or parsed.is_prerelease

    def _get_image_tag_for_migration(self) -> str:
        import os

        # Checked BEFORE the dev/stable split, not folded into it: `effective_image_tag` is
        # ALREADY the override when one is set (`get_docker_image_tag`), but a stable build threw
        # that away and used `self.version.version_string()` unconditionally, so an operator
        # mirroring images under a custom tag got the retag writing the stock `vX.Y.Z` tag while
        # `fmx start`'s own preflight (and everything else `fm_image()` touches) checked the
        # override -- the two halves of one escape hatch disagreeing.
        if os.getenv("FMX_DOCKER_IMAGE_TAG"):
            tag = self.effective_image_tag
            self.logger.info(f"FMX_DOCKER_IMAGE_TAG override: using image tag {tag}")
            return tag
        if self.is_dev_environment:
            tag = self.effective_image_tag
            self.logger.info(f"Dev environment detected: using image tag {tag}")
            return tag
        tag = self.version.version_string()
        self.logger.info(f"Stable environment: using image tag {tag}")
        return tag

    def retag_fm_images(self, services: MutableMapping, filename: str) -> bool:
        """Point every fm image in an ALREADY-LOADED compose `services` mapping at this
        migration's tag; returns whether anything moved.

        Takes the loaded mapping rather than a path on purpose: a caller that backs the file
        up inside its own read/write pass would otherwise capture an already-re-tagged file,
        and the backup a rollback restores would carry the new tags.
        """
        effective_tag = self._get_image_tag_for_migration()
        changed = False

        for service_name, service_config in services.items():
            if "image" not in service_config:
                continue

            old_image = service_config["image"]
            new_image = FM_IMAGE_PATTERN.sub(rf"\1:{effective_tag}", old_image)

            if new_image == old_image:
                continue

            old_tag_match = re.search(r":v([0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+)?)", old_image)
            old_tag = old_tag_match.group(1) if old_tag_match else "unknown"

            service_config["image"] = new_image
            changed = True
            blocks.row(self.output, "retag", f"{service_name} in {filename}: v{old_tag} -> {effective_tag}")

        return changed

    def pull_bench_images(self, bench: MigrationBench) -> None:
        """Fetch this migration's image tags for a bench. Call before any `compose up`: both
        migrations start benches with `pull="never"`, so a re-tag without this leaves the
        bench down on an image that was never fetched.

        Pulls only the services whose image is not already on this daemon: a blind
        `compose pull` re-fetches every declared image, including fm's own mutable-tag
        frappe/nginx pair that THIS retag may have just pointed at a version already present
        (built here, or restored from an image cache) -- pulling it anyway re-points that tag
        at whatever the registry serves right now, discarding the bytes the retag meant to keep.
        """
        from frappe_manager.utils.site import stock_image_present

        missing = [
            service
            for service, info in bench.compose_file_manager.get_all_images().items()
            if not stock_image_present(bench.docker, info)
        ]
        if missing:
            # Streamed: a migration pulls a bench's whole image set, and a captured pull made
            # the longest step of an upgrade the one with nothing on screen. A non-zero exit
            # raises from the stream itself, which is why the exit code is no longer read.
            try:
                bench.compose.pull(services=missing)
            except DockerException as e:
                raise MigrationExceptionInBench(
                    f"Failed to pull images for {bench.name}. Docker pull failed."
                ) from e

        blocks.fact(self.output, "Images ready", self._get_image_tag_for_migration())

    def init(self):
        if getattr(self, "services_manager", None) is not None:
            # A plan's facts companion may have already called this (to read the services
            # compose, or the backup location it will use) before `up()` ever does. Rebuilding
            # the managers here would hand `backup_manager` a SECOND session timestamp, so a
            # path already shown in the plan would stop matching where the real backup lands.
            return
        # The kind-scoped backup policy is wired into the two chokepoints ONCE, here:
        # every file backup flows through BackupManager.backup (gated at construction),
        # every per-site dump through bench_db_backup (gated at its top). Individual
        # migrations never consult the flags.
        executor = self.migration_executor
        skip_files = bool(executor) and (executor.skip_backup or executor.skip_config_backup)
        self.backup_manager = BackupManager(
            name=str(self.version), benches_dir=self.benches_dir, skip_file_backups=skip_files
        )
        self.benches_manager = MigrationBenches(self.benches_dir)
        self.services_manager: MigrationServicesManager = MigrationServicesManager(services_path=CLI_DIR / "services")

    def set_migration_executor(self, migration_executor):
        self.migration_executor = migration_executor
        if hasattr(migration_executor, "output"):
            self.output = migration_executor.output

    def get_rollback_version(self):
        return self.version

    def up(self):
        """Run this migration: services tier (when targeted), then the bench loop.

        VERIFICATION CONVENTION: there is deliberately no separate verify() hook. Any
        exception raised anywhere in here triggers the error handler's rollback/halt, so
        a migration verifies its own work by ENDING its hook with a health check that
        raises -- exactly what v1.0.0 does with wait_till_db_start() after
        bringing the engine up. Do not return with the world unverified.
        """
        if self.skip:
            return True

        drive = self._checklist_drive
        if drive is None:
            return self._run_up()
        # A migration with no declarations is one checklist row; one that declares every step
        # has no fallback row and its steps drive themselves from inside `_run_up`.
        return drive.drive_migration(self, self._run_up)

    def _run_up(self):
        self.output.print(f"[bold][fm.info]Migration for v{self.version!s}[/fm.info][/bold]", emoji_code=":package:")

        self.init()

        if self.migration_executor and self.migration_executor.global_services_need_migration:
            self.services_basic_backup()
            self.migrate_services()

        self.migrate_benches()

    def down(self):
        self.output.change_head(f"Working on v{self.version!s} rollback")
        self.rollback_incomplete.clear()
        self.rollback_reverted.clear()
        self._announced_restores.clear()

        checklist = self._open_rollback_checklist()
        try:
            for bench_name, bench_data in self.migration_executor.migrate_benches.items():
                if not bench_data["exception"]:
                    self.undo_bench_migrate(bench_data["object"])

            for backup in self.backup_manager.backups:
                if not backup.allow_restore:
                    # Deliberately not meant to come back this way (e.g. a `park_directory` entry
                    # the engine ladder restores on its own terms) -- `restore()` returning None here
                    # is the design, not a failure, and must never read as one below.
                    continue
                self._restore_and_track(backup, str(backup.src))

            self.backup_manager.cleanup_new_files()

            # A ladder that exhausted every rung raises `TerminalRollbackFailure` -- correctly,
            # there is nothing left to retry -- but this migration's own success/incomplete/failed
            # line below is still true and still owed to the operator; deferring the raise past it
            # is what lets it print instead of being skipped by the exception escaping first.
            pending_failure: TerminalRollbackFailure | None = None
            try:
                self.undo_services_migrate()
            except TerminalRollbackFailure as e:
                pending_failure = e
        finally:
            # Closed before the outcome lines so they land below the frozen rows, and the
            # closing line in `migration_error_handler._rollback_all` stays the LAST word.
            if checklist is not None:
                checklist[0].close()
                self._rollback_checklist = None

        if not self.rollback_incomplete:
            self.output.effect(f"[bold]v{self.version!s}[/bold] rollback successful")
        elif self.rollback_reverted:
            named = ", ".join(dict.fromkeys(self.rollback_incomplete))
            self.output.display_error(
                f"[bold]v{self.version!s}[/bold] rollback incomplete: {named} could not be restored"
            )
        else:
            named = ", ".join(dict.fromkeys(self.rollback_incomplete))
            self.output.display_error(f"[bold]v{self.version!s}[/bold] rollback failed: nothing could be restored ({named})")

        if pending_failure is not None:
            raise pending_failure

    def _open_rollback_checklist(self):
        """One row per restorable backup this `down()` walks, driven as each restore completes.
        Services tier only (the bench tier keeps today's plain rollback output), and only when
        the handler carries the capability."""
        executor = self.migration_executor
        if executor is None or not getattr(executor, "global_services_need_migration", False):
            return None
        step_checklist = getattr(self.output, "step_checklist", None)
        if step_checklist is None:
            return None
        restorable = [backup for backup in self.backup_manager.backups if backup.allow_restore]
        if not restorable:
            return None
        rows = [(f"restore {backup.src}", None) for backup in restorable]
        self._rollback_checklist = (
            step_checklist(rows),
            {id(backup): index for index, backup in enumerate(restorable)},
        )
        return self._rollback_checklist

    def _restore_and_track(self, backup, label: str) -> None:
        """Restore `backup` and record what actually happened, rather than printing "restored"
        over whatever `BackupManager.restore` returns: it returns `None` for a backup that is
        not where it was recorded, indistinguishable by shape alone from a restore that worked.

        A repeated restore of the same backup under the same label still RUNS (see
        `_announced_restores` for why the repeats are deliberate) and still lands in
        `rollback_reverted` and `fm.log`; only the console echo goes quiet the second time."""
        checklist = self._rollback_checklist
        row = checklist[1].get(id(backup)) if checklist is not None else None
        if row is not None:
            checklist[0].start(row)
        if self.backup_manager.restore(backup, force=True) is None:
            if row is not None:
                checklist[0].failed(row)
            self.rollback_incomplete.append(label)
        else:
            if row is not None:
                checklist[0].done(row)
            self.rollback_reverted.append(label)
            key = (id(backup), label)
            if key not in self._announced_restores:
                self._announced_restores.add(key)
                self.output.effect(f"Restored {label}")

    def on_migration_success(self) -> None:
        """Called once per selected migration, only after the WHOLE run (every bench and the
        services tier) has succeeded -- for post-success housekeeping that only makes sense
        once nothing will roll back. An override must swallow its own errors: the migration
        already worked, so nothing here may turn that success into a failure.
        """
        return

    def services_basic_backup(self):
        if not self.services_manager.compose_file_manager.exists():
            raise MigrationExceptionInBench(
                f"Services compose at {self.services_manager.compose_file_manager} not found.",
            )
        self.backup_manager.backup(self.services_manager.compose_file_manager.compose_path)

    def migrate_services(self):
        pass

    def undo_services_migrate(self):
        pass

    def migrate_benches(self):
        main_error = False

        all_benches = self.benches_manager.get_all_benches()

        for bench_name, bench_path in all_benches.items():
            is_infrastructure_only_migration = self.migration_executor.target_benches is None
            if is_infrastructure_only_migration:
                continue

            is_bench_not_targeted = bench_name not in self.migration_executor.target_benches
            if is_bench_not_targeted:
                continue

            if bench_name in self.migration_executor.exclude_benches:
                blocks.row(self.output, "skip", f"{bench_name} (--exclude-bench)")
                continue

            bench = MigrationBench(name=bench_name, path=bench_path.parent, output=self.output)

            bench_version = get_bench_migration_version(bench.path)

            if not self.migration_executor.rerun and bench_version >= self.version:
                self.output.info(
                    f"Bench {bench_name} already at v{bench_version}, skipping migration to v{self.version}",
                )
                continue

            if bench.name in self.migration_executor.migrate_benches.keys():
                bench_info = self.migration_executor.migrate_benches[bench.name]
                if bench_info["exception"]:
                    blocks.row(self.output, "skip", bench.name)
                    main_error = True
                    continue

            checklist = self._bench_checklist
            scope = checklist.open_bench(self, bench_name) if checklist is not None else None
            if scope is not None:
                self._checklist_drive = scope
            self.migration_executor.set_bench_data(bench, migration_version=self.version)
            # Captured before anything below can touch the bench, and across however many retries
            # this migration takes: a failed attempt downs the bench (below), `fmx migrate` is run
            # again as a brand-new process, and this marker is the only thing that survives
            # between the two to tell "stopped because it was always stopped" from "stopped
            # because the last attempt stopped it".
            from frappe_manager.migration_manager.migration_helpers import bench_was_running_marker

            # Present BEFORE `record_bench_was_running` runs again means a PRIOR attempt wrote
            # it and never reached the consume below -- i.e. this bench carries an abandoned
            # run's leftover maintenance page, not one this attempt is about to raise itself.
            # `migration_guard` already skips re-raising a page it finds up (an operator's page
            # must survive it too), so only this retry path -- not the guard -- ever lowers it.
            retrying_abandoned_run = bench_was_running_marker(bench.path) is True
            record_bench_was_running(bench.path, bench.running)
            bench_was_touched = False
            try:
                self.bench_basic_backup(bench)
                bench_was_touched = True
                self.migrate_bench(bench)
                if consume_bench_was_running(bench.path) and not bench.running:
                    try:
                        bench.compose.up(services=[], detach=True, pull="never", stream=False)
                    except Exception as e:
                        # Best-effort: the migration itself already succeeded, and failing it over
                        # a start is worse than reporting one bench that needs a manual `fmx start`.
                        self.output.warning(
                            f"{bench.name}: migrated but did not restart ({e}); start it with: "
                            f"fmx start {bench.name}"
                        )
                if retrying_abandoned_run and bench.running:
                    from frappe_manager.site_manager.modules.leftovers import clear_abandoned_maintenance_page

                    clear_abandoned_maintenance_page(bench.name, self.output)
                if checklist is not None:
                    checklist.bench_done(self, bench.name)
            except Exception as e:
                traceback_str = capture_and_format_exception()
                self.logger.error(f"{bench.name} [ EXCEPTION TRACEBACK ]:\n {traceback_str}")
                self.output.update_live()
                main_error = True
                self.migration_executor.set_bench_data(bench, e, self.version)

                restore_rows = None
                if scope is not None:
                    # Rows for what this bench's undo actually restores, nested under the still-
                    # running parent; `_rollback_checklist` points `undo_bench_migrate`'s own
                    # `_restore_and_track` calls at the SAME rows, so its deliberate repeat
                    # restores land on already-frozen rows instead of opening a second list.
                    restore_rows = {
                        id(backup): scope.handle.add(f"restore {backup.src}")
                        for backup in self.backup_manager.backups
                        if backup.bench == bench.name
                    }
                    self._rollback_checklist = (scope.handle, restore_rows)
                try:
                    for backup in self.backup_manager.backups:
                        if backup.bench != bench.name:
                            continue
                        row = restore_rows.get(id(backup)) if restore_rows is not None else None
                        if row is not None and row >= 0:
                            scope.handle.start(row)
                        restored = self.backup_manager.restore(backup, force=True)
                        if row is not None and row >= 0:
                            if restored is None:
                                scope.handle.failed(row)
                            else:
                                scope.handle.done(row)

                    self.undo_bench_migrate(bench)
                finally:
                    if scope is not None:
                        self._rollback_checklist = None
                self.logger.info(f"Undo successfull for bench: {bench.name}")

                # Only once migrate_bench() was actually reached: that step rewrites compose/
                # config and may recreate containers mid-way, so a half-applied bench is unsafe
                # to leave running. basic_backup is read-only (plus an external mariadb/postgres
                # query) and never touches the bench itself -- downing it for THAT failure (e.g.
                # the shared db not answering yet right after a restart) left the bench stopped
                # for no reason. The was-running marker set above is left untouched here (only a
                # SUCCESSFUL migrate_bench consumes it), so a later successful retry still restarts it.
                if bench_was_touched:
                    # stream=False on purpose: with stream=True the returned iterator is lazy, and
                    # discarding it meant this down never actually ran after a failed migration.
                    try:
                        bench.docker.compose.down(
                            remove_orphans=True,
                            volumes=False,
                            timeout=DOCKER_COMPOSE_DOWN_TIMEOUT_SECONDS,
                            stream=False,
                        )
                    except Exception:
                        # Never mask the migration error with a cleanup error; but log it.
                        self.logger.exception(f"{bench.name}: compose down after failed migration also failed")
                if checklist is not None:
                    checklist.bench_failed(bench.name, migration=self, reason=str(e))
            except BaseException:
                # Ctrl+C (and any other non-Exception) still freezes this bench's parent row as
                # failed before it propagates into the executor's interrupt handling.
                if checklist is not None:
                    checklist.bench_failed(bench.name, migration=self)
                raise
            finally:
                if scope is not None:
                    self._checklist_drive = None

        if main_error:
            raise MigrationExceptionInBench("")

    def bench_basic_backup(self, bench: MigrationBench):
        self.output.print(f"Migrating bench [bold][fm.info]{bench.name}[/fm.info][/bold]")

        # Skips are by KIND: config files are near-free to keep, the per-site database
        # dumps are the slow, large half -- and each is the rollback path for its own
        # kind of damage. The gates live in BackupManager.backup and bench_db_backup;
        # this method only says loudly what will be missing.
        skip_config = self.migration_executor.skip_backup or self.migration_executor.skip_config_backup
        skip_db = self.migration_executor.skip_backup or self.migration_executor.skip_db_backup

        if skip_config:
            self.output.warning(f"Skipping the config-file backups for {bench.name}")
        if skip_db:
            self.output.warning(f"Skipping the database dumps for {bench.name}")

        bench_config_path = bench.path / CLI_BENCH_CONFIG_FILE_NAME
        if bench_config_path.exists():
            self.backup_manager.backup(bench_config_path, bench_name=bench.name)

        # Migrations rewrite the worker compose too, and the rollback in
        # migrate_benches() can only restore what was backed up here.
        for compose_path in bench.managed_compose_paths:
            self.backup_manager.backup(compose_path, bench_name=bench.name)

        bench_common_site_config = host_bench_dir(bench.path) / "sites" / COMMON_SITE_CONFIG_FILE
        self.backup_manager.backup(bench_common_site_config, bench_name=bench.name)

        # Every site that actually EXISTS, not just what `bench_config.toml` already names: this
        # runs BEFORE `_write_sites_table`, so a bench migrated from before 1.0.0 has no `[sites]`
        # table yet and `site_names` falls back to the bench's own name alone -- a second site
        # added by a plain `bench new-site` would reach this loop invisible, its dump skipped
        # before the migration ever had a chance to fail and need it back. `read_sites_on_disk`
        # is what still sees it, through the directory Frappe itself made. Appended rather than
        # merged in: `site_names` orders the primary first when the table already has one, and an
        # unordered union would scatter it wherever a set happens to put it.
        #
        # Also every RECORDED site, not just the one named after the bench: a multi-site bench
        # (e.g. `shop` serving `shop.localhost`) has no `sites/shop/site_config.json`, and
        # `DatabaseServerServiceInfo` would raise ValidationError there even with
        # `raise_exception=False` (which only guards the password check further down),
        # aborting the migration before any site got backed up.
        recorded = bench.site_names
        sites_to_backup = [*recorded, *(name for name in sorted(read_sites_on_disk(bench.path)) if name not in recorded)]
        for site in sites_to_backup:
            site_config = host_bench_dir(bench.path) / "sites" / site / "site_config.json"
            if not site_config.is_file():
                self.output.warning(
                    f"{bench.name}: no site_config.json for recorded site '{site}', skipping its backup. "
                    f"Expected it at {site_config}."
                )
                continue
            self.backup_manager.backup(site_config, bench_name=bench.name)

            site_db_info = DatabaseServerServiceInfo.import_from_bench(
                bench_path=bench.path,
                site_name=site,
                raise_exception=False,
            )

            self.bench_db_backup(
                bench=bench,
                db_info=site_db_info,
                bench_docker=bench.docker,
                bench_compose_file=bench.compose_file_manager,
                backup_manager=self.backup_manager,
                site=site,
            )

    def migrate_bench(self, bench: MigrationBench):
        pass

    def _skip_step(self, step_method) -> None:
        """Resolve a declared step's checklist row as skipped when its call-site condition
        held it back this run -- the row is always present because the step exists. No-op
        without an open drive (the services tier, plain runs, tests)."""
        drive = self._checklist_drive
        declaration = getattr(step_method, "_step_declaration", None)
        if drive is not None and declaration is not None:
            drive.skip_step(self, declaration)

    def undo_bench_migrate(self, bench: MigrationBench):
        pass

    def _resolve_database_name(
        self, bench: MigrationBench, db_info: DatabaseServerServiceInfo, site: str | None = None
    ) -> str | None:
        site = site or bench.name
        if db_info.name:
            return db_info.name

        bench_config_path = bench.path / CLI_BENCH_CONFIG_FILE_NAME
        if bench_config_path.exists():
            try:
                import tomlkit

                with open(bench_config_path) as f:
                    bench_config = tomlkit.parse(f.read())
                    # `db_name` is a bench-level key from before the schema became the site's, so it
                    # only answers for the site named after the bench. Handing it to a sibling site
                    # would dump the FIRST site's schema under the second site's name.
                    if site == bench.name:
                        db_name = bench_config.get("db_name")
                        if db_name:
                            return db_name
            except Exception as e:
                self.output.warning(f"Failed to read db_name from bench_config.toml: {e}")

        return None

    def _resolve_mysql_home(self, bench: MigrationBench, site: str | None = None) -> str | None:
        """``MYSQL_HOME`` for one site's dump when its database is external.

        Read straight out of ``bench_config.toml`` rather than through the model, so it works
        against whatever config version is already on disk. Without it the dump connects in
        plaintext, because the `mariadb` client never reads ``db_ssl_*`` from ``site_config.json``,
        and an enforcing server refuses it with 3159. None for a site on the shared mariadb container.

        Both shapes are accepted because a migration meets either: ``[database."<site>"]`` at the
        top level before the sites table lands, and ``[sites."<site>".database]`` after. Reading
        only one of them would silently drop TLS on a re-run, which is exactly when the top-level
        table has already moved.
        """
        site = site or bench.name
        bench_config_path = bench.path / CLI_BENCH_CONFIG_FILE_NAME
        if not bench_config_path.exists():
            return None

        try:
            import tomlkit

            doc = tomlkit.parse(bench_config_path.read_text())
        except Exception as e:
            self.output.warning(f"Failed to read database table from bench_config.toml: {e}")
            return None

        external = site in (doc.get("database") or {}) or bool(
            ((doc.get("sites") or {}).get(site) or {}).get("database")
        )
        return db_tls.site_mysql_home(site) if external else None

    def _resolve_database_engine(
        self, bench: MigrationBench, site: str | None = None
    ) -> tuple[DatabaseEngine, str | None]:
        """Which engine one site's own schema lives on, and its CA path when one was installed.

        Same dual-shape read `_resolve_mysql_home` does and for the same reason: this runs
        before `_write_sites_table`, so a pre-1.0.0 bench -- the only kind that could already
        carry an EXTERNAL postgres site, since fm's own postgres server is new this release --
        still carries `[database."<site>"]` at the top level, and a migration already partway
        through carries `[sites."<site>".database]` instead. No entry at all means fm's own
        mariadb, `DatabaseConfig`'s own default for a site this table never described.
        """
        site = site or bench.name
        bench_config_path = bench.path / CLI_BENCH_CONFIG_FILE_NAME
        if not bench_config_path.exists():
            return DatabaseEngine.mariadb, None

        try:
            import tomlkit

            doc = tomlkit.parse(bench_config_path.read_text())
        except Exception as e:
            self.output.warning(f"Failed to read database table from bench_config.toml: {e}")
            return DatabaseEngine.mariadb, None

        entry = (doc.get("database") or {}).get(site) or ((doc.get("sites") or {}).get(site) or {}).get("database")
        if not isinstance(entry, MutableMapping):
            return DatabaseEngine.mariadb, None

        engine = DatabaseEngine(entry.get("type", DatabaseEngine.mariadb))
        ca = entry.get("ca")
        return engine, (str(ca) if ca else None)

    def bench_db_backup(
        self,
        bench: MigrationBench,
        db_info: DatabaseServerServiceInfo,
        bench_docker,
        bench_compose_file,
        backup_manager: BackupManager,
        site: str | None = None,
    ):
        """Dump one SITE's schema. `site` defaults to the bench's name, which is what it is on every
        pre-decoupling bench and what every caller meant before a bench could hold several."""
        site = site or bench.name

        # The db-kind chokepoint: every per-site dump of every migration reaches this
        # method, so honoring the policy here covers them all without any migration
        # knowing the flags exist. (The one historical outlier is v1.0.0's whole-engine
        # dump, which bypasses this path and carries its own guard.)
        if self.migration_executor.skip_backup or self.migration_executor.skip_db_backup:
            self.output.warning(f"Skipping the database dump for {site} (--skip-backup/--skip-db-backup)")
            return
        self.output.change_head(f"Taking {site} db backup")

        db_name = self._resolve_database_name(bench, db_info, site)

        if not db_name:
            self.output.warning(
                f"Could not determine database name for {site}.\n"
                f"Checked: site_config.json, db_info, bench_config.toml.",
            )

            skip_backup_prompt = [
                f"Database backup will be skipped for site '{site}'.",
                "Do you want to continue migration without database backup?",
            ]

            user_choice = self.output.prompt_ask(
                prompt="\n".join(skip_backup_prompt),
                choices=["yes", "no"],
                default="no",
                required_flag="--skip-backup or --skip-db-backup",
            )

            if user_choice == "no":
                self.output.display_error(f"User chose to abort migration for {bench.name}")
                raise MigrationExceptionInBench(
                    f"Migration aborted for {bench.name}: Unable to determine the database name for "
                    f"site '{site}'. User declined to skip database backup.",
                )

            self.output.warning(f"Skipping database backup for site '{site}'")
            return

        engine, ca = self._resolve_database_engine(bench, site)
        db_manager: DatabaseServiceManager
        if engine is DatabaseEngine.postgres:
            db_manager = PostgresManager(
                db_info,
                bench_compose_file,
                bench_docker,
                run_on_compose_service="frappe",
                # Unset unless a CA was actually installed: PostgresManager forces
                # PGSSLMODE=verify-full whenever sslrootcert is non-None, which would
                # refuse a plaintext external server that never had one.
                sslrootcert=db_tls.site_ca_container_path(site) if ca else None,
            )
        else:
            db_manager = MariaDBManager(
                db_info,
                bench_compose_file,
                bench_docker,
                run_on_compose_service="frappe",
                mysql_home=self._resolve_mysql_home(bench, site),
            )

        from datetime import datetime

        current_datetime = datetime.now()
        formatted_date = current_datetime.strftime("%d-%m-%Y--%H-%M-%S")

        # Keyed by SITE, not by bench: two sites of one bench dump within the same second, and a
        # bench-keyed name made the second overwrite the first, so a "successful" multi-site backup
        # left one dump holding one schema.
        db_sql_file_name = f"db-{site}-{formatted_date}.sql"

        # Handed across the container boundary through the one directory BOTH runtimes mount.
        # Not `/workspace/.cache`: that only exists on the host when the whole workspace is
        # bind-mounted (mount runtime) -- on an image bench nothing reaches the host and the
        # migration aborts reporting a DB export failure.
        container_db_sql_file_path, transit_rel = container_transit_path(db_sql_file_name)
        host_db_sql_file_path: Path = bench.path / "workspace" / transit_rel

        backup_gz_file_backup_data_path: Path = (
            bench.path / backup_manager.bench_backup_dir / self.version.version / f"{db_sql_file_name}.gz"
        )

        db_manager.db_export(db_name, container_db_sql_file_path)

        if not host_db_sql_file_path.exists():
            # The export reported success but nothing reached the host, which means the transit
            # path is not shared with this container. Say that, rather than letting the gzip below
            # fail with a FileNotFoundError that names neither the bench nor the cause.
            raise MigrationExceptionInBench(
                f"{bench.name}: the database dump for {site} did not reach the host at "
                f"{host_db_sql_file_path}. The export ran, so this is a mount problem, not a "
                f"database one: the frappe container is not sharing {transit_rel.parent}.",
            )

        import gzip
        import shutil

        with open(host_db_sql_file_path, "rb") as f_in:
            with gzip.open(backup_gz_file_backup_data_path, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)

        # Transit only: the dump must not be left sitting in the log directory.
        host_db_sql_file_path.unlink()

        # The gz bypasses backup_manager.backups, so nothing else names it either: the dump that
        # IS the stated rollback path reached no surface at all. Size included because an empty
        # dump and a real one are otherwise the same sentence.
        size = backup_gz_file_backup_data_path.stat().st_size
        self.output.effect(
            f"[fm.info]{site}[/fm.info] db backup completed: "
            f"{backup_gz_file_backup_data_path} ({format_size(size)})"
        )

        backup_manager.manifest_for(backup_gz_file_backup_data_path.parent).record(
            name=backup_gz_file_backup_data_path.name,
            what=f"Pre-migration dump of site {site}'s database ({db_name}), taken before this migration changed its schema.",
            location=backup_gz_file_backup_data_path,
            restore=(
                f"Make sure a database server for {site} is reachable (the shared engine, or the "
                f"site's own external server named in {site}/site_config.json).",
                f"Load it: zcat {backup_gz_file_backup_data_path} | <client> {db_name}  -- mariadb for a "
                f"MariaDB site, psql for Postgres (site_config.json's db_type says which; neither "
                "password is repeated here).",
            ),
            verify=(f"{site} loads normally and its data matches what you expect from before the migration.",),
        )
