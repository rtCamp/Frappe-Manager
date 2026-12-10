"""
Migration error handling, reporting, and recovery.

Handles failed migration scenarios including bench-specific failures,
archive operations, rollback coordination, and user-facing error reports.
"""

import shutil
from typing import TYPE_CHECKING

import typer

from frappe_manager import CLI_DIR, CLI_SITES_ARCHIVE
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench

if TYPE_CHECKING:
    from frappe_manager.migration_manager.migration_executor import MigrationExecutor


class MigrationErrorHandler:
    """
    Handles migration failures, error reporting, and recovery operations.

    Responsibilities:
    - Report failed/passed benches
    - Prompt user for archive vs rollback decision
    - Execute archiving of failed benches
    - Coordinate rollback operations
    - Update FM version after recovery
    """

    def __init__(self, executor: "MigrationExecutor"):
        self.executor = executor

    def handle_bench_migration_failure(self, exception: MigrationExceptionInBench) -> bool:
        """
        Handle MigrationExceptionInBench - partial bench migration failures.

        Reports which benches passed/failed, prompts user for recovery action,
        and executes either archive or rollback.

        Args:
            exception: The bench migration exception that was raised

        Returns:
            bool: True if recovery succeeded, False if rollback was required
        """
        if not self.executor.migrate_benches:
            # A services-tier run has no bench list to report or archive, but the exception is
            # raised there too (a bench that refuses to go down for the rename). Falling through
            # to `return False` left every bench down, the backups untouched and the word
            # rollback never printed.
            return self.handle_system_migration_failure(exception)

        self._report_bench_results()

        is_single_bench = self.executor.target_benches and len(self.executor.target_benches) == 1
        archive_decision = self._prompt_archive_or_rollback()

        if archive_decision == "yes":
            self._archive_failed_benches()
            return True
        if archive_decision == "skip":
            return False
        self._rollback_all(show_cli_downgrade_instructions=not is_single_bench)
        return False

    def handle_system_migration_failure(self, exception: Exception) -> bool:
        """A services-tier (or otherwise unclassified) migration failure.

        `--on-failure` decides what happens to the half-migrated state:

        - ``rollback`` (the services-tier default): restore and rewind, as always.
        - ``halt``: leave everything EXACTLY as it stopped and report where the backups
          are. An operator mid-cutover often wants to inspect the wreckage, not have the
          whole stack churned down and up again underneath them.
        - ``prompt`` (the bench-tier default, reachable when a bench run dies on an
          unclassified exception): ask, defaulting to rollback; non-interactive runs
          roll back.
        """
        self.executor.output.display_error(f"[fm.error]Migration failed[/fm.error]: {exception}", emoji_code="")

        action = self.executor.on_failure
        if action == "prompt":
            try:
                action = self.executor.output.prompt_ask(
                    prompt="Roll the failed migration back, or halt for inspection?",
                    choices=["rollback", "halt"],
                    default="rollback",
                    required_flag="--on-failure",
                )
            except Exception:
                action = "rollback"

        if action == "halt":
            self._halt()
            return False

        self._rollback_all()
        return False

    def _halt(self):
        """Report the stopped state instead of touching it."""
        backup_dirs = set()
        for migration in self.executor.undo_stack:
            backup_manager = getattr(migration, "backup_manager", None)
            # `backup_manager` exists on every migration regardless of --skip-*-backup; only
            # `.backups` proves it ever wrote one. Reporting the dir on existence alone names a
            # path nothing was ever copied into (e.g. under --skip-config-backup).
            if backup_manager is not None and backup_manager.backups:
                backup_dirs.add(str(backup_manager.backup_dir))
        self.executor.output.warning(
            "Halted as requested (--on-failure halt): nothing was rolled back, the state is "
            "exactly as the failure left it."
        )
        if backup_dirs:
            self.executor.output.print(
                "Backups taken before the failure: " + ", ".join(sorted(backup_dirs)), emoji_code=""
            )
        self.executor.output.print(
            "After inspecting, either fix and re-run the migration, or restore the backups by hand.",
            emoji_code="",
        )

    def _report_bench_results(self):
        """Report which benches passed and which failed migration."""
        passed_print_head = True

        for bench, bench_status in self.executor.migrate_benches.items():
            if not bench_status["exception"]:
                if passed_print_head:
                    self.executor.output.print("\n\n[fm.ok]Migration Passed Benches[/fm.ok]\n", emoji_code="")
                    passed_print_head = False
                self.executor.output.print(f"[fm.ok]Bench[/fm.ok]: {bench}", emoji_code="")

        failed_print_head = True

        for bench, bench_status in self.executor.migrate_benches.items():
            if bench_status["exception"]:
                if failed_print_head:
                    self.executor.output.print("\n[fm.error]Migration Failed Benches[/fm.error]\n", emoji_code="")
                    failed_print_head = False

                self.executor.output.display_error(f"[fm.error]Bench[/fm.error]: {bench}", emoji_code="")
                self.executor.output.display_error(
                    f"[fm.error]Failed Migration Version[/fm.error]: {bench_status['last_migration_version']}",
                    emoji_code="",
                )
                # The MESSAGE, not `type(exception).__name__`: every raiser here (
                # `MigrationExceptionInBench`, `DatabaseServiceDBExportFailed`, ...) already
                # carries an operator-readable sentence -- printing the Python class name
                # instead ("Exception: MigrationExceptionInBench") told the operator nothing.
                self.executor.output.display_error(
                    f"[fm.error]Exception[/fm.error]: {bench_status['exception']}",
                    emoji_code="",
                )

        self.executor.output.print(f"For error specifics, refer to {CLI_DIR}/logs/fm.log", emoji_code="")

    def _prompt_archive_or_rollback(self) -> str:
        """
        Prompt user to choose between archiving failed benches or rolling back all.

        Returns:
            str: "yes" to archive, "no" to rollback
        """
        target_benches = self.executor.target_benches
        is_single_bench = target_benches is not None and len(target_benches) == 1

        if is_single_bench and target_benches is not None:
            bench_name = target_benches[0]

            if self.executor.on_failure == "archive":
                self.executor.output.print(
                    "Warning: --on-failure=archive not supported for single bench migrations. Using rollback.",
                    emoji_code="",
                )

            if self.executor.on_failure == "rollback":
                self.executor.output.print("Rolling back bench (--on-failure=rollback)", emoji_code="")
                return "no"

            rollback_msg = [
                "Migration failed for bench.",
                "",
                "Available options:",
                "[fm.info][yes][/fm.info] Rollback bench : Restore the bench to its last working version before migration.",
                f"[fm.info][no][/fm.info] Skip rollback : Leave bench in current state. You can manually fix or retry with: fmx migrate {bench_name}",
                "",
                "Do you want to rollback the bench?",
            ]

            rollback_decision = self.executor.output.prompt_ask(
                prompt="\n".join(rollback_msg),
                choices=["yes", "no"],
                required_flag="--on-failure",
            )

            if rollback_decision == "yes":
                return "no"
            self.executor.output.print("\nSkipping rollback. Bench remains in current state", emoji_code="")
            self.executor.output.print(
                f"You can manually fix the bench or retry with: fmx migrate {bench_name}",
                emoji_code="",
            )
            return "skip"

        if self.executor.on_failure == "archive":
            self.executor.output.print("Archiving failed benches (--on-failure=archive)", emoji_code="")
            return "yes"
        if self.executor.on_failure == "rollback":
            self.executor.output.print("Rolling back all benches (--on-failure=rollback)", emoji_code="")
            return "no"

        archive_msg = [
            "Available options after migrations failure :",
            rf"[fm.info][yes][/fm.info] Archive failed benches : Benches that have failed will be rolled back to its last successfully completed migration version and stored in '{CLI_SITES_ARCHIVE}'.",
            r"[fm.info][no][/fm.info] Revert migration : Restore the FMX CLI and FMX environment to the last successfully completed migration version for all benches.",
            "\nDo you wish to archive all benches that failed during migration ?",
        ]

        return self.executor.output.prompt_ask(
            prompt="\n".join(archive_msg),
            choices=["yes", "no"],
            required_flag="--on-failure",
        )

    def _archive_failed_benches(self):
        """
        Archive all failed benches to CLI_SITES_ARCHIVE.

        Updates executor's prev_version and moves failed bench directories.
        """
        self.executor.prev_version = self.executor.undo_stack[-1].version

        for bench, bench_info in self.executor.migrate_benches.items():
            if bench_info["exception"]:
                archive_bench_path = CLI_SITES_ARCHIVE / bench
                CLI_SITES_ARCHIVE.mkdir(exist_ok=True, parents=True)
                shutil.move(bench_info["object"].path, archive_bench_path)
                # Naming the DESTINATION: a whole bench directory just moved on the operator's
                # disk, and "Archived bench : x" left them with no idea where it went.
                self.executor.output.effect(
                    f"[bold]Archived bench :[/bold] [fm.warn]{bench}[/fm.warn] -> {archive_bench_path}",
                    emoji_code="",
                )

    def _rollback_all(self, show_cli_downgrade_instructions: bool = True):
        """
        Execute full rollback and rewind the services-tier ledger.

        Calls orchestrator's rollback, rewinds `[schema].version` when the
        services tier was part of this run, and optionally provides user instructions
        for CLI version rollback.

        Args:
            show_cli_downgrade_instructions: Whether to show pip install command
        """
        from frappe_manager.migration_manager.migration_orchestrator import MigrationOrchestrator

        # The result document's rollback object exists only when a rollback RAN -- empty
        # reverted/incomplete lists alone also describe a halt and a vacuously complete rollback.
        self.executor.rollback_ran = True
        orchestrator = MigrationOrchestrator(self.executor)
        orchestrator.undo_stack = self.executor.undo_stack
        summary = orchestrator.rollback_migrations()

        # `rollback_version` is a FLOOR that picks which migrations rollback_migrations() just
        # undid (version > floor) -- it is not necessarily the version of anything still
        # standing. Two migrations can share one ledger version: a dev build testing its own
        # release sorts `current_version` BELOW the release `migration.version` it targets, so
        # one migration completing floats the floor up to `current_version`, and a LATER
        # migration failing at that same nominal version then gets undone too, leaving nothing
        # at the floor to keep. The true post-rollback ledger is the highest version among
        # migrations rollback_migrations() did NOT undo (version <= the floor) -- `prev_version`
        # if none did, which is also what a first-migration failure already left here.
        kept_versions = [m.version for m in self.executor.undo_stack if m.version <= self.executor.rollback_version]
        self.executor.rollback_version = max(kept_versions, default=self.executor.prev_version)

        # Rewind the SAME key the gates read, and only when this run actually touched the
        # services tier: a bench-only `fm migrate` failure must leave the host ledger alone.
        if self.executor.global_services_need_migration:
            self.executor.fm_config_manager.set_system_migration_version(self.executor.rollback_version)

        # The outcome rollback_migrations() actually achieved, not the fact that it ran: an
        # operator reads only the LAST line, and "Rollback complete" printed over a database
        # that warned its way through every rung is the exact contradiction this replaces.
        if summary.outcome == "complete":
            self.executor.output.effect("Rollback complete", emoji_code="")
        elif summary.outcome == "partial":
            named = ", ".join(dict.fromkeys(summary.incomplete))
            self.executor.output.display_error(f"Rollback incomplete: {named} could not be restored", emoji_code="")
        else:
            named = ", ".join(dict.fromkeys(summary.incomplete))
            self.executor.output.display_error(f"Rollback failed: nothing could be restored ({named})", emoji_code="")

        if show_cli_downgrade_instructions:
            self.executor.output.print(
                f"To revert FMX CLI to v{self.executor.rollback_version.version!s}, run:",
                emoji_code="",
            )
            self.executor.output.print(
                f"  uv tool install frappe-manager=={self.executor.rollback_version.version!s}",
                emoji_code="",
            )

        if summary.pending_failure is not None:
            # The whole unwind is finished -- every migration's `down()` ran, the ledger is
            # rewound, the outcome line above is printed -- so this is the one place in the
            # chain that actually displays a ladder's own terminal message, as the true LAST
            # thing the operator reads, with the exit code the exhausted ladder always meant.
            for message in summary.pending_failure.messages:
                self.executor.output.display_error(message, emoji_code="")
            raise typer.Exit(1)

    def finalize_success(self):
        """
        Stamp the services-tier ledger after a successful migration run.

        Called when all migrations complete successfully. The executor is the ONLY stamper:
        the `fm services migrate` command and the inline gate both rely on this, and a
        bench-only run never touches the host ledger.
        """
        if self.executor.global_services_need_migration:
            self.executor.fm_config_manager.set_system_migration_version(self.executor.current_version)

        # Runs here, not inside orchestrator.execute_migrations(): this method is reached
        # ONLY on total success, which is the one time a migration's post-success cleanup
        # (e.g. compressing a bulky pre-upgrade backup) is safe -- nothing after this point
        # still needs the rollback ladder it would otherwise feed.
        for migration in self.executor.migrations:
            migration.on_migration_success()
