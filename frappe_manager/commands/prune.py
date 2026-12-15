"""`fm prune`: one bench's disk hygiene -- releases, backup sessions, log rotation, leaked
run containers.

Cleanup in fm is COMMAND-TRIGGERED only: nothing prunes as a side effect of a deploy or a
migration (those print a size-aware hint at most). This command is the bench-tier trigger;
`fm services prune` is the host-tier one.

Four categories, all run by default, narrowed with --only:

- releases:   deploy history rows, their unreferenced DB-dump dirs and local images
  (exactly the old `fm prune`; retention from [switch].keep_releases or --keep-releases)
- backups:    migration and workers backup sessions under <bench>/backups/
  (retention from [prune].keep_backup_sessions, bench overriding host)
- logs:       gzip + truncate-in-place rotation of the bench's frappe and nginx logs
  (threshold [prune].rotate_logs_over, archives kept per [prune].keep_log_archives)
- containers: `docker compose run --rm` containers under this bench that the compose CLI
  never got to remove (its `--rm` is client-side; a killed CLI leaks a running container --
  see utils/uninstall.py's `leaked_run_containers`)

Deliberately whitelisted from the migration gate: reclaiming disk must work on a bench that
is behind (a full disk is exactly when you cannot migrate). Holds the bench's EXCLUSIVE
lock: it deletes state a concurrent switch/bake would be reading.
"""

from enum import Enum
from pathlib import Path
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands.arguments import (
    JsonFieldsOption,
    JsonResultOption,
    RequiredBenchNameArgument,
    _apply_fields,
)
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.helpers import get_container_name_prefix
from frappe_manager.utils.process_lock import bench_lock
from frappe_manager.utils.prune import (
    LogPrune,
    SessionPrune,
    execute_log_prune,
    execute_session_prune,
    format_size,
    parse_size,
    plan_log_prune,
    plan_session_prune,
)
from frappe_manager.utils.uninstall import leaked_run_containers


class PruneCategory(str, Enum):
    releases = "releases"
    backups = "backups"
    logs = "logs"
    containers = "containers"


def resolve_prune_settings(
    fm_config: FMConfigManager,
    bench_prune,
    *,
    keep_backups: int | None = None,
    keep_logs: int | None = None,
    rotate_over: str | None = None,
) -> tuple[int, int, int]:
    """(keep_backup_sessions, keep_log_archives, rotate_over_bytes).

    Precedence per key: command flag -> bench [prune] -> host [prune] -> built-in default
    (the host model's defaults). ``bench_prune`` is a BenchPruneConfig or None.
    """
    host = fm_config.prune

    def pick(flag, bench_value, host_value):
        if flag is not None:
            return flag
        if bench_value is not None:
            return bench_value
        return host_value

    sessions = pick(keep_backups, getattr(bench_prune, "keep_backup_sessions", None), host.keep_backup_sessions)
    archives = pick(keep_logs, getattr(bench_prune, "keep_log_archives", None), host.keep_log_archives)
    over = pick(rotate_over, getattr(bench_prune, "rotate_logs_over", None), host.rotate_logs_over)
    return int(sessions), int(archives), parse_size(over)


def report_session_plans(output, plans: list[SessionPrune], dry_run: bool) -> int:
    """One `Backups :` line naming each root's stale/kept counts and size, then every
    session directory that goes, one row each -- same shape the releases category has
    always used for its backup dirs. Deletions are never anonymous. Returns bytes."""
    parts = []
    total = 0
    for plan in plans:
        if not plan.count:
            continue
        total += plan.size
        parts.append(f"{plan.root.name}: {plan.count} session(s) beyond keep {plan.kept} ({format_size(plan.size)})")
    verb = "would remove" if dry_run else "removed"
    if parts:
        output.print(f"Backups  : {verb} " + " · ".join(parts), emoji_code="")
        for plan in plans:
            for stale in plan.stale:
                output.print(f"session     {stale}", emoji_code="", prefix="  ")
    else:
        output.print("Backups  : nothing beyond retention", emoji_code="")
    return total


def report_log_plan(output, plan: LogPrune, dry_run: bool) -> int:
    """One `Logs :` line (files rotated with sizes, archives dropped), then one row per
    touched path: `rotate` for a live file about to be archived+truncated, `drop` for an
    old archive leaving the disk. Returns bytes."""
    verb = "would rotate" if dry_run else "rotated"
    if not plan.rotations and not plan.drop_count:
        output.print("Logs     : nothing over the rotation threshold", emoji_code="")
        return 0
    parts = []
    if plan.rotations:
        names = ", ".join(f"{r.path.name} ({format_size(r.size)})" for r in plan.rotations)
        parts.append(f"{verb} {names}")
    if plan.drop_count:
        parts.append(f"{'would drop' if dry_run else 'dropped'} {plan.drop_count} old archive(s)")
    output.print("Logs     : " + " · ".join(parts), emoji_code="")
    for rotation in plan.rotations:
        output.print(f"rotate      {rotation.path}", emoji_code="", prefix="  ")
        for old in rotation.archives_to_drop:
            output.print(f"drop        {old}", emoji_code="", prefix="  ")
    for old in plan.archives_to_drop:
        output.print(f"drop        {old}", emoji_code="", prefix="  ")
    return plan.rotate_size


