"""`fm services prune`: the host tier's disk hygiene.

The bench-tier counterpart is `fm prune BENCH`; this one covers what belongs to fm itself
and to the shared services:

- backups: host-tier migration backup sessions (~/frappe/backups/migrations/<ts>/) and the
  wholesale `services_<date>` directory backups a services recreate leaves in
  ~/frappe/backups/ -- both kept to [prune].keep_backup_sessions
- logs:    the shared services' log files (~/frappe/services/mariadb/logs/,
  ~/frappe/services/nginx-proxy/logs/), gzip + truncate-in-place like the bench command.
  fm.log is excluded: it rotates itself.

Purely path-based: it never talks to docker or constructs a ServicesManager, so it works on
a stopped stack and on an install whose services tier is behind (it is whitelisted from the
migration gate for exactly that reason -- a full disk is when you cannot migrate). Holds
the ordinary SHARED host grip like any command, so a running migration (exclusive) refuses
it and it refuses to start mid-migration, with no machinery of its own.
"""

from pathlib import Path
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import CLI_DIR, CLI_SERVICES_DIRECTORY
from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.prune import (
    execute_log_prune,
    execute_session_prune,
    format_size,
    parse_size,
    plan_log_prune,
    plan_session_prune,
)


def _legacy_services_dirs(backups_root: Path, keep: int) -> list[Path]:
    """`services_<date>` wholesale backups beyond the newest ``keep``, oldest first.

    A services recreate renames the whole services directory here; nothing else manages
    those dirs, so they are retained like sessions of their own group.
    """
    if not backups_root.is_dir():
        return []
    dirs = [p for p in backups_root.iterdir() if p.is_dir() and p.name.startswith("services_")]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return list(reversed(dirs[keep:]))


