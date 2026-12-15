from contextlib import nullcontext
from enum import Enum
from typing import Annotated

import typer
from rich.table import Table
from typer_examples import example

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_BENCHES_DIRECTORY, CLI_LOG_DIRECTORY
from frappe_manager.commands.arguments import BenchAllArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.bench_migration_state import (
    get_bench_migration_version,
    set_bench_migration_version,
)
from frappe_manager.migration_manager.migration_executor import MigrationExecutor
from frappe_manager.migration_manager.migration_guard import migration_guard
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME, resolve_bench_targets
from frappe_manager.utils.datadir_park import read_marker
from frappe_manager.utils.helpers import get_current_fm_version


class MigrationFailureAction(str, Enum):
    """Actions to take when migration fails."""

    prompt = "prompt"
    archive = "archive"
    rollback = "rollback"


@example(
    "Migrate one bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Migrate every bench",
    "all",
    detail="'all' goes where a bench name goes: it is an address meaning every bench fmx manages, not a flag.",
)
@example(
    "Migrate every bench unattended",
    "all --yes --on-failure=archive",
    detail="The combination for CI and large fleets: no prompts, and one bad bench does not undo the others.",
)
@example(
    "See the plan without migrating",
    "all --dry-run",
)
@example(
    "Leave some benches behind",
    "all --exclude-bench mybench1,mybench2",
)
def migrate(
    ctx: typer.Context,
    address: BenchAllArgument = None,
    skip_backup: Annotated[
        bool,
        typer.Option(
            "--skip-backup",
            help="Skip every pre-migration backup (DANGEROUS; use only when the backups themselves fail).",
        ),
    ] = False,
    skip_config_backup: Annotated[
        bool,
        typer.Option(
            "--skip-config-backup",
            help="Skip the config-file backups (bench config, compose files, site configs).",
        ),
    ] = False,
    skip_db_backup: Annotated[
        bool,
        typer.Option(
            "--skip-db-backup",
            help="Skip the per-site database dumps (DANGEROUS; the dumps are the rollback path for a failed migration).",
        ),
    ] = False,
    exclude_bench: Annotated[
        list[str],
        typer.Option(
            "--exclude-bench",
            metavar="BENCH",
            help="Bench to leave alone (repeatable; commas also accepted). Only with the 'all' address.",
            show_default=False,
        ),
    ] = [],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Migrate without asking for confirmation."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the migration plan and exit without migrating; never prompts."),
    ] = False,
    rerun: Annotated[
        bool,
        typer.Option(
            "--rerun",
            help="Re-run the migration steps on a bench that is already up to date.",
        ),
    ] = False,
    on_failure: Annotated[
        MigrationFailureAction | None,
        typer.Option(
            "--on-failure",
            help="What to do when a bench fails: prompt (ask, the default), archive (set failed benches aside and keep the rest migrated), rollback (revert every bench). A single-bench run always rolls back.",
        ),
    ] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Suspend RQ workers and wait for in-flight jobs on every running bench before migrating, and abort if they outlast \\[workers].drain_timeout; --no-drain interrupts them instead.",
            show_default=True,
        ),
    ] = True,
    maintenance: Annotated[
        bool,
        typer.Option(
            "--maintenance/--no-maintenance",
            help="Raise fmx's own maintenance page for every running bench before migrating, and drop it once the bench answers again; --no-maintenance leaves visitors seeing whatever the bench serves mid-migration.",
            show_default=True,
        ),
    ] = True,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Bring benches up to the current version. Benches only: fmx's own global services & configuration are migrated by fmx services migrate, never implicitly by this command, and this command refuses to run while they are behind.

    Most bench commands refuse to run against a bench that is behind, so migrate first: the exceptions are stop and delete, which must keep working on a bench you cannot migrate, and the image commands bake, switch and prune.

    Every running target bench is drained first (in-flight RQ jobs waited for, same as fmx restart) and gets fmx's own maintenance page while the run is in progress; the page comes down once the bench answers again, or stays up with a notice if the run stops with the bench down. --no-drain and --no-maintenance opt out of each.
    """
    fm_config_manager: FMConfigManager = ctx.obj["fm_config_manager"]
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    failure_action = on_failure.value if on_failure else "prompt"

    if exclude_bench and address != RESERVED_BENCH_NAME:
        output.display_error(f"--exclude-bench only means something with '{RESERVED_BENCH_NAME}', which names every bench")
        output.data_raw(ctx.get_help())
        raise typer.Exit(2)

    current_version = Version(get_current_fm_version())

    exclude_bench_list = [name.strip() for value in exclude_bench for name in value.split(",") if name.strip()]

    # The same registry completion and the picker use, so the set `all` migrates is the set the
    # shell offered. The bench named outright was already resolved and checked by the callback.
    target_benches = [b for b in resolve_bench_targets(address) if b not in exclude_bench_list] or None

    # The services tier is a PREREQUISITE, never an implicit side effect: a bench migrated
    # over stale global services is migrated into a world that does not exist yet, and the
    # cutovers that tier performs (v1.0.0 renames the addresses benches dial) are exactly
    # the ones that must be an explicit operator decision.
    #
    # `services migrate` self-corrects a ledger that disagrees with the compose file --
    # fixing the services tier is that command's whole job. This gate runs the opposite way:
    # it has no backstop below it, so a ledger that fools it here runs straight into
    # `_rewrite_db_hosts` (migrate_1_0_0.py), rewriting `db_host: global-db -> mariadb` in
    # every targeted bench's site_config.json against a daemon where the shared service is
    # still literally named `global-db`. So disk is corroborated here too, but only to
    # REFUSE, never to proceed: a parked rename marker means mid-rename, not cleanly old or
    # new, and a legacy compose outranks a ledger that claims current either way.
    services_manager = ctx.obj["services"]
    global_services_version = fm_config_manager.get_system_migration_version()

    parked_marker = read_marker(services_manager.path)
    if parked_marker is not None:
        output.display_error(
            f"The {parked_marker.engine} datadir is parked mid-rollback at {parked_marker.parked_to}. "
            "Resolve that rollback (or restore the parked directory by hand) before migrating benches."
        )
        raise typer.Exit(1)

    service_names = services_manager.compose_file_manager.get_services_list()
    if "global-db" in service_names and "mariadb" not in service_names:
        output.display_error(
            "fmx's global services & configuration are still on the old shape (the compose file "
            f"has 'global-db', not 'mariadb') whatever v{global_services_version} claims. Run "
            "'fmx services migrate' first."
        )
        raise typer.Exit(1)

    if global_services_version < current_version:
        output.display_error(
            f"fmx's global services & configuration are behind (v{global_services_version} < v{current_version}). "
            "Run 'fmx services migrate' first."
        )
        raise typer.Exit(1)

    benches_checked = []
    benches_migrated = []
    benches_skipped = []
    benches_failed = []
    benches_busy = []
    benches_parked = []

    if not target_benches:
        if output.wants_structured_data:
            output.print_data({"kind": "plan", "migrations": [], "benches": []})
        output.print("✓ No benches to migrate. fmx's global services & configuration are handled by fmx services migrate.")
        raise typer.Exit(0)

    if target_benches:
        for bench_name in target_benches:
            bench_path = CLI_BENCHES_DIRECTORY / bench_name
            if bench_path.exists():
                bench_version = get_bench_migration_version(bench_path)
                benches_checked.append((bench_name, bench_version))

    output_handler = get_global_output_handler()

    migrations = MigrationExecutor(
        fm_config_manager,
        skip_backup=skip_backup,
        skip_config_backup=skip_config_backup,
        skip_db_backup=skip_db_backup,
        exclude_benches=exclude_bench_list,
        auto_proceed=yes,
        dry_run=dry_run,
        rerun=rerun,
        on_failure=failure_action,
        target_benches=target_benches,
        migrate_global_services=False,
        output_handler=output_handler,
    )

    guard = (
        nullcontext()
        if dry_run
        else migration_guard(target_benches, drain=drain, maintenance=maintenance, action="bench migrate", output=output_handler)
    )
    # A dry run changes nothing, so it must never claim to be "starting" one -- the spinner
    # label names what this run actually does instead.
    # The spinner opens BEFORE the guard: the guard puts up a maintenance page and drains every
    # target bench's queue, up to the drain timeout EACH, and entering it first meant that whole
    # wait ran with nothing on screen.
    with spinner(output_handler, "Checking migration plan..." if dry_run else "Preparing benches for migration"), guard:
        if not dry_run:
            output_handler.change_head("Starting migration...")
        migration_status = migrations.execute()

    if not migration_status:
        raise typer.Exit(1)

    if dry_run:
        # Only when the executor showed NO plan. A bench already at this version is dropped by the
        # executor's nothing-to-do gate before discovery runs, so a dry run printed nothing at all
        # and read as a failed no-op; `--dry-run` is documented to print the plan, and "nothing to
        # migrate" is the plan. Saying it alongside a rendered plan would contradict it.
        if not migrations.migrations:
            up_to_date = [
                (bench_name, next((v for name, v in benches_checked if name == bench_name), None))
                for bench_name in target_benches
                if bench_name not in migrations.parked_benches
            ]
            # `result_emitted`: the executor itself already printed a plan document when discovery
            # found something to do but no step matched it -- a second one here would conflict.
            if output.wants_structured_data and not output.result_emitted:
                output.print_data(
                    {
                        "kind": "plan",
                        "migrations": [],
                        "benches": [
                            {"bench": name, "from_version": str(version) if version else None}
                            for name, version in up_to_date
                        ],
                    }
                )
            for bench_name, version in up_to_date:
                already = f" (v{version})" if version else ""
                output.print(f"{bench_name}: nothing to migrate{already}")
        return

    if target_benches:
        for bench_name in target_benches:
            if bench_name in migrations.parked_benches:
                benches_parked.append(bench_name)
                continue
            if bench_name in migrations.locked_out_benches:
                benches_busy.append(bench_name)
                continue

            bench_data = migrations.migrate_benches.get(bench_name)

            if bench_data and bench_data["exception"]:
                benches_failed.append(bench_name)
                continue

            # The run succeeded, so every bench that did not fail is at the current
            # version — including benches no migration touched, because the release
            # ships none for them. Keying the stamp off the last applied migration
            # would leave those benches pinned to their old version forever, and
            # every later command would keep demanding a migration that does nothing.
            bench_path = CLI_BENCHES_DIRECTORY / bench_name
            if bench_path.exists() and (bench_path / CLI_BENCH_CONFIG_FILE_NAME).exists():
                set_bench_migration_version(bench_path, current_version)

            if bench_data:
                benches_migrated.append(bench_name)
            else:
                benches_skipped.append(bench_name)

    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0))

    if benches_migrated:
        for bench_name in benches_migrated:
            orig_version = next((v for n, v in benches_checked if n == bench_name), None)
            table.add_row(
                "✅",
                f"[fm.info]{bench_name}[/fm.info]",
                f"[fm.warn]v{orig_version}[/fm.warn] → [fm.ok]v{current_version}[/fm.ok]",
            )

    if benches_skipped:
        for bench_name in benches_skipped:
            orig_version = next((v for n, v in benches_checked if n == bench_name), None)
            table.add_row(
                "⏭️ ", f"[fm.info]{bench_name}[/fm.info]", f"[fm.warn]v{orig_version}[/fm.warn] (already up to date)"
            )

    if benches_busy:
        for bench_name in benches_busy:
            orig_version = next((v for n, v in benches_checked if n == bench_name), None)
            reason = migrations.locked_out_benches.get(bench_name, "busy")
            table.add_row(
                "🔒", f"[fm.info]{bench_name}[/fm.info]", f"[fm.warn]v{orig_version}[/fm.warn] (busy, skipped: {reason})"
            )

    if benches_parked:
        for bench_name in benches_parked:
            orig_version = next((v for n, v in benches_checked if n == bench_name), None)
            reason = migrations.parked_benches.get(bench_name, "parked mid-switch")
            table.add_row(
                "🅿️ ", f"[fm.info]{bench_name}[/fm.info]", f"[fm.warn]v{orig_version}[/fm.warn] (skipped: {reason})"
            )

    if benches_failed:
        for bench_name in benches_failed:
            table.add_row("❌", f"[fm.info]{bench_name}[/fm.info]", "[fm.error]Migration failed[/fm.error]")

    output.print_data(table)

    if benches_failed:
        output.display_error(f"Check {CLI_LOG_DIRECTORY / 'fm.log'} for details", emoji_code=":warning:")
        raise typer.Exit(1)

    if benches_busy or benches_parked:
        raise typer.Exit(1)