def session_plan_rows(plans: list[SessionPrune]) -> list[dict]:
    """Root/kept/stale-path/byte rows for roots with something stale -- the same filter
    `report_session_plans` prints, raw bytes instead of a formatted size."""
    return [
        {"root": str(p.root), "kept": p.kept, "paths": [str(s) for s in p.stale], "bytes": p.size}
        for p in plans
        if p.count
    ]


def log_plan_payload(plan: LogPrune) -> dict:
    """Rotations (live file, its bytes, archives it drops) plus archives dropped standalone --
    the same rows `report_log_plan` prints, raw bytes instead of a formatted size."""
    return {
        "rotations": [
            {"path": str(r.path), "bytes": r.size, "archives_to_drop": [str(a) for a in r.archives_to_drop]}
            for r in plan.rotations
        ],
        "archives_to_drop": [str(a) for a in plan.archives_to_drop],
        "bytes": plan.rotate_size,
    }


def _release_plan_payload(summary: dict | None, applicable: bool) -> dict:
    """Entries/kept counts plus the backup dirs and images a release prune would remove.

    No bytes: `DeployOrchestrator.prune_releases` never sizes what it prunes, and neither does
    the prose line built from it.
    """
    if not applicable or summary is None:
        return {"applicable": False, "entries": 0, "kept": 0, "backups": [], "images": []}
    return {
        "applicable": True,
        "entries": summary["entries"],
        "kept": summary["kept"],
        "backups": summary["backups"],
        "images": summary["images"],
    }


