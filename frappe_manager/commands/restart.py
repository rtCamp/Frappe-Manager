from contextlib import nullcontext
from typing import Annotated

import typer
from typer._click.core import ParameterSource
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.docker import DockerException
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import WorkersConfig
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.helpers import ImageRef
from frappe_manager.utils.process_lock import bench_lock

_PANEL_SCOPE = "Scope (which services)"
_PANEL_CARE = "Care (what happens to in-flight work)"
_PANEL_ADVANCED = "Advanced"


def _deployed_image_result(bench: Bench) -> dict:
    """The currently recorded deploy, read off the bench's own config -- a restart never changes it."""
    deployments = bench.bench_config.deployments
    current = deployments.current if deployments else None
    if not current:
        return {}
    result: dict = {"image": current.app_image, "deploy_id": current.deployed_at}
    digest = ImageRef.parse(current.app_image).digest
    if digest:
        result["digest"] = digest
    return result


def _present_services(bench: Bench, candidates: list[str]) -> list[str]:
    """CANDIDATES narrowed to the ones this bench's own compose files actually define."""
    main_services = set(bench.compose_file_manager.get_services_list())
    worker_services = (
        set(bench.workers.compose_file_manager.get_services_list())
        if bench.workers.compose_file_manager.exists()
        else set()
    )
    known = main_services | worker_services
    return [s for s in candidates if s in known]


def _service_states(bench: Bench, services: list[str]) -> list[dict]:
    """Current running state for each of SERVICES, read off compose rather than guessed."""
    status = dict(bench.docker_ops.get_services_running_status())
    try:
        containers = bench.workers.compose_file_manager.get_container_names().values()
        all_statuses = bench.workers.docker_client.compose.get_all_services_status()
        status.update({s["Service"]: s["State"] for s in all_statuses if s.get("Name") in containers})
    except DockerException:
        pass
    return [{"service": s, "state": status.get(s)} for s in services]


def _restart_targets(
    bench: Bench, *, web: bool, workers: bool, redis: bool, nginx: bool, use_container_restart: bool
) -> list[str]:
    """The services THIS run restarted, named off the bench's own compose rather than guessed."""
    targets: list[str] = []
    if web:
        targets += _present_services(bench, ["frappe", "socketio"])
        if use_container_restart:
            targets += _present_services(bench, ["nginx"])
    if redis:
        targets += _present_services(bench, ["redis-cache", "redis-queue"])
    if workers:
        targets += _present_services(bench, ["schedule"])
        targets += (
            bench.workers.compose_file_manager.get_services_list()
            if bench.workers.compose_file_manager.exists()
            else []
        )
    if nginx and "nginx" not in targets:
        targets += _present_services(bench, ["nginx"])
    return targets


