import contextlib
from typing import Annotated, cast

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchSiteAllArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import AppConfig, BenchRuntime, WorkersConfig
from frappe_manager.site_manager.exceptions import BenchNotRunning
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.modules.worker_drain import rq_suspended
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME, apps_list_validation_callback
from frappe_manager.utils.process_lock import bench_lock

# Rich help panel for the drain flag, matching `fm restart`'s naming for the same concern.
_PANEL_CARE = "Care (what happens to in-flight work)"


@example(
    "Fetch an app's code onto the bench",
    "{benchname} erpnext:version-15",
    detail="Records the app on the bench and installs it into nothing; any site created afterwards picks it up. Install it into an existing site with 'fmx apps add {benchname}/SITE ...' or 'fmx apps add {benchname}/all ...'.",
    benchname="mybench",
)
@example(
    "Install into one site",
    "{benchname}/SITE erpnext:version-15",
    detail="Fetches the code, installs it into SITE, then runs bench migrate and restarts.",
    benchname="mybench",
)
@example(
    "Install into every site the bench serves",
    "{benchname}/all hrms:version-15",
    detail="A site that fails to install or migrate is reported and the rest still run; the command exits non-zero if any site failed.",
    benchname="mybench",
)
@example(
    "Install without draining in-flight RQ jobs",
    "{benchname}/all erpnext:version-15 --no-drain",
    detail="Interrupted jobs land in the failed-jobs registry (SIGUSR1, force-stop after [workers].kill_timeout).",
    benchname="mybench",
)
@bench_lock(param="address", operation="apps add")
def add_apps(
    ctx: typer.Context,
    address: BenchSiteAllArgument = None,
    apps: Annotated[
        list[str],
        typer.Argument(
            metavar="APP:REF...",
            help="Apps to fetch and install (repeatable; appname:ref or org/repo:ref, or org/repo:ref#subdir for a monorepo app). Replaced code is stashed, never deleted.",
            callback=apps_list_validation_callback,
            show_default=False,
        ),
    ] = ...,
    github_token: Annotated[
        str | None,
        typer.Option(
            "--github-token",
            help="GitHub token for a private app repository. Used for this run only; fmx does not store it.",
            show_default=False,
        ),
    ] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Suspend RQ workers and wait for in-flight jobs before migrating; --no-drain interrupts them instead.",
            show_default=True,
            rich_help_panel=_PANEL_CARE,
        ),
    ] = True,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    r"""
    Fetch app code onto a bench and install it into its site(s).

    Fetching an app's code and installing it into a site's database are different things. A plain fmx apps add BENCH fetches the code and adds the app to the bench's sites/apps.txt, so any site created afterwards gets it, and installs it into nothing. It does not write an \[\[apps]] entry in bench_config.toml -- that is a bake config's job, which is why fmx apps list reports such an app as present on disk but not recorded. fmx apps add BENCH/SITE installs and migrates that one site, and fmx apps add BENCH/all does every site the bench serves, reporting failures per site and exiting non-zero without stopping at the first.

    An image-runtime bench ships app changes by baking a standalone image with the apps: fmx bake --apps APP:REF --app-image REPO:TAG, then fmx switch.
    """

    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    check_bench_migration_required(address)

    # The site half of the address. `all` stays the literal reserved word: the body expands it
    # against `bench_config.site_names`, the only place that knows what "all" means right now.
    apps_site = ctx.obj.get("site") if ctx.obj else None

    bench = Bench.get_object(address, services_manager, output_handler=output)

    if bench.bench_config.runtime == BenchRuntime.image:
        output.display_error(
            f"{bench.name} is image runtime; apps ship by baking them into a standalone image -- "
            f"'fmx bake --apps APP:REF --app-image REPO:TAG', then 'fmx switch {bench.name} <image>'.",
        )
        raise typer.Exit(1)

    if not bench.running:
        raise BenchNotRunning(bench_name=bench.name)

    apps_overrides = cast("list[AppConfig]", apps)

    targets: list[str] = []
    if apps_site == RESERVED_BENCH_NAME:
        targets = list(bench.bench_config.site_names)
    elif apps_site:
        targets = [apps_site]

    orchestrator = DeployOrchestrator(bench, output_handler=output)

    if not drain:
        kill_timeout = (bench.bench_config.workers or WorkersConfig()).kill_timeout
        output.warning(
            f"Installing apps WITHOUT draining: in-flight jobs are interrupted "
            f"(SIGUSR1, force-stop after {kill_timeout}s)"
        )

    # In memory for this run only: `github_token` is in NOT_WRITTEN_TO_DISK, so nothing here can
    # persist it back into bench_config.toml. It used to be read from that file, which is exactly
    # why the file held a credential in the first place.
    if github_token:
        bench.bench_config.github_token = github_token

    # B158: `graft_apps` always clones into a fresh temp dir (it never reuses an on-disk
    # checkout), so every override here gets cloned -- an unreachable or private repo must
    # refuse before anything is replaced: no stash, no app removed, no container touched.
    with spinner(output, f"Validating {len(apps_overrides)} app repositories"):
        validation_result = AppConfig.validate_repos_batch(apps_overrides, bench.bench_config.github_token)
    for result in validation_result.results:
        if result.success:
            output.info(result.display_message, emoji_code=":white_check_mark:")
        else:
            output.display_error(result.display_message, emoji_code=":cross_mark:")
    if not validation_result.all_valid:
        output.display_error(
            f"\n⚠️  {validation_result.failure_count}/{len(apps_overrides)} repositories failed validation",
        )
        output.display_error("Please check the repository names, branches, and authentication")
        raise typer.Exit(1)

    # `rq_suspended` owns the resume, including when a signal ends the run: `rq:suspended` is a
    # redis key that outlives this process, so a leaked one leaves workers alive and consuming
    # nothing. `nullcontext` for --no-drain, so the body below has one shape.
    suspend = rq_suspended(orchestrator, output, action="app install") if drain else contextlib.nullcontext()
    with suspend, spinner(output, f"Adding apps to {bench.name}"):
        added, apps_stash = bench.app_manager.graft_apps(apps_overrides, stash=True, use_run=False)
        if apps_stash:
            output.warning(f"Replaced app code moved to {apps_stash} -- review and delete it.")

        migrated: list[str] = []
        failed: list[str] = []
        for site in targets:
            try:
                for app_name in added:
                    output.change_head(f"Installing {app_name} into {site}")
                    bench.app_manager.install_app_to_site(app_name, site_name=site)
                output.change_head(f"Running bench migrate on {site}")
                migrate_cmd = " ".join(bench.app_manager.bench_cli_cmd + ["--site", site, "migrate"])
                bench.app_manager._container_run(migrate_cmd)
            except KeyboardInterrupt:
                # Ctrl-C (and a scoped SIGTERM/SIGHUP inside `rq_suspended`, which converts to
                # this -- a `BaseException`, not caught by the `except Exception` below) must
                # still get the web/worker restart the success path below runs: otherwise sites
                # already migrated keep serving old code over new app files and a new schema.
                # `rq_suspended` lifts its own pause on the way out (B2) regardless; this only
                # owns the restart and the report, then re-raises so the exit stays an interrupt.
                not_done = [s for s in targets if s not in migrated]
                output.change_head("Restarting services to load grafted apps")
                bench.restart_web_containers_services(use_container_restart=False)
                bench.restart_workers_containers_services(use_container_restart=False)
                done = f"migrated {', '.join(migrated)}" if migrated else "no site migrated"
                rest = not_done[0] if len(not_done) == 1 else "SITE"
                output.warning(
                    f"Interrupted: {done}; not migrated {', '.join(not_done)}\n"
                    "  Web and workers were restarted onto the new code\n"
                    f"  Finish it: fmx apps add {bench.name}/{rest} ... (safe to re-run)"
                )
                raise
            except Exception as e:
                # Report and continue, like `fm ssl renew all`: stopping here would leave the
                # sites already migrated on the new code and the rest on the old, with no
                # record of which is which.
                output.warning(f"{site}: {e}")
                failed.append(site)
            else:
                migrated.append(site)

        # Bare-BENCH fetches code only, installs it into nothing: nothing new is running, so
        # nothing needs a restart. A restart here used to be unconditional.
        if targets:
            output.change_head("Restarting services to load grafted apps")
            bench.restart_web_containers_services(use_container_restart=False)
            bench.restart_workers_containers_services(use_container_restart=False)

    added_set = set(added)
    app_rows = [{"name": a.name, "ref": a.ref} for a in apps_overrides if a.name in added_set]

    if targets:
        rows: list[dict] | dict = [
            {
                "bench": bench.name,
                "site": site,
                "apps": app_rows,
                "installed": site not in failed,
            }
            for site in targets
        ]
    else:
        rows = {
            "bench": bench.name,
            "site": None,
            "apps": [{"name": a.name, "ref": a.ref} for a in apps_overrides],
        }

    if output.wants_structured_data:
        output.print_data(rows)

    if failed:
        output.display_error(
            f"Apps grafted, but these sites failed: {', '.join(failed)} (see the errors above). "
            f"Retry with 'fmx apps add {bench.name}/<site> ...' once fixed."
        )
        raise typer.Exit(1)

    if targets:
        output.effect(f"Grafted apps applied to {', '.join(targets)}: {', '.join(a.name for a in apps_overrides)}")
    else:
        output.print(
            f"Grafted app code into the bench: {', '.join(a.name for a in apps_overrides)}. "
            f"Install it with 'fmx apps add {bench.name}/all ...' or name one site."
        )