@example(
    "See what a prune would remove, without removing it",
    "{benchname} --dry-run",
    benchname="mybench",
)
@example(
    "Everything: old releases, old backup sessions, oversized logs",
    "{benchname}",
    detail="Shows the full plan (every path) first, then asks. A bare Enter aborts; type y to proceed, or pass --yes.",
    benchname="mybench",
)
@example(
    "Only rotate the logs",
    "{benchname} --only logs",
    benchname="mybench",
)
@example(
    "Keep only the last 3 releases",
    "{benchname} --only releases --keep-releases 3",
    benchname="mybench",
)
@bench_lock(operation="prune")
def prune(
    ctx: typer.Context,
    benchname: RequiredBenchNameArgument,
    only: Annotated[
        list[PruneCategory] | None,
        typer.Option(
            "--only",
            help="Run only this category (repeatable): releases, backups, logs, containers. Default: all four.",
            show_default=False,
        ),
    ] = None,
    keep_releases: Annotated[
        int | None,
        typer.Option(
            "--keep-releases",
            "--keep",
            metavar="N",
            help="Releases to keep instead of \\[switch].keep_releases. Minimum 1: the current release is never pruned.",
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
    Reclaim this bench's disk: old deploy releases, old backup sessions, oversized logs

    Plan-first: the full plan (every path that would be touched) is printed, then one confirmation covers it; a bare Enter aborts, --yes skips the question, --dry-run stops after the plan. Runs all three categories by default; narrow with --only. Retention comes from the \\[prune] table (bench overriding host) and \\[switch].keep_releases; flags override for one run. Log rotation copies to <name>.log.<timestamp>.gz and truncates the live file in place, because the writing processes hold it open. Nothing in fmx cleans up on its own: this command (and fmx services prune for the host tier) is the only trigger.
    """
    from frappe_manager.commands.deploy import _reject_impossible_keep
    from frappe_manager.site_manager.modules.deploy_orchestrator import DeployError, DeployOrchestrator

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    _reject_impossible_keep(output, keep_releases)

    services_manager = ctx.obj["services"]
    fm_config: FMConfigManager = ctx.obj["fm_config_manager"]
    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    categories = set(only) if only else set(PruneCategory)
    keep_sessions, keep_archives, over_bytes = resolve_prune_settings(
        fm_config,
        bench.bench_config.prune,
        keep_backups=keep_backups,
        keep_logs=keep_logs,
        rotate_over=rotate_over,
    )

    total = 0

    release_summary = None
    release_applicable = False
    if PruneCategory.releases in categories:
        if bench.bench_config.runtime != BenchRuntime.image:
            output.print("Releases : not an image-runtime bench, nothing to prune", emoji_code="")
        else:
            release_applicable = True
            try:
                release_summary = DeployOrchestrator(bench, output_handler=output).prune_releases(
                    keep=keep_releases, dry_run=True
                )
            except DeployError as e:
                output.display_error(str(e))
                raise typer.Exit(1) from e
            if not release_summary["entries"]:
                output.print(
                    f"Releases : nothing to prune ({release_summary['kept']} release(s) recorded, all within retention)",
                    emoji_code="",
                )
            else:
                detail = f"would prune {release_summary['entries']} release(s), keep {release_summary['kept']}"
                if release_summary["backups"]:
                    detail += f" · {len(release_summary['backups'])} backup dir(s)"
                if release_summary["images"]:
                    detail += f" · {len(release_summary['images'])} image(s)"
                output.print(f"Releases : {detail}", emoji_code="")
                for backup_dir in release_summary["backups"]:
                    output.print(f"backup dir  {backup_dir}", emoji_code="", prefix="  ")
                for image in release_summary["images"]:
                    output.print(f"image       {image}", emoji_code="", prefix="  ")

    session_plans = []
    backups_bytes = 0
    if PruneCategory.backups in categories:
        # Walks every backup session on disk, which is the same directory-walk cost that made
        # `fmx delete` look stuck, and it happens before the operator is asked anything.
        with spinner(output, "Measuring backup sessions"):
            session_plans = [
                plan_session_prune(bench.path / "backups" / group, keep_sessions)
                for group in ("migrations", "workers")
            ]
        backups_bytes = report_session_plans(output, session_plans, dry_run=True)
        total += backups_bytes

    log_plan = None
    logs_bytes = 0
    if PruneCategory.logs in categories:
        log_dirs = [
            bench.path / "workspace" / "frappe-bench" / "logs",
            bench.path / "configs" / "nginx" / "logs",
        ]
        with spinner(output, "Measuring logs"):
            log_plan = plan_log_prune(log_dirs, over_bytes, keep_archives)
        logs_bytes = report_log_plan(output, log_plan, dry_run=True)
        total += logs_bytes

    leaked_containers: list[str] = []
    if PruneCategory.containers in categories:
        if bench.docker_client.server_running():
            known = set(bench.docker_client.container_names(get_container_name_prefix(bench.name)))
            leaked_containers = leaked_run_containers(bench.docker_client, [str(bench.path)], known=known)
            if leaked_containers:
                output.print(f"Containers: {len(leaked_containers)}  leaked 'docker compose run' container(s)", emoji_code="")
                for name in leaked_containers:
                    output.print(f"rm          {name}", emoji_code="", prefix="  ")
            else:
                output.print("Containers: none leaked", emoji_code="")
        else:
            output.print("Containers: docker is not reachable, skipped", emoji_code="")

    if total:
        output.print(f"Total    : ~{format_size(total)} reclaimable", emoji_code="")

    # `kind` tells a reader WHICH document this is without consulting documentation: every
    # `--dry-run --json` answers "plan" except `fmx create`, whose dry run is the resolved config.
    plan_payload: dict = {"kind": "plan", "bench": benchname, "categories": [], "total_bytes": total}
    if PruneCategory.releases in categories:
        release_row = {"category": "releases", **_release_plan_payload(release_summary, release_applicable)}
        plan_payload["categories"].append(release_row)
    if PruneCategory.backups in categories:
        plan_payload["categories"].append(
            {"category": "backups", "sessions": session_plan_rows(session_plans), "bytes": backups_bytes}
        )
    if PruneCategory.logs in categories:
        plan_payload["categories"].append({"category": "logs", **log_plan_payload(log_plan)})
    if PruneCategory.containers in categories:
        plan_payload["categories"].append({"category": "containers", "stale": leaked_containers})

    nothing_to_do = (
        (release_summary is None or not release_summary["entries"])
        and not any(plan.count for plan in session_plans)
        and (log_plan is None or (not log_plan.rotations and not log_plan.drop_count))
        and not leaked_containers
    )
    if dry_run:
        if output.wants_structured_data:
            output.print_data(plan_payload)
        return
    if nothing_to_do:
        if output.wants_structured_data:
            output.print_data({"bench": benchname, "reclaimed_bytes": 0, "failed_paths": []})
        return

    if not yes:
        choice = output.prompt_ask(
            prompt="Proceed with the deletions and rotations listed above? (default: no)",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes",
        )
        if choice != "yes":
            output.print("Aborted; nothing touched", emoji_code="")
            raise typer.Exit(1)

    reclaimed = 0
    failed_paths: list[Path] = []
    if release_summary is not None and release_summary["entries"]:
        try:
            DeployOrchestrator(bench, output_handler=output).prune_releases(keep=keep_releases, dry_run=False)
        except DeployError as e:
            output.display_error(str(e))
            raise typer.Exit(1) from e
    # Deleting whole backup sessions and gzipping live logs are both minutes on a real bench,
    # and both ran with nothing on screen between the prompt and the final total.
    for plan in session_plans:
        with spinner(output, f"Removing backup sessions under {plan.root.name}"):
            freed, failed = execute_session_prune(plan)
        reclaimed += freed
        failed_paths += failed
    if leaked_containers:
        with spinner(output, "Removing leaked containers"):
            for name in leaked_containers:
                output.change_head(f"Removing container {name}")
                try:
                    bench.docker_client.rm(name, force=True, volumes=True, stream=False)
                except Exception as e:
                    failed_paths.append(f"container {name}: {e}")
    if log_plan is not None:
        with spinner(output, "Rotating and compressing logs"):
            freed, failed = execute_log_prune(log_plan)
        # The live files being rotated shrink rather than vanish, so their size is always
        # reclaimed; only the dropped archives need the post-delete check above.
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
        output.print_data(
            {"bench": benchname, "reclaimed_bytes": reclaimed, "failed_paths": [str(p) for p in failed_paths]}
        )
