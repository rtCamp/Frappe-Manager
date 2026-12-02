import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock


@example(
    "Resume background jobs",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Check whether the resume lifted a recorded pause or a leftover suspend, as data",
    "{benchname} --json",
    detail="was_paused_by is leftover when nothing recorded the suspend -- a killed 'fmx jobs pause' or a parked switch that already let go of it.",
    benchname="mybench",
)
@bench_lock(operation="jobs resume")
def resume(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]
    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    # A parked switch owns this suspension: it is deliberate until `fmx switch` finishes it, goes
    # back, or dismisses it, so `jobs resume` must refuse rather than release a hold it did not set.
    in_progress = getattr(bench.bench_config.deployments, "in_progress", None)
    if in_progress is not None:
        output.display_error(
            f"{benchname} has a switch parked: its jobs stay paused until you finish it, go back "
            f"(fmx switch {benchname} --previous --restore-db), or accept it (fmx switch {benchname} --dismiss)."
        )
        raise typer.Exit(1)

    orchestrator = DeployOrchestrator(bench, output_handler=output)
    # Same override as `jobs pause`: an explicit resume must act regardless of this bench's own
    # `[workers].drain` default, which only gates the automatic drain-before-cycle commands.
    orchestrator.workers_config.drain = True

    if not orchestrator.rq_already_suspended():
        output.effect(f"Background jobs on {benchname} are not paused", changed=False)
        # Answered rather than silent: "nothing to resume" is the state the caller asked about,
        # and empty stdout is indistinguishable from a command that printed nothing.
        if output.wants_structured_data:
            output.print_data({"resumed": False, "was_paused_by": None})
        return

    orchestrator.resume_workers()

    jobs_cfg = bench.bench_config.jobs
    # The same leftover/recorded split `fmx jobs pause`'s own report draws: a `paused_at` means this
    # resume lifts a hold `pause` recorded; its absence means an unrecorded leftover (a killed
    # command, or a parked switch that already released its own hold).
    was_paused_by = "recorded" if jobs_cfg and jobs_cfg.paused_at else "leftover"
    if jobs_cfg is not None:
        jobs_cfg.paused_at = None
    bench.save_bench_config(print_message=False)

    output.effect(f"Resumed background jobs on {benchname}")
    if output.wants_structured_data:
        output.print_data({"resumed": True, "was_paused_by": was_paused_by})
