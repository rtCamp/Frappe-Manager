from contextlib import nullcontext
from enum import Enum
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import CLI_BENCHES_DIRECTORY
from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.migration_executor import MigrationExecutor
from frappe_manager.migration_manager.migration_guard import migration_guard
from frappe_manager.migration_manager.migration_helpers import MigrationBenches
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.utils.helpers import get_current_fm_version


class ServicesFailureAction(str, Enum):
    """What a failed services-tier migration does with the half-migrated state."""

    prompt = "prompt"
    rollback = "rollback"
    halt = "halt"


@example(
    "Migrate after a CLI update",
    "",
    detail="Updates the shared services (mariadb, nginx-proxy) and fmx's own config. No bench version is touched; run fmx migrate BENCH or fmx migrate all afterwards.",
)
@example(
    "Migrate unattended",
    "--yes",
)
@example(
    "See the plan without migrating",
    "--dry-run",
)
@example(
    "Halt on failure for inspection",
    "--on-failure halt",
    detail="A failed cutover is left exactly as it stopped, with the backup location printed, instead of being rolled back underneath you.",
)
def migrate_services(
    ctx: typer.Context,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Migrate without asking for confirmation."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the migration plan and exit without migrating; never prompts."),
    ] = False,
    skip_backup: Annotated[
        bool,
        typer.Option(
            "--skip-backup",
            help="Skip every pre-migration backup, both kinds (DANGEROUS; prefer --skip-db-backup, which keeps the near-free config backups the rollback restores).",
        ),
    ] = False,
    skip_config_backup: Annotated[
        bool,
        typer.Option(
            "--skip-config-backup",
            help="Skip the config-file backups (the services compose, fmx's own config).",
        ),
    ] = False,
    skip_db_backup: Annotated[
        bool,
        typer.Option(
            "--skip-db-backup",
            help="Skip the pre-upgrade datadir copy/archive and the whole-engine dump (DANGEROUS; one or the other is the only route back from a one-way engine upgrade, so use this only when taking either is impossible).",
        ),
    ] = False,
    on_failure: Annotated[
        ServicesFailureAction | None,
        typer.Option(
            "--on-failure",
            help="What to do when the migration fails: rollback (revert, the default), halt (leave everything as it stopped and report), prompt (ask).",
        ),
    ] = None,
    rerun: Annotated[
        bool,
        typer.Option("--rerun", help="Re-run the migration steps even when already up to date."),
    ] = False,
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
    Bring fmx's global services & configuration up to the current version.

    This is the host-wide half of a migration: the shared services every bench depends on (mariadb, nginx-proxy) and fmx's own configuration. Benches are never migrated here; fmx migrate refuses to run while this half is behind, so after a CLI update this command comes first.

    A migration here can briefly take every bench on the host down, because the shared services are every bench's database and only route in.

    Every running bench on the host is drained first (in-flight RQ jobs waited for, same as fmx restart) and gets fmx's own maintenance page while the run is in progress; the page comes down once the bench answers again, or stays up with a notice if the run stops with the bench down. --no-drain and --no-maintenance opt out of each.
    """
    fm_config_manager: FMConfigManager = ctx.obj["fm_config_manager"]
    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    current_version = Version(get_current_fm_version())
    global_services_version = fm_config_manager.get_system_migration_version()

    # The ledger can claim the rename is done while the compose file still carries the
    # pre-rename service names -- a config recreated after the real one was lost, or a stamp
    # written before the rename ever ran (`_baseline_a_new_host`'s old new-host guard did not
    # look at `services/` at all). Legacy names outrank the ledger there: a version that
    # disagrees with what is on disk is how a host gets stuck claiming current forever, with
    # nothing left that would ever run the rename again. An ordinary upgrade also has the old
    # names on disk, and its ledger is telling the truth about them, so the disagreement is
    # only real once the recorded version is at or past the release that did the rename.
    service_names = services_manager.compose_file_manager.get_services_list()
    legacy_services = "global-db" in service_names and "mariadb" not in service_names
    # The floor is the rename release's own `.dev0`, not the release: the stamp this rescues is
    # what `_baseline_a_new_host` wrote, which carries the running build's `.dev0`, and
    # `1.0.0.dev0 < 1.0.0` would leave exactly that host claiming current forever.
    rename_floor = Version(f"{MigrationV100.version}.dev0")
    if legacy_services and not rerun and not global_services_version < rename_floor:
        output.warning(
            f"The ledger says v{global_services_version}, but the compose file still has "
            "'global-db', not 'mariadb': migrating anyway to cut this install over."
        )
        rerun = True

    if not rerun and not global_services_version < current_version:
        if output.wants_structured_data:
            output.print_data({"kind": "plan", "status": "up_to_date", "from_version": str(global_services_version), "migrations": []})
        output.print(f"✓ Global services & configuration already at v{global_services_version}")
        raise typer.Exit(0)

    migrations = MigrationExecutor(
        fm_config_manager,
        skip_backup=skip_backup,
        skip_config_backup=skip_config_backup,
        skip_db_backup=skip_db_backup,
        auto_proceed=yes,
        dry_run=dry_run,
        rerun=rerun,
        on_failure=(on_failure.value if on_failure else "rollback"),
        # Benches deliberately untargeted: this command is the services tier. A migration
        # may still rewrite bench FILES where the cutover is atomic (v1.0.0 renames the
        # addresses benches dial), but bench versions are stamped only by fm migrate.
        target_benches=None,
        migrate_global_services=True,
        output_handler=output,
    )

    bench_names = list(MigrationBenches(CLI_BENCHES_DIRECTORY).get_all_benches())
    guard = (
        nullcontext()
        if dry_run
        else migration_guard(bench_names, drain=drain, maintenance=maintenance, action="services migrate", output=output)
    )
    # Spinner before guard: the guard drains EVERY bench on the host, up to the drain timeout
    # each, and entering it first ran that whole wait with nothing on screen.
    with spinner(output, "Checking migration plan..." if dry_run else "Preparing benches for migration"), guard:
        if not dry_run:
            output.change_head("Starting migration...")
        migration_status = migrations.execute()

    if not migration_status:
        raise typer.Exit(1)

    if dry_run:
        return

    # No ledger stamp here: the executor's finalize_success is the ONLY stamper of
    # [schema].version (and its rollback path the only rewinder), so a crash
    # between "migration done" and "version recorded" has no window to leave the two apart.

    output.effect(
        f"Global services & configuration: [fm.warn]v{global_services_version}[/fm.warn] → [fm.ok]v{current_version}[/fm.ok]"
    )
