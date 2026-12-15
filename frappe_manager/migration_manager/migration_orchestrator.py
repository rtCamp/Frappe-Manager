"""
Migration orchestration and execution flow.

Handles the main migration loop, progress tracking, error handling coordination,
and service management during migrations.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import typer

from frappe_manager.logger import bind, get_logger
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench, TerminalRollbackFailure
from frappe_manager.utils.helpers import capture_and_format_exception
from frappe_manager.output_manager import blocks

if TYPE_CHECKING:
    from frappe_manager.migration_manager.migration_base import MigrationBase
    from frappe_manager.migration_manager.migration_executor import MigrationExecutor


def _outcome_list(migration, attr: str) -> list[str]:
    """Defensive read of a migration's own `rollback_reverted`/`rollback_incomplete`: a test
    double built as a bare `Mock()` auto-vivifies ANY attribute, including these, as a Mock
    object rather than a list -- `isinstance` is what tells a real list apart from that."""
    value = getattr(migration, attr, None)
    return value if isinstance(value, list) else []


@dataclass
class RollbackSummary:
    """What `rollback_migrations()` actually achieved, across every migration it undid --
    not the mere fact that each one's `down()` ran without raising. `_rollback_all` reads
    this to print the one line an operator actually checks after a failed migration, instead
    of an unconditional "Rollback complete." that is true exactly as often as every rung of
    every migration's own rollback happened to succeed.
    """

    reverted: list[str] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    # Set when some migration's `down()` raised `TerminalRollbackFailure`: `rollback_migrations()`
    # still finishes every OLDER migration still on the undo stack rather than raising on the
    # spot, so `_rollback_all` can do its own remaining work (ledger rewind, outcome line) before
    # displaying this and exiting -- the one place in the chain that actually prints it.
    pending_failure: TerminalRollbackFailure | None = None

    def record(self, migration: "MigrationBase") -> None:
        self.reverted.extend(_outcome_list(migration, "rollback_reverted"))
        self.incomplete.extend(_outcome_list(migration, "rollback_incomplete"))

    @property
    def outcome(self) -> str:
        """`"complete"`: nothing named as incomplete (including the vacuous case of nothing to
        undo at all). `"partial"`: some things reverted, something named did not.
        `"none"`: every rung this run touched is in `incomplete` and NOTHING reverted."""
        if not self.incomplete:
            return "complete"
        return "partial" if self.reverted else "none"


class MigrationOrchestrator:
    """
    Orchestrates migration execution flow.

    Responsibilities:
    - Run migration loop through all migrations
    - Track undo stack for rollbacks
    - Handle MigrationExceptionInBench (partial failures)
    - Coordinate with services manager
    - Update rollback version tracking
    """

    def __init__(self, executor: "MigrationExecutor"):
        self.executor = executor
        self.logger = get_logger(component="migration")
        self.undo_stack: list[MigrationBase] = []
        self.exception_in_bench_occurred = False

    def execute_migrations(self) -> bool:
        """
        Execute all migrations in sequence.

        Returns:
            bool: True if all migrations succeeded, False if any failed

        Raises:
            MigrationExceptionInBench: If any bench migration failed
            Exception: If any system migration failed
        """
        self._ensure_global_services_running()

        prev_migration: MigrationBase | None = None

        for migration in self.executor.migrations:
            self.executor.output.update_head(f"Running migration introduced in v{migration.version}")
            self.logger.info(f"[{migration.version}] : Migration starting")

            try:
                self.undo_stack.append(migration)
                with bind(operation=f"migrate-{migration.version}"):
                    migration.up()

                prev_migration = migration
                if not self.exception_in_bench_occurred:
                    # Floor rollback_version here, not at the stamp site: rollback_migrations()
                    # (below) and the CLI-downgrade instructions also read this value, and a
                    # migration's own version can exceed the running fm's current_version (a
                    # migration targets a future release, not necessarily this build). Letting
                    # it through would both skip undoing in-between migrations and tell the
                    # operator to downgrade to a version that doesn't exist yet.
                    self.executor.rollback_version = min(
                        prev_migration.get_rollback_version(), self.executor.current_version
                    )

            except MigrationExceptionInBench as e:
                captured_output = capture_and_format_exception(traceback_max_frames=0)
                self.logger.error(f"[{migration.version}] : Migration Failed\n{captured_output}")

                if migration.version < self.executor.migrations[-1].version:
                    self.exception_in_bench_occurred = True
                    continue
                raise e

            except Exception as e:
                captured_output = capture_and_format_exception()
                self.logger.error(f"[{migration.version}] : Migration Failed\n{captured_output}")
                raise e

        if self.exception_in_bench_occurred:
            raise MigrationExceptionInBench("")

        return True

    def rollback_migrations(self) -> RollbackSummary:
        """
        Rollback all migrations in undo stack that are newer than rollback_version.

        Iterates through undo stack in reverse order and calls down() on each migration,
        collecting what each one's `down()` actually reverted versus left incomplete --
        `_rollback_all` reads the returned summary rather than assuming every call that
        didn't raise put everything back.
        """
        summary = RollbackSummary()
        for migration in reversed(self.undo_stack):
            if migration.version > self.executor.rollback_version:
                self.executor.output.change_head(f"Rolling back migration introduced in v{migration.version}")
                self.logger.info(f"[{migration.version}] : Rollback starting")
                try:
                    migration.down()
                except TerminalRollbackFailure as e:
                    # A ladder exhausted correctly -- keep undoing any OLDER migration still on
                    # the stack instead of abandoning it, and keep the first terminal failure
                    # rather than letting a later one replace it.
                    self.logger.error(f"[{migration.version}] : Rollback Failed\n{e}")
                    summary.pending_failure = summary.pending_failure.combine(e) if summary.pending_failure else e
                except Exception as e:
                    self.logger.error(f"[{migration.version}] : Rollback Failed\n{e}")
                    raise e
                summary.record(migration)
        return summary

    def _ensure_global_services_running(self):
        """
        Ensure global services (MariaDB/PostgreSQL) are running before migration.

        Creates services if not initialized, starts them if stopped.
        Logs warnings if services check fails but continues migration.

        Only genuine service/docker/compose/filesystem failures are tolerated (warn and
        continue). Programming errors (AttributeError, TypeError, ImportError, KeyError,
        ...) propagate instead of being misreported as "could not verify/start global
        services", which would hide a real bug behind a "fm services start" suggestion.
        `DatabaseServiceStartTimeout` propagates too (B243): every step that actually
        touches the engine later in this same run -- `_upgrade_global_db_engine`,
        `_apply_services_compose_drift`, the first bench's own basic_backup -- already
        hard-fails un-caught on that exact exception, each with its own rollback. Warning
        past it here only delayed the SAME failure into one of those, deeper in the run
        and after fm had already started acting (stopping the old engine, beginning a
        dump), instead of before anything was touched. Now that `wait_till_db_start`'s own
        bound extends while InnoDB crash recovery reports real progress, a timeout here
        is no longer a guess that might fire on a merely slow start -- it means the engine
        genuinely never answered, which is not something to proceed past.
        """
        from ruamel.yaml import YAMLError

        from frappe_manager.docker.compose_exceptions import (
            ComposeFileException,
            ComposeSecretNotFoundError,
            ComposeServiceNotFound,
        )
        from frappe_manager.docker.docker_exceptions import DockerException
        from frappe_manager.output_manager.context_managers import temporary_stop
        from frappe_manager.output_manager.silent_output import SilentOutputHandler
        from frappe_manager.services_manager.services import ServicesManager
        from frappe_manager.services_manager.services_exceptions import (
            DatabaseServiceException,
            DatabaseServiceStartTimeout,
            ServicesComposeNotExist,
            ServicesException,
        )

        tolerated_service_failures = (
            DockerException,  # every compose call (pull/up/ps): daemon down, image missing, port clash
            ServicesException,  # base of ServicesNotCreated, raised by entrypoint_checks/create
            ServicesComposeNotExist,  # services dir present but its docker-compose.yml is gone
            DatabaseServiceException,  # DatabaseServicePasswordNotFound wiring MariaDBManager -- a
            # compose misconfiguration, not a readiness race. DatabaseServiceStartTimeout (a
            # DatabaseServiceException subclass) is caught separately below, since THAT one
            # means the engine never answered and must not be waved through.
            ComposeFileException,  # services compose is empty or has no services: section
            ComposeServiceNotFound,  # compose file lacks nginx-proxy (init -> ProxyStoragePaths)
            ComposeSecretNotFoundError,  # db_root_password secret entry absent from the compose file
            YAMLError,  # corrupt/truncated services docker-compose.yml
            OSError,  # permissions, missing dirs, unreadable template, unwritable fm_headers.conf
        )

        services_manager = None
        try:
            services_manager = ServicesManager(output_handler=SilentOutputHandler())

            if not services_manager.path.exists():
                with temporary_stop(self.executor.output):
                    self.executor.output.debug(
                        "Global services not initialized, creating them",
                        emoji_code=":construction:",
                    )
                    services_manager.init()
                    services_manager.entrypoint_checks(start=True)
                    # entrypoint_checks() itself waits for a stack it starts; a fresh install can
                    # still report "running" before MariaDB answers a client, so cover it here too
                    # rather than trust that internal race to fall the same way every time.
                    services_manager.wait_for_database_services()
                    self.executor.output.effect("Global services started", emoji_code=":white_check_mark:")
                return

            services_manager.init()

            services_list = services_manager.compose_file_manager.get_services_list()
            all_running = all(services_manager.is_service_running(svc) for svc in services_list)

            if not all_running:
                with temporary_stop(self.executor.output):
                    self.executor.output.debug(
                        "Global services not running, starting them now",
                        emoji_code=":construction:",
                    )
                    services_manager.start_service()
                    # Compose marks a recreated mariadb "running" well before it answers a
                    # client (crash recovery / MARIADB_AUTO_UPGRADE); the very next thing a
                    # migration does is query it (bench_db_backup's check_db_exists), so wait
                    # here rather than let that query race the server's own startup.
                    services_manager.wait_for_database_services()
                    self.executor.output.effect("Global services started", emoji_code=":white_check_mark:")
        except typer.Exit:
            # A funnel refusal (`ServicesManager._refuse_if_datadir_parked`, reached here via
            # entrypoint_checks/start_service against the SilentOutputHandler instance above)
            # already recorded its message to fm.log but never printed it -- re-displayed here
            # through the REAL output handler so the operator sees why the migration stopped
            # instead of a bare exit 1. Re-reads the marker rather than threading the message
            # through the exception: nothing cleared it between the refusal and here.
            from frappe_manager.utils.datadir_park import read_marker

            marker = read_marker(services_manager.path) if services_manager is not None else None
            if marker is not None:
                self.executor.output.display_error(
                    f"The {marker.engine} datadir is parked mid-rollback at {marker.parked_to}. "
                    "Starting the engine now would create an empty database over the gap. Resolve "
                    "the rollback (or restore the parked directory by hand) before starting services."
                )
            raise
        except DatabaseServiceStartTimeout:
            # See this method's own docstring: every step past this point that actually
            # touches the engine fails un-caught on the same exception, so proceeding past
            # a timeout here only moves the same failure deeper into the run.
            raise
        except tolerated_service_failures as e:
            self.logger.error(f"Failed to ensure global services are running: {e}\n{capture_and_format_exception()}")
            with temporary_stop(self.executor.output):
                # A failure belongs on the warning channel, not in a hint: this was a `print`
                # wearing a warning emoji, which is why it read as one and was not treated as one.
                self.executor.output.warning(
                    "Could not verify/start global services; the migration may fail if they are not running. "
                    "Run 'fmx services start' first."
                )
