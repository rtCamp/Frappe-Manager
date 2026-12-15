from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands.arguments import BenchNameArgument
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import WorkersConfig
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.modules.worker_drain import rq_suspended
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock


@example(
    "Stop a bench",
    "{benchname}",
    detail="Waits for in-flight RQ jobs first.",
    benchname="mybench",
)
@example(
    "Stop now, interrupting running jobs",
    "{benchname} --no-drain",
    benchname="mybench",
)
@bench_lock(operation="stop")
def stop(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Wait for in-flight RQ jobs before stopping the workers, and abort the stop if they outlast \\[workers].drain_timeout; --no-drain interrupts them instead.",
            show_default=True,
        ),
    ] = True,
):
    r"""
    Stop a bench's containers, admin tools and workers.

    In-flight background jobs are waited for first: a container stop gives a running job ten seconds and then kills it, which leaves the job recorded as still running with nothing to finish it until the bench starts again — RQ's own cleanup only runs from a live worker, and none exists while every container is down. If they outlast \[workers].drain_timeout the bench is left running and nothing is stopped, so the stop can be retried; --no-drain stops immediately and interrupts them.

    Nothing is deleted; fmx start brings the bench back.
    """
    # No migration gate here: "stop" is in app_callback's commands_skip_bench_migration
    # whitelist (with "delete"), i.e. stopping an unmigrated bench must always work.

    services_manager = ctx.obj["services"]

    output = get_global_output_handler()
    # Started before the bench is resolved: reaching its containers takes seconds on a loaded
    # host, and until a head appears the command has printed nothing at all, which reads as a hang.
    with spinner(output, f"Stopping {benchname}"):
        bench = Bench.get_object(benchname, services_manager, output_handler=output)

        orchestrator = DeployOrchestrator(bench, output_handler=output)
        if drain:
            # On timeout the workers are resumed and the stop aborts, leaving the bench exactly as
            # found so it can be retried or forced with --no-drain.
            # The `with` body is deliberately empty: `rq:suspended` is a redis key the bench's
            # RDB-persisted queue keeps, so it must clear BEFORE containers stop, or the flag survives
            # into `fm start` and workers come up silently processing nothing.
            with rq_suspended(orchestrator, output, action="stop"):
                pass
        else:
            kill_timeout = (bench.bench_config.workers or WorkersConfig()).kill_timeout
            output.warning(
                f"Stopping WITHOUT draining: in-flight jobs are interrupted "
                f"(container stop grace is 10s, force-stop after {kill_timeout}s)",
            )

        bench.stop()
