import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock


@example(
    "Resume background jobs",
    "{benchname}",
    benchname="mybench",
)
@bench_lock(operation="jobs resume")
def resume(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
):
    """
    Lift a pause set by 'fmx jobs pause': RQ starts handing out new jobs again.
    """
    output = get_global_output_handler()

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
        jobs_cfg = bench.bench_config.jobs
        if jobs_cfg is not None and jobs_cfg.paused_at:
            # Redis was never actually suspended (or recovered on its own) while
            # `[jobs].paused_at` still says paused -- the record is stale, not a real hold, and
            # left alone it suppresses `check_leftovers`' own suspend probe forever
            # (`_jobs_recorded_pause`, leftovers.py).
            jobs_cfg.paused_at = None
            bench.save_bench_config(print_message=False)
            output.effect(
                f"Background jobs on {benchname} were already running; cleared the pause record",
                changed=True,
            )
        else:
            output.effect(f"Background jobs on {benchname} are not paused", changed=False)
        return

    jobs_cfg = bench.bench_config.jobs
    if jobs_cfg is not None:
        jobs_cfg.paused_at = None
    bench.save_bench_config(print_message=False)

    # The record must already be clear before this call: `resume_workers()` (deploy_orchestrator.py)
    # refuses to lift a hold while `[jobs].paused_at` is still set, to protect a parked switch's own
    # suspend -- clearing it after would leave `rq:suspended` set with the "Resumed" message lying
    # about it.
    orchestrator.resume_workers()

    output.effect(f"Resumed background jobs on {benchname}")