@example(
    "Restart web and workers",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Restart workers only",
    "{benchname} --workers --no-web",
    benchname="mybench",
)
@example(
    "Restart without waiting for in-flight jobs",
    "{benchname} --no-drain",
    detail="Interrupted; RQ marks the job failed (or retries it) within about 10 minutes.",
    benchname="mybench",
)
@example(
    "Restart one service",
    "{benchname} --service socketio",
    detail="Repeatable, and it skips the drain.",
    benchname="mybench",
)
@example(
    "Rolling web restart",
    "{benchname} --rolling",
    benchname="mybench",
)
@bench_lock(operation="restart")
def restart(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    web: Annotated[
        bool,
        typer.Option(
            help="Restart the web tier (frappe and socketio).",
            rich_help_panel=_PANEL_SCOPE,
        ),
    ] = True,
    workers: Annotated[
        bool,
        typer.Option(
            help="Restart the worker tier (schedule and the RQ workers).",
            rich_help_panel=_PANEL_SCOPE,
        ),
    ] = True,
    redis: Annotated[
        bool,
        typer.Option(
            help="Restart redis too; this briefly disconnects every consumer.",
            rich_help_panel=_PANEL_SCOPE,
        ),
    ] = False,
    nginx: Annotated[
        bool,
        typer.Option(
            help="Restart the bench nginx service, e.g. after a proxy or TLS config change.",
            rich_help_panel=_PANEL_SCOPE,
        ),
    ] = False,
    recreate: Annotated[
        bool,
        typer.Option(
            "--recreate",
            help="Replace the containers (compose up --force-recreate) instead of restarting the supervisor processes inside them: the only way a new image pulled under the same tag, or a compose/env change, actually takes effect. Slower, and every consumer of the restarted service reconnects. The bench nginx is restarted with them, because it resolves its upstreams once and caches the addresses a recreate changes.",
            rich_help_panel=_PANEL_ADVANCED,
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Kill everything fast instead of restarting it gracefully. Implies --no-drain; conflicts with --drain and --rolling.",
            rich_help_panel=_PANEL_CARE,
        ),
    ] = False,
    rolling: Annotated[
        bool,
        typer.Option(
            "--rolling",
            help="Recreates the web tier on the current image tag with the old replica running until the new one is healthy, then drains it before removing it -- minimises the request-drop window rather than closing it (about one request per swap under continuous load). Image benches only, web-only, so it conflicts with --redis, --nginx and --no-web. For zero loss, use a maintenance window instead.",
            rich_help_panel=_PANEL_CARE,
        ),
    ] = False,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Wait for in-flight RQ jobs before restarting workers, and abort the restart if they outlast \\[workers].drain_timeout.",
            rich_help_panel=_PANEL_CARE,
        ),
    ] = True,
    service: Annotated[
        list[str],
        typer.Option(
            "--service",
            metavar="SERVICE",
            help="Restart only the named service (repeatable); overrides the group flags and skips the drain.",
            show_default=False,
            rich_help_panel=_PANEL_SCOPE,
        ),
    ] = [],
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Restart bench services: web and workers by default, redis and nginx on request

    Workers drain first: fmx waits up to \\[workers].drain_timeout for in-flight jobs, and rather than kill a job that overruns it resumes the workers and aborts the restart before any service is touched. --no-drain skips the wait and interrupts running jobs, --force kills everything fast, and a run naming --service skips the drain as well.

    Restart bounces what is already running, and a stopped bench is fmx start's job: unlike a restart, start also reconciles the bench nginx config and the global proxy entry.
    """

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    # First in the body, but NOT before the bench is resolved: the address argument's own
    # callback runs ahead of any of this, so `fmx restart nosuchbench --rolling --recreate`
    # reports the missing bench and never mentions the flag conflict.
    drain_explicit = ctx.get_parameter_source("drain") == ParameterSource.COMMANDLINE

    if rolling and recreate:
        output.display_error(
            "--rolling cannot be combined with --recreate: --rolling swaps web containers one at a time, "
            "--recreate replaces them all at once. Drop whichever you did not mean."
        )
        raise typer.Exit(code=2)

    if force and rolling:
        output.display_error(
            "--force cannot be combined with --rolling (the rolling swap replaces web containers gracefully). "
            "Drop --force for a graceful swap, or --rolling to restart hard."
        )
        raise typer.Exit(code=2)

    if force and drain_explicit and drain:
        output.display_error(
            "--force cannot be combined with --drain (drain waits for in-flight jobs; force kills them). "
            "Drop --force to let jobs finish, or --drain to stop waiting."
        )
        raise typer.Exit(code=2)

    if drain_explicit and drain and not workers:
        output.display_error(
            "--drain cannot be combined with --no-workers (drain suspends the worker tier "
            "before restarting it; with workers excluded there is nothing to drain)"
        )
        raise typer.Exit(code=2)

    if service:
        if rolling:
            output.display_error("--service cannot be combined with --rolling")
            raise typer.Exit(code=2)
        if drain_explicit and drain:
            output.display_error(
                "--service cannot be combined with --drain (drain applies to the worker group: --workers --drain)"
            )
            raise typer.Exit(code=2)

    # --rolling swaps the web containers and, at most, cycles the workers afterwards: its branch
    # returns before the redis, nginx and web legs below, so a scope flag it cannot honour is
    # refused here instead of being silently dropped.
    if rolling:
        if redis:
            output.display_error(
                "--redis cannot be combined with --rolling (the rolling swap only replaces web containers; "
                "bounce redis in its own run: fmx restart <bench> --redis --no-web --no-workers)"
            )
            raise typer.Exit(code=2)
        if nginx:
            output.display_error(
                "--nginx cannot be combined with --rolling (the rolling swap only replaces web containers; "
                "restart nginx in its own run: fmx restart <bench> --nginx --no-web --no-workers)"
            )
            raise typer.Exit(code=2)
        if not web:
            output.display_error(
                "--no-web cannot be combined with --rolling (--rolling restarts the web tier; --no-web would leave nothing for it to do)"
            )
            raise typer.Exit(code=2)

    # Nothing selected is a usage error, not a successful no-op: an empty selection would
    # otherwise silently skip the server health check and exit 0. --service replaces the group
    # flags, so it is exempt.
    if not service and not (web or workers or redis or nginx):
        output.display_error(
            "--no-web with --no-workers leaves nothing to restart: add --redis or --nginx, "
            "or name a service with --service"
        )
        raise typer.Exit(code=2)

    # Targeted restarts are surgical and force means kill-fast: both imply no drain.
    if force or service:
        drain = False

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]

    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    from frappe_manager.site_manager.modules.deploy_progress import unfinished_switch_warning

    warning = unfinished_switch_warning(bench.name, bench.bench_config.deployments)
    if warning:
        output.warning(warning)
    # Parked: jobs must stay suspended after this restart too, same as before it -- a restart is
    # not one of the three ways out (finish/go back/dismiss), so it must not undo the parking.
    parked = getattr(bench.bench_config.deployments, "in_progress", None) is not None

    from frappe_manager.site_manager.modules.deploy_orchestrator import (
        DeployError,
        DeployOrchestrator,
    )
    from frappe_manager.site_manager.modules.worker_drain import rq_suspended

    orchestrator = DeployOrchestrator(bench, output_handler=output)

    # `fm restart` bounces what is RUNNING; starting a bench is `fm start`, which also reconciles
    # the bench nginx conf and the global proxy entry that a bounce deliberately leaves alone.
    # `systemctl try-restart` answers this the same way: something deliberately stopped is not
    # resurrected by a restart.
    if not bench.running:
        output.display_error(
            f"Bench '{benchname}' is not fully running, and restart only bounces what is: "
            f"use 'fmx start {benchname}'."
        )
        raise typer.Exit(code=1)

    def _restart_workers(recreate: bool) -> None:
        if not drain:
            kill_timeout = (bench.bench_config.workers or WorkersConfig()).kill_timeout
            output.warning(
                f"Restarting workers WITHOUT draining: in-flight jobs are interrupted "
                f"(SIGINT, force-stop after {kill_timeout}s)"
            )
        bench.restart_workers_containers_services(recreate=recreate, force=force)

    if service:
        bench_services = set(bench.compose_file_manager.get_services_list())
        try:
            worker_services = (
                set(bench.workers.compose_file_manager.get_services_list())
                if bench.workers.compose_file_manager.exists()
                else set()
            )
        except Exception:
            worker_services = set()
        unknown = [s for s in service if s not in bench_services | worker_services]
        if unknown:
            output.display_error(
                f"Unknown service(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(bench_services | worker_services))}"
            )
            raise typer.Exit(code=1)

        # Code services restart via supervisor (matching the group behavior); infra services
        # (nginx, redis, ...) have no supervisor programs. --recreate's contract is replacing the
        # container -- a changed compose definition, image, or env only lands on a new one -- and
        # that applies to every named service alike, not just the code ones: it goes around the
        # supervisor entirely and force-recreates that one container via compose up, the same call
        # shape the grouped paths use (`Bench.restart_web_containers_services`,
        # `BenchWorkers.restart_workers_containers_services`), just scoped to the single named
        # service instead of the whole web/worker tier.
        supervised = {"frappe", "socketio", "schedule"}
        with spinner(output, f"Restarting {len(service)} service(s)"):
            for svc in service:
                output.change_head(f"Restarting service - {svc}")
                if svc in worker_services:
                    if recreate:
                        bench.workers.docker_client.compose.up(
                            services=[svc], detach=True, pull="never", force_recreate=True
                        )
                    else:
                        bench.restart_supervisor_service(
                            svc, docker_client_obj=bench.workers.docker_client, force=force
                        )
                elif recreate:
                    bench.docker_client.compose.up(services=[svc], detach=True, pull="never", force_recreate=True)
                elif svc in supervised:
                    bench.restart_supervisor_service(svc, force=force)
                else:
                    bench.docker_ops.restart_services([svc], force=force)
                output.effect(f"Restarted {svc}")

            # Same trap as the grouped path (`Bench.restart_web_containers_services`): nginx
            # caches its upstream addresses at config parse, so recreating the containers they
            # name leaves it proxying to addresses nothing answers on. Only when a CONTAINER
            # moved, and never when nginx was restarted in the same run anyway.
            moved_upstreams = recreate and {"frappe", "socketio"} & set(service)
            if moved_upstreams and "nginx" not in service:
                output.change_head("Restarting nginx to pick up the new container addresses")
                bench.restart_nginx_service(force=force)

            # Parked: the maintenance page is deliberate and answers 503, not 200/404/401 -- skip the probe.
            if {"frappe", "nginx"} & set(service) and not parked:
                try:
                    bench.orchestrator.verify_site_serving()
                except Exception as e:
                    output.display_error(f"Restart completed but the site is not being served: {e}")
                    raise typer.Exit(1) from e
                if bench.bench_config.sites:
                    bench.orchestrator.confirm_proxy_serving()
        if output.wants_structured_data:
            targets = list(service)
            if moved_upstreams and "nginx" not in service:
                targets.append("nginx")
            output.print_data({**_deployed_image_result(bench), "services": _service_states(bench, targets)})
        return

    if rolling:
        from frappe_manager.site_manager.bench_config import BenchRuntime

        if bench.bench_config.runtime != BenchRuntime.image:
            output.display_error(
                "--rolling needs an image bench (mount benches restart web via supervisor, which is already fast)"
            )
            raise typer.Exit(code=1)
        # `rq_suspended` owns the resume, signals included: `rq:suspended` is a redis key that
        # outlives this process, so a leaked one leaves workers alive and consuming nothing.
        suspend = (
            rq_suspended(orchestrator, output, action="restart")
            if (workers and drain)
            else nullcontext()
        )
        with suspend:
            try:
                orchestrator.rolling_restart()
            except DeployError as e:
                output.display_error(str(e))
                raise typer.Exit(1) from e
            if workers:
                with spinner(output, f"Restarting workers for {benchname}"):
                    _restart_workers(recreate=False)
        if output.wants_structured_data:
            targets = _present_services(bench, ["frappe", "nginx"])
            if workers:
                targets += _restart_targets(
                    bench, web=False, workers=True, redis=False, nginx=False, use_container_restart=False
                )
            output.print_data({**_deployed_image_result(bench), "services": _service_states(bench, targets)})
        return

    with spinner(output, f"Restarting {benchname}"):
        # Gate first: on drain timeout the restart aborts before ANY leg
        # (web included) is touched.
        suspend = (
            rq_suspended(orchestrator, output, action="restart")
            if (workers and drain)
            else nullcontext()
        )
        with suspend:
            if web:
                bench.restart_web_containers_services(force=force, recreate=recreate)

            # Inside the drained window, before the workers come back: a redis
            # bounce after resume_workers() kills the jobs the just-resumed
            # workers picked up, voiding the guarantee the drain paid for.
            if redis:
                bench.restart_redis_services_containers()

            if workers:
                _restart_workers(recreate=recreate)

        if nginx:
            bench.restart_nginx_service(force=force)

        # A restart that leaves the site dead must not exit 0. Both halves are needed for that to
        # be true: the first asks the app, the second asks the proxy that actually serves it, and
        # only the second can see an nginx that is down or holding its upstreams' old addresses.
        # Parked: the maintenance page is deliberate and answers 503, not 200/404/401 -- skip the probe.
        if (web or nginx) and not parked:
            try:
                bench.orchestrator.verify_site_serving(check_bench_server=web)
            except Exception as e:
                output.display_error(f"Restart completed but the site is not being served: {e}")
                raise typer.Exit(1) from e
            if bench.bench_config.sites:
                bench.orchestrator.confirm_proxy_serving()

        if output.wants_structured_data:
            targets = _restart_targets(
                bench, web=web, workers=workers, redis=redis, nginx=nginx, use_container_restart=recreate
            )
            output.print_data({**_deployed_image_result(bench), "services": _service_states(bench, targets)})