@example("See what a prune would remove, without removing it", "--dry-run")
@example(
    "Reclaim host-tier disk: old backup sessions, oversized service logs",
    "",
    detail="Shows the full plan (every path) first, then asks. A bare Enter aborts; type y to proceed, or pass --yes.",
)
@example("Only rotate the shared services' logs", "--only logs")
def prune_services(
    ctx: typer.Context,
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Run only this category: backups or logs. Default: both.",
            show_default=False,
        ),
    ] = None,
    keep_backups: Annotated[
        int | None,
        typer.Option(
            "--keep-backups",
            metavar="N",
            help="Backup sessions to keep per location instead of \\[prune].keep_backup_sessions.",
            show_default=False,
        ),
    ] = None,
    keep_logs: Annotated[
        int | None,
        typer.Option(
            "--keep-logs",
            metavar="N",
            help="Rotated archives to keep per log file instead of \\[prune].keep_log_archives.",
            show_default=False,
        ),
    ] = None,
    rotate_over: Annotated[
        str | None,
        typer.Option(
            "--rotate-over",
            metavar="SIZE",
            help="Rotate log files larger than this instead of \\[prune].rotate_logs_over.",
            show_default=False,
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Prune without asking for confirmation."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the plan and exit without deleting anything; never prompts."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Reclaim the host tier's disk: fmx's own backup sessions and the shared services' logs.

    Plan-first: the full plan (every path that would be touched) is printed, then one confirmation covers it; a bare Enter aborts, --yes skips the question, --dry-run stops after the plan. Covers ~/frappe/backups (migration sessions and services_<date> wholesale backups) and the shared services' log files. Retention comes from the \\[prune] table in fm_config.toml; flags override for one run. fm.log is not touched: it rotates itself. The bench tier has its own command, fmx prune BENCH.
    """
    if only is not None and only not in ("backups", "logs"):
        raise typer.BadParameter(f"Unknown category '{only}': expected backups or logs.")

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    fm_config: FMConfigManager = ctx.obj["fm_config_manager"]
    keep_sessions = keep_backups if keep_backups is not None else fm_config.prune.keep_backup_sessions
    keep_archives = keep_logs if keep_logs is not None else fm_config.prune.keep_log_archives
    over_bytes = parse_size(rotate_over if rotate_over is not None else fm_config.prune.rotate_logs_over)

    from frappe_manager.utils.prune import dir_size

    backups_root = CLI_DIR / "backups"

    total = 0
    backups_bytes = 0
    plan = None
    legacy: list = []
    if only in (None, "backups"):
        plan = plan_session_prune(backups_root / "migrations", keep_sessions)
        legacy = _legacy_services_dirs(backups_root, keep_sessions)
        legacy_size = sum(dir_size(p) for p in legacy)
        parts = []
        if plan.count:
            parts.append(f"migrations: {plan.count} session(s) beyond keep {plan.kept} ({format_size(plan.size)})")
            backups_bytes += plan.size
        if legacy:
            parts.append(f"services_*: {len(legacy)} old dir(s) ({format_size(legacy_size)})")
            backups_bytes += legacy_size
        total += backups_bytes
        if parts:
            output.print("Backups  : would remove " + " · ".join(parts), emoji_code="")
            for stale in plan.stale:
                output.print(f"session     {stale}", emoji_code="", prefix="  ")
            for stale in legacy:
                output.print(f"session     {stale}", emoji_code="", prefix="  ")
        else:
            output.print("Backups  : nothing beyond retention", emoji_code="")

    log_plan = None
    logs_bytes = 0
    if only in (None, "logs"):
        from frappe_manager.commands.prune import report_log_plan

        log_dirs = [
            CLI_SERVICES_DIRECTORY / "mariadb" / "logs",
            CLI_SERVICES_DIRECTORY / "nginx-proxy" / "logs",
        ]
        log_plan = plan_log_prune(log_dirs, over_bytes, keep_archives)
        logs_bytes = report_log_plan(output, log_plan, dry_run=True)
        total += logs_bytes

    if total:
        output.print(f"Total    : ~{format_size(total)} reclaimable", emoji_code="")

    from frappe_manager.commands.prune import log_plan_payload, session_plan_rows

    plan_payload: dict = {"kind": "plan", "categories": [], "total_bytes": total}
    if only in (None, "backups"):
        plan_payload["categories"].append(
            {
                "category": "backups",
                "sessions": session_plan_rows([plan]) if plan is not None else [],
                "legacy": [str(p) for p in legacy],
                "legacy_bytes": legacy_size if legacy else 0,
                "bytes": backups_bytes,
            }
        )
    if only in (None, "logs"):
        plan_payload["categories"].append({"category": "logs", **log_plan_payload(log_plan)})

    nothing_to_do = (
        (plan is None or not plan.count)
        and not legacy
        and (log_plan is None or (not log_plan.rotations and not log_plan.drop_count))
    )
    if dry_run:
        if output.wants_structured_data:
            output.print_data(plan_payload)
        return
    if nothing_to_do:
        if output.wants_structured_data:
            output.print_data({"reclaimed_bytes": 0, "failed_paths": []})
        return

    if not yes:
        choice = output.prompt_ask(
            prompt="Proceed with the deletions and rotations listed above? (default: no)",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes",
        )
        if choice != "yes":
            output.print("Aborted; nothing touched.", emoji_code="")
            raise typer.Exit(1)

    reclaimed = 0
    failed_paths: list[Path] = []
    if plan is not None:
        freed, failed = execute_session_prune(plan)
        reclaimed += freed
        failed_paths += failed
    if legacy:
        import shutil

        for stale in legacy:
            size = dir_size(stale)
            shutil.rmtree(stale, ignore_errors=True)
            if stale.exists():
                failed_paths.append(stale)
            else:
                reclaimed += size
    if log_plan is not None:
        freed, failed = execute_log_prune(log_plan)
        reclaimed += freed + log_plan.rotate_size
        failed_paths += failed

    for path in failed_paths:
        output.info(f"Could not remove {path}")

    if failed_paths:
        output.effect(
            f"Done     : ~{format_size(reclaimed)} reclaimed; could not remove {len(failed_paths)} path(s) (see -v)",
            emoji_code="",
        )
    else:
        output.effect(f"Done     : ~{format_size(reclaimed)} reclaimed", emoji_code="")

    if output.wants_structured_data:
        output.print_data({"reclaimed_bytes": reclaimed, "failed_paths": [str(p) for p in failed_paths]})
