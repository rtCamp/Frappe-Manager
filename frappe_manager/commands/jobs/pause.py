from datetime import UTC, datetime
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import JobsConfig
from frappe_manager.site_manager.modules.compose_shape import redis_queue_depth
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.modules.worker_drain import drain_gate
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.helpers import format_short_timestamp, get_bench_connection_config, get_container_name_prefix
from frappe_manager.utils.process_lock import bench_lock


def _pause_result(bench: Bench, *, drained: bool) -> dict:
    """What `fmx jobs resume` needs to know before acting: when the pause landed, whether
    in-flight jobs were waited out, which worker services stopped taking new jobs, and -- only
    when DRAINED guarantees it -- how many jobs were still running (0: `drained` means the queue
    was confirmed idle, so this is read off that fact rather than re-probed)."""
    result: dict = {
        "paused_at": bench.bench_config.jobs.paused_at,
        "drained": drained,
        "workers": bench.workers.compose_file_manager.get_services_list()
        if bench.workers.compose_file_manager.exists()
        else [],
    }
    if drained:
        result["in_flight"] = 0
    return result


_PANEL_CARE = "Care (what happens to in-flight work)"


@example(
    "Pause background jobs",
    "{benchname}",
    detail="Waits for in-flight RQ jobs first; nothing new starts until 'fmx jobs resume'.",
    benchname="mybench",
)
@example(
    "Check whether the pause actually waited for in-flight jobs, as data",
    "{benchname} --no-drain --json",
    detail="drained comes back false and in_flight is left out entirely -- --no-drain never confirms the queue is idle, so the next command cannot assume zero.",
    benchname="mybench",
)
@example(
    "Pause without waiting for in-flight jobs",
    "{benchname} --no-drain",
    detail="Already-running job(s) keep going on their own; only new ones are blocked.",
    benchname="mybench",
)
@bench_lock(operation="jobs pause")
def pause(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Wait for in-flight RQ jobs to finish before returning; --no-drain pauses immediately and leaves them to finish on their own.",
            show_default=True,
            rich_help_panel=_PANEL_CARE,
        ),
    ] = True,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Suspend a bench's background job processing until 'fmx jobs resume' runs.

    Nothing already running is interrupted -- suspending only blocks new jobs from starting. Frappe's scheduler, emails and backups all go through this same queue, so all of them stop too. The pause is recorded on the bench and survives 'fmx stop'/'fmx start'; 'fmx info' shows it until 'fmx jobs resume' lifts it.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]
    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    orchestrator = DeployOrchestrator(bench, output_handler=output)
    # `[workers].drain` gates the automatic drain-before-cycle guard restart/stop/update use; `jobs
    # pause` is an explicit operator request to suspend, not one of those cycles, so it must act
    # regardless of that bench's own default. In-memory only, never persisted.
    orchestrator.workers_config.drain = True

    jobs_cfg = bench.bench_config.jobs
    if jobs_cfg and jobs_cfg.paused_at and orchestrator.rq_already_suspended():
        output.effect(
            f"Background jobs on {benchname} are already paused ({format_short_timestamp(jobs_cfg.paused_at)}).",
            changed=False,
        )
        # The no-op answers too: a caller that asked for a document and got empty stdout cannot
        # tell "already paused" from a command that printed nothing, which is the state it is
        # asking about. `drained` is absent because nothing was drained on this call.
        if output.wants_structured_data:
            output.print_data({"paused_at": jobs_cfg.paused_at, "already_paused": True})
        return

    # The drain is the wait in this command, up to the bench's drain timeout, and its heads had
    # no spinner to render into.
    with spinner(output, f"Pausing background jobs on {benchname}"):
        if drain:
            redis_cfg = bench.bench_config.redis
            queue_url = get_bench_connection_config(
                get_container_name_prefix(bench.name),
                redis_cfg.cache if redis_cfg else None,
                redis_cfg.queue if redis_cfg else None,
            )["redis_queue"]
            depth = redis_queue_depth(queue_url, orchestrator.container_command_runner())
            running = depth[1] if depth else 0
            if running:
                output.change_head(f"Waiting for {running} running job(s) to finish")
            if not drain_gate(orchestrator, output, action="pause"):
                output.display_error(
                    f"Could not pause background jobs on {benchname}: the queue could not be drained (see above)."
                )
                raise typer.Exit(1)
        else:
            output.warning("Pausing WITHOUT waiting: already-running job(s) keep going; no new jobs start.")
            orchestrator.suspend_workers_now()

    bench.bench_config.jobs = jobs_cfg or JobsConfig()
    bench.bench_config.jobs.paused_at = datetime.now(UTC).isoformat()
    bench.save_bench_config(print_message=False)

    output.effect(f"Paused background jobs on {benchname}; nothing new starts until 'fmx jobs resume {benchname}'")
    if output.wants_structured_data:
        output.print_data(_pause_result(bench, drained=drain))
