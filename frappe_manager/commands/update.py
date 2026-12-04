import json
import os
import tempfile
import time
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Annotated

import typer
from typer._click.core import ParameterSource
from typer_examples import example

from frappe_manager import EnableDisableOptionsEnum
from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchSiteArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.commands.update_plan import UpdatePlan, plan_update, report_plan
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import (
    AppConfig,
    FMBenchEnvType,
    RestartPolicyEnum,
    SiteConfig,
    WorkersConfig,
    read_default_site,
)
from frappe_manager.site_manager.exceptions import BenchException
from frappe_manager.site_manager.modules import db_tls
from frappe_manager.site_manager.modules.compose_shape import redis_queue_depth
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
from frappe_manager.site_manager.modules.worker_drain import frappe_maintenance_mode, rq_suspended
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock
from frappe_manager.utils.site import host_bench_dir

# Rich help panels for `fm update --help`, titled by the segment of the `BENCH/SITE` address each
# flag acts on. Same rule as `fm create`: scope is where the value LANDS, not how the help reads.
#
# Rich renders panels in order of first appearance in the signature, so the bench-scoped parameters
# are all declared before the first site-scoped one.
_PANEL_BENCH = "Bench Options"
_PANEL_MOUNT = "Bench Options: Workspace (mount runtime only)"
_PANEL_REDIS = "Bench Options: External Redis (every site)"
_PANEL_RECONFIGURE = "Bench Options: Reconfigure (moved here from fmx start)"
_PANEL_SITE = "Site Options (BENCH alone means its primary site)"


@example(
    "Switch to the production environment",
    "{benchname} -e prod",
    benchname="mybench",
)
@example(
    "Turn on developer mode",
    "{benchname} --developer-mode enable",
    benchname="mybench",
)
@example(
    "Bump the Python version",
    "{benchname} --python 3.11",
    benchname="mybench",
)
@example(
    "Raise the upload size limit",
    "{benchname} --upload-limit 500M",
    detail="Sets the bench-wide default. A site that has set its own limit keeps it; the command names any it left alone.",
    benchname="mybench",
)
@example(
    "Raise the upload size limit for one site",
    "{benchname}/shop.example.com --upload-limit 500M",
    detail="Only that site's limit changes; the bench default and its other sites are untouched.",
    benchname="mybench",
)
@example(
    "Rebuild a broken venv at the recorded versions",
    "{benchname} --recreate-python-env",
    detail="No version change: recreates the venv on the bench's recorded Python/Node and reinstalls all apps. The repair verb for a corrupted or half-installed env/.",
    benchname="mybench",
)
@example(
    "Pick up worker config changes",
    "{benchname} --reconfigure-workers",
    benchname="mybench",
)
@example(
    "Sync dev packages after an environment change",
    "{benchname} --sync-dev-packages",
    benchname="mybench",
)
@bench_lock(param="address", operation="update")
def update(
    ctx: typer.Context,
    address: BenchSiteArgument = None,
    environment: Annotated[
        FMBenchEnvType | None,
        typer.Option(
            "--environment",
            "-e",
            help="Switch the bench between dev and prod serving (FRAPPE_ENV), recreating the frappe container. Admin tools and developer mode are left as they are; use 'fmx tools enable'/'fmx tools disable' or --developer-mode to change those.",
            show_default=False,
            rich_help_panel=_PANEL_BENCH,
        ),
    ] = None,
    developer_mode: Annotated[
        EnableDisableOptionsEnum | None,
        typer.Option(
            help="Toggle frappe developer mode, so DocType edits write to app files.",
            show_default=False,
            rich_help_panel=_PANEL_MOUNT,
        ),
    ] = None,
    restart_policy: Annotated[
        RestartPolicyEnum | None,
        typer.Option(
            "--restart-policy",
            help="Update Docker restart policy for all bench services.",
            show_default=False,
            rich_help_panel=_PANEL_BENCH,
        ),
    ] = None,
    python_version: Annotated[
        str | None,
        typer.Option(
            "--python",
            metavar="PYVER",
            help="Update the Python version (e.g. '3.11', '>=3.11,<3.14'); recreates the venv and reinstalls apps.",
            show_default=False,
            rich_help_panel=_PANEL_MOUNT,
        ),
    ] = None,
    node_version: Annotated[
        str | None,
        typer.Option(
            "--node",
            metavar="NODEVER",
            help="Update the Node version (e.g. '20', '>=18') and set it as the bench default.",
            show_default=False,
            rich_help_panel=_PANEL_MOUNT,
        ),
    ] = None,
    skip_version_check: Annotated[
        bool,
        typer.Option(
            "--skip-version-check",
            help="Accept a Python/Node version that does not satisfy frappe's requirement.",
            show_default=False,
            rich_help_panel=_PANEL_MOUNT,
        ),
    ] = False,
    recreate_python_env: Annotated[
        bool | None,
        typer.Option(
            "--recreate-python-env/--no-recreate-python-env",
            help="Rebuild the venv. Alongside --python it is the default (the new interpreter needs a fresh venv); --no-recreate-python-env installs the new Python and leaves the existing venv in place. On its own, with no version change, it rebuilds the venv at the recorded Python/Node and reinstalls the apps.",
            show_default=False,
            rich_help_panel=_PANEL_MOUNT,
        ),
    ] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Suspend RQ workers and wait for in-flight jobs before restarting or recreating them, and abort the update if they outlast \\[workers].drain_timeout; --no-drain interrupts them instead.",
            show_default=True,
            rich_help_panel=_PANEL_BENCH,
        ),
    ] = True,
    redis_cache: Annotated[
        str | None,
        typer.Option(
            "--redis-cache",
            metavar="URL",
            help="Point the bench's framework cache at an external redis, e.g. redis://r.example:6379/0. Independent of the queue: the cache can stay on fmx's own container while the queue moves out, or the other way round.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = None,
    redis_queue: Annotated[
        str | None,
        typer.Option(
            "--redis-queue",
            metavar="URL",
            help="Point the bench's queue and realtime at an external redis, e.g. redis://r.example:6379/1. Independent of the cache.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = None,
    no_redis_cache: Annotated[
        bool,
        typer.Option(
            "--no-redis-cache",
            help="Bring the framework cache back to fmx's own per-bench redis container, leaving the queue as it is.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = False,
    no_redis_queue: Annotated[
        bool,
        typer.Option(
            "--no-redis-queue",
            help="Bring the queue and realtime back to fmx's own per-bench redis container, leaving the cache as it is.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = False,
    abandon_queued: Annotated[
        bool,
        typer.Option(
            "--abandon-queued",
            help="Switch the redis queue even though jobs are still pending, leaving them on the old server instead of pausing producers and waiting for the backlog to drain. Those jobs are never run.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = False,
    no_redis: Annotated[
        bool,
        typer.Option(
            "--no-redis",
            help="Bring BOTH sides back to fmx's own per-bench redis containers.",
            show_default=False,
            rich_help_panel=_PANEL_REDIS,
        ),
    ] = False,
    reconfigure_supervisor: Annotated[
        bool,
        typer.Option(
            "--reconfigure-supervisor",
            help="Regenerate the supervisord config, then restart the affected processes after a drain.",
            show_default=False,
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = False,
    reconfigure_common_site_config: Annotated[
        bool,
        typer.Option(
            "--reconfigure-common-site-config",
            help="Rewrite common_site_config.json with fmx's defaults, then restart web.",
            show_default=False,
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = False,
    reconfigure_workers: Annotated[
        bool,
        typer.Option(
            "--reconfigure-workers",
            help="Regenerate the workers compose file from the bench config and recreate the workers, after a drain.",
            show_default=False,
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = False,
    include_default_workers: Annotated[
        bool,
        typer.Option(
            help="Include the default workers when regenerating. Needs --reconfigure-workers.",
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = True,
    include_custom_workers: Annotated[
        bool,
        typer.Option(
            help="Include custom workers when regenerating. Needs --reconfigure-workers.",
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = True,
    sync_dev_packages: Annotated[
        bool,
        typer.Option(
            "--sync-dev-packages",
            help="Install dev packages on a dev bench, remove them on a prod one, then restart web/workers.",
            show_default=False,
            rich_help_panel=_PANEL_RECONFIGURE,
        ),
    ] = False,
    upload_limit: Annotated[
        str | None,
        typer.Option(
            "--upload-limit",
            metavar="SIZE",
            help="Set the maximum file upload size. BENCH/SITE sets that site's own limit; BENCH alone sets the bench default that sites without one inherit.",
            show_default=False,
            rich_help_panel=_PANEL_SITE,
        ),
    ] = None,
    db_ca: Annotated[
        Path | None,
        typer.Option(
            "--db-ca",
            help="Reinstall the external database CA after a rotation: the site PEM, the bench ca-bundle.pem the dumps use, and the recorded path are refreshed together.",
            show_default=False,
            # Same reason as create's --db-ca: click's implicit readable=True would fail with its
            # own wording before db_tls.install_site_ca's PermissionError check ever gets a turn.
            readable=False,
            rich_help_panel=_PANEL_SITE,
        ),
    ] = None,
    default_site: Annotated[
        bool,
        typer.Option(
            "--default-site",
            help="Make the addressed site this bench's default, the one bench commands use when none is named.",
            show_default=False,
            rich_help_panel=_PANEL_SITE,
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Print what would change and exit without touching the bench.",
            show_default=False,
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Apply the plan without asking for confirmation."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Change a bench's runtime, networking and site settings, showing the plan before it applies.

    The settings it owns: environment, developer mode, restart policy, Python and Node version, upload limit, database CA, and the redis endpoints.

    Not bench update: app code ships with fmx bake then fmx switch. Apps are managed with fmx apps add, alias domains with fmx domain, admin tools with fmx tools, APM with fmx telemetry.

    Most options change the whole bench. --db-ca is the one Site Option below, and a plain fmx update BENCH applies it to the bench's primary site; name the site with fmx update BENCH/SITE when the bench serves more than one. --upload-limit follows the same address: fmx update BENCH sets the bench-wide default, which a site that has set its own survives, and fmx update BENCH/SITE sets only that site's limit, naming the sites a bench-wide change left alone.

    The whole update is decided before any of it is applied, so an invalid flag changes nothing and a value that already matches is reported instead of reapplied. The plan is printed and confirmed before anything is touched; --yes skips the question and --dry-run prints the plan and exits without touching the bench. An update with nothing to do never asks. --reconfigure-supervisor, --reconfigure-common-site-config, --reconfigure-workers and --sync-dev-packages rewrite config or the workers compose and bounce only what each one touched; 'fmx start' only starts what is stopped and never rewrites or recreates anything.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    # Pure flag guards, before any bench lookup: both worker-scope flags are read only while the
    # workers compose file is being regenerated, so a request fm cannot act on is refused instead
    # of accepted and dropped.
    worker_scope_flags = [
        f"--{name.replace('_', '-')}"
        for name in ("include_default_workers", "include_custom_workers")
        if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
    ]
    if worker_scope_flags and not reconfigure_workers:
        output.display_error(
            f"{' and '.join(worker_scope_flags)} only apply with --reconfigure-workers, which is what "  # noqa: S608 -- not SQL, the heuristic matches the word "update" in the message
            "regenerates docker-compose.workers.yml; on its own fmx update leaves the worker set exactly "
            "as it is already configured."
        )
        raise typer.Exit(code=2)

    services_manager = ctx.obj["services"]
    check_bench_migration_required(address)

    bench = Bench.get_object(address, services_manager, output_handler=output)
    # Snapshot before planning touches anything: the state `plan_update` compares against, kept
    # so `--json` can report what each setting changed FROM.
    # A COPY: the plan applies onto this same object, so holding the reference made every
    # "before" read back as the value just written.
    config_before = bench.bench_config.model_copy(deep=True)

    # Decide everything first. Every refusal lives in here and nothing in it touches the bench, so
    # an invalid invocation cannot leave half an update applied -- the defect this split fixes.
    orchestrator = DeployOrchestrator(bench, output_handler=output)
    # The site HALF of BENCH/SITE, None when only BENCH was given.
    site_arg = ctx.obj.get("site")
    # `bench.site_name` is the primary, itself derived from `default_site`, so comparing against
    # it would always read as a no-op; the address is what --default-site actually targets.
    default_site_target = (site_arg or bench.site_name) if default_site else None
    plan = plan_update(
        bench,
        output,
        environment=environment,
        developer_mode=developer_mode,
        upload_limit=upload_limit,
        # The site HALF of BENCH/SITE, None when only BENCH was given. Separate from `default_site`
        # below: that one is gated on the --default-site flag, this one scopes --upload-limit and
        # must be known regardless of which other flags were passed.
        upload_limit_site=site_arg,
        restart_policy=restart_policy,
        python_version=python_version,
        node_version=node_version,
        default_site=default_site_target,
        skip_version_check=skip_version_check,
        recreate_python_env=recreate_python_env,
        db_ca=db_ca,
        redis_cache=redis_cache,
        redis_queue=redis_queue,
        no_redis_cache=no_redis_cache,
        no_redis_queue=no_redis_queue,
        no_redis=no_redis,
        abandon_queued=abandon_queued,
        reconfigure_supervisor=reconfigure_supervisor,
        reconfigure_common_site_config=reconfigure_common_site_config,
        reconfigure_workers=reconfigure_workers,
        workers_include_default_workers=include_default_workers,
        workers_include_custom_workers=include_custom_workers,
        sync_dev_packages=sync_dev_packages,
        # Counted from inside the bench container, at PLAN time, so `--dry-run` can say whether a
        # maintenance window is needed before anything is committed to.
        queue_depth=lambda: redis_queue_depth(_current_queue_url(bench), orchestrator.container_command_runner()),
    )

    # Before `report_plan`, not after: printing "database CA reinstall from /nope.pem" and THEN
    # refusing shows the operator a plan containing an action fm has already decided is
    # impossible. An unreadable CA path is a bad command line, so it is answered like one --
    # nothing printed but the refusal, exit 2.
    if plan.db_ca is not None:
        from frappe_manager.site_manager.modules import db_tls

        try:
            db_tls.validate_ca_source(plan.db_ca)
        except (FileNotFoundError, PermissionError, ValueError) as e:
            output.display_error(str(e))
            raise typer.Exit(code=2) from e

    report_plan(
        output,
        plan,
        dry_run=dry_run,
        drain=drain,
        drain_timeout=orchestrator.workers_config.drain_timeout,
    )

    if dry_run:
        if output.wants_structured_data:
            output.print_data(
                {
                    "kind": "plan",
                    "bench": bench.name,
                    "settings": _update_settings_report(
                        plan,
                        config_before,
                        bench,
                        environment=environment,
                        developer_mode=developer_mode,
                        restart_policy=restart_policy,
                        upload_limit=upload_limit,
                        upload_limit_site=site_arg,
                        python_version=python_version,
                        node_version=node_version,
                        default_site_target=default_site_target,
                        db_ca=db_ca,
                        redis_cache=redis_cache,
                        redis_queue=redis_queue,
                        no_redis_cache=no_redis_cache,
                        no_redis_queue=no_redis_queue,
                        no_redis=no_redis,
                    ),
                }
            )
        return

    if plan.is_empty:
        if output.wants_structured_data:
            output.print_data(
                {
                    "bench": bench.name,
                    "settings": _update_settings_report(
                        plan,
                        config_before,
                        bench,
                        environment=environment,
                        developer_mode=developer_mode,
                        restart_policy=restart_policy,
                        upload_limit=upload_limit,
                        upload_limit_site=site_arg,
                        python_version=python_version,
                        node_version=node_version,
                        default_site_target=default_site_target,
                        db_ca=db_ca,
                        redis_cache=redis_cache,
                        redis_queue=redis_queue,
                        no_redis_cache=no_redis_cache,
                        no_redis_queue=no_redis_queue,
                        no_redis=no_redis,
                    ),
                }
            )
        return

    # The other plan-first commands (prune, delete, migrate) all show the plan and wait; this one
    # showed it and applied. It is the most destructive thing fm does to a RUNNING bench short of
    # delete and switch -- it rebuilds env/ and restarts web and workers -- so it asks too. Only
    # when there is something to do: `plan.is_empty` already returned above, so a no-op update
    # never prompts, and --dry-run never reaches here.
    if not yes:
        choice = output.prompt_ask(
            prompt="Apply the update above? (default: no)",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes or -y",
        )
        if choice != "yes":
            output.print("Aborted; the bench is untouched.", emoji_code="")
            raise typer.Exit(1)

    with spinner(output, "Updating bench configuration"):
        apply_update(bench, plan, output, orchestrator=orchestrator, drain=drain)

    if output.wants_structured_data:
        output.print_data(
            {
                "bench": bench.name,
                "settings": _update_settings_report(
                    plan,
                    config_before,
                    bench,
                    environment=environment,
                    developer_mode=developer_mode,
                    restart_policy=restart_policy,
                    upload_limit=upload_limit,
                    upload_limit_site=site_arg,
                    python_version=python_version,
                    node_version=node_version,
                    default_site_target=default_site_target,
                    db_ca=db_ca,
                    redis_cache=redis_cache,
                    redis_queue=redis_queue,
                    no_redis_cache=no_redis_cache,
                    no_redis_queue=no_redis_queue,
                    no_redis=no_redis,
                ),
            }
        )


def _update_settings_report(
    plan: UpdatePlan,
    config_before,
    bench: Bench,
    *,
    environment: FMBenchEnvType | None,
    developer_mode: EnableDisableOptionsEnum | None,
    restart_policy: RestartPolicyEnum | None,
    upload_limit: str | None,
    upload_limit_site: str | None,
    python_version: str | None,
    node_version: str | None,
    default_site_target: str | None,
    db_ca: Path | None,
    redis_cache: str | None,
    redis_queue: str | None,
    no_redis_cache: bool,
    no_redis_queue: bool,
    no_redis: bool,
) -> list[dict]:
    """Every setting this invocation named, changed or not, for `--json`.

    Built from `config_before` (the state `plan_update` compared against) and `plan`'s own
    targets, not from the prose in `plan.changes`/`plan.already`: those are sentences for a
    human, and parsing them back into fields would make the JSON only as reliable as a string
    match. A setting this run was asked about but left untouched is reported with
    ``changed: False`` rather than left out, since an omitted key cannot be told apart from one
    a crash never reached.
    """
    settings: list[dict] = []

    if environment is not None:
        after = plan.environment.value if plan.environment is not None else environment.value
        settings.append(
            {
                "setting": "environment",
                "changed": plan.environment is not None,
                "before": config_before.environment_type.value,
                "after": after,
            }
        )

    if developer_mode is not None:
        wanted = developer_mode == EnableDisableOptionsEnum.enable
        settings.append(
            {
                "setting": "developer_mode",
                "changed": plan.developer_mode is not None,
                "before": bool(config_before.developer_mode),
                "after": wanted,
            }
        )

    if restart_policy is not None:
        after = plan.restart_policy.value if plan.restart_policy is not None else restart_policy.value
        settings.append(
            {
                "setting": "restart_policy",
                "changed": plan.restart_policy is not None,
                "before": config_before.restart_policy.value,
                "after": after,
            }
        )

    if upload_limit is not None:
        normalized = upload_limit.upper()
        before = (
            config_before.effective_upload_limit(upload_limit_site)
            if upload_limit_site
            else config_before.upload_limit
        )
        row = {
            "setting": "upload_limit",
            "scope": upload_limit_site or "bench",
            "changed": plan.upload_limit is not None,
            "before": before,
            "after": normalized,
        }
        if plan.upload_limit is not None and not upload_limit_site:
            kept = config_before.sites_with_own_upload_limit()
            if kept:
                row["kept_own_limit"] = kept
        settings.append(row)

    if python_version:
        settings.append(
            {
                "setting": "python_version",
                "changed": plan.python_version is not None,
                "before": config_before.python_version,
                "after": plan.python_version or python_version,
            }
        )

    if node_version:
        settings.append(
            {
                "setting": "node_version",
                "changed": plan.node_version is not None,
                "before": config_before.node_version,
                "after": plan.node_version or node_version,
            }
        )

    if default_site_target:
        settings.append(
            {
                "setting": "default_site",
                "changed": plan.default_site is not None,
                "before": read_default_site(bench.path),
                "after": plan.default_site or default_site_target,
            }
        )

    if db_ca is not None:
        settings.append(
            {
                "setting": "database_ca",
                "changed": True,
                "before": "present" if plan.db_ca_had_previous else "absent",
                "after": str(db_ca),
            }
        )

    current_redis = config_before.redis
    current_cache = current_redis.cache if current_redis else None
    current_queue = current_redis.queue if current_redis else None

    if redis_cache or no_redis_cache or no_redis:
        after_cache = (plan.redis.cache if plan.redis is not None else None) if plan.redis_change else current_cache
        settings.append(
            {
                "setting": "redis_cache",
                "changed": after_cache != current_cache,
                "before": current_cache,
                "after": after_cache,
            }
        )

    if redis_queue or no_redis_queue or no_redis:
        after_queue = (plan.redis.queue if plan.redis is not None else None) if plan.redis_change else current_queue
        settings.append(
            {
                "setting": "redis_queue",
                "changed": after_queue != current_queue,
                "before": current_queue,
                "after": after_queue,
            }
        )

    return settings


def apply_update(bench: Bench, plan: UpdatePlan, output, *, orchestrator=None, drain: bool = False) -> None:
    """Carry out a built plan. No refusals live here: every check ran during planning.

    Order is load-bearing, twice over.

    The worker drain is a GATE and runs FIRST, before any write: a drain that times out aborts an
    update that has changed literally nothing, which is the same promise `fm apps add` makes
    ("Nothing was changed") and which only became true here once deciding was split from doing.

    Then the config is written and SAVED before any container is touched, so a failure in the
    container half leaves bench_config.toml ahead of the containers rather than behind them --
    fm's own regeneration paths (`republish_site_map`) push config onto containers, so "config
    ahead" self-heals while "containers ahead" silently flips serving later. Compose is rendered
    once, and the accumulated container set is acted on once.

    The two pieces of state this holds outside the process are NESTED rather than unwound by
    hand, and the nesting IS the ordering rule: `frappe_maintenance_mode` outside,
    `rq_suspended` inside, so the workers resume BEFORE maintenance clears. Reversed, producers
    come back to a queue nothing is consuming -- the worst of both states -- and as two
    hand-written cleanups that ordering was a comment someone had to remember.
    """
    if orchestrator is None:
        _apply_plan(bench, plan, output)
        return

    # Before ANY write: the backlog lives on the endpoint the bench is leaving, and
    # `_current_queue_url` reads the recorded config, which the save below replaces.
    maintenance = frappe_maintenance_mode(orchestrator, output) if plan.quiesce_producers else nullcontext()
    with maintenance:
        if plan.quiesce_producers:
            _wait_for_empty_queue(bench, plan, output, orchestrator)

        suspend: AbstractContextManager = nullcontext()
        if plan.touches_workers:
            if drain:
                suspend = rq_suspended(orchestrator, output, action="update")
            else:
                output.warning(
                    f"Restarting workers WITHOUT draining: in-flight jobs are interrupted "
                    f"(SIGUSR1, force-stop after {plan.kill_timeout}s)",
                )

        with suspend:
            _apply_plan(bench, plan, output)


def _apply_plan(bench: Bench, plan: UpdatePlan, output) -> None:
    """The writes themselves, in the order the docstring above fixes."""
    if plan.db_ca is not None:
        _install_db_ca(bench, plan, output)

    if plan.developer_mode is not None:
        bench.bench_config.developer_mode = plan.developer_mode
        output.change_head(f"{'Enabling' if plan.developer_mode else 'Disabling'} frappe developer mode")
        bench.set_common_bench_config({"developer_mode": plan.developer_mode})
        output.print(f"{'Enabled' if plan.developer_mode else 'Disabled'} frappe developer mode")

    if plan.environment is not None:
        bench.bench_config.environment_type = plan.environment

    if plan.restart_policy is not None:
        bench.bench_config.restart_policy = plan.restart_policy

    if plan.python_version is not None:
        bench.bench_config.python_version = plan.python_version

    if plan.node_version is not None:
        bench.bench_config.node_version = plan.node_version

    if plan.redis_change:
        bench.bench_config.redis = plan.redis

    # Saved only when something above actually assigned a field. `update_upload_limit` is
    # deliberately excluded: it saves before writing the confs it renders FROM that saved config,
    # and saving unconditionally here would double-write.
    if plan.writes_bench_config:
        bench.save_bench_config()

    # `common_site_config.json`, not bench_config.toml: this is frappe's own answer for "which site
    # when none is named", and frappe is the one that reads it.
    if plan.default_site is not None:
        output.change_head(f"Making {plan.default_site} the bench's default site")
        bench.set_common_bench_config({"default_site": plan.default_site})
        output.effect(f"Default site is now {plan.default_site}")

    # `_apply_upload_limit` owns its own save plus the three writes that actually enforce the limit
    # (proxy vhost.d, the bench custom conf, site_config), and reloads nginx once if anything
    # changed -- scoped to the bench default or to `plan.upload_limit_site` alone.
    if plan.upload_limit is not None:
        _apply_upload_limit(bench, plan, output)

    try:
        _apply_container_work(bench, plan, output)
    except Exception:
        # The config is already saved, deliberately (see this function's docstring). Say so:
        # without this the user is left with a failed command and no idea that the recorded
        # settings are the NEW ones, and that a retry is safe and cheap.
        if plan.writes_bench_config or plan.upload_limit is not None:
            output.warning(
                f"{bench.name}'s settings are already recorded in bench_config.toml; only the container "
                f"half failed. Re-run this command, or 'fmx restart {bench.name}', to bring the containers "
                "in line -- fmx renders containers FROM the recorded config, so nothing is lost.",
            )
        raise


def _apply_upload_limit(bench: Bench, plan: UpdatePlan, output) -> None:
    """Write ``--upload-limit``, scoped to the addressed site or the bench default.

    ``Bench.update_upload_limit`` always assigns the BENCH field -- it is also `fm create`'s and
    `fm start`'s only caller, neither of which has a site to scope to -- so a site-scoped request
    cannot go through it without stomping the bench default a site's own value is supposed to
    survive. This writes ``SiteConfig.upload_limit`` directly instead and runs the same
    save/render/reload sequence ``update_upload_limit`` runs, minus the bench-field assignment:
    no site.py change needed, since ``apply_upload_limit``/``ensure_fm_nginx_confs`` already read
    the effective per-site value off the config object rather than taking one as an argument.
    """
    if plan.upload_limit_site is not None:
        site = plan.upload_limit_site
        output.change_head(f"Updating {site}'s upload size limit to {plan.upload_limit}")
        if bench.bench_config.sites is None:
            bench.bench_config.sites = {}
        bench.bench_config.sites.setdefault(site, SiteConfig()).upload_limit = plan.upload_limit
        bench.save_bench_config()
        bench.ensure_fm_nginx_confs()
        bench.apply_upload_limit()
        if bench.services.is_service_running("nginx-proxy"):
            bench.services.nginx_controller.reload()
        output.effect(f"Upload size limit for {site} updated to {plan.upload_limit}")
    else:
        output.change_head(f"Updating upload size limit to {plan.upload_limit}")
        bench.update_upload_limit(plan.upload_limit)


def _wait_for_empty_queue(bench: Bench, plan: UpdatePlan, output, orchestrator) -> None:
    """Wait for the backlog to reach zero. The caller holds `maintenance_mode` around this.

    Pausing producers is the OPPOSITE of the drain gate, and both are needed for different
    reasons. A drain suspends the workers so in-flight jobs finish before containers die; RQ's
    suspend stops workers PICKING UP work, so it deliberately freezes a backlog and could never
    empty one. Emptying means stopping the producers instead and letting the workers eat:
    frappe's `maintenance_mode` makes `is_scheduler_inactive` true, so the scheduler stops
    enqueuing, and the 503 stops the web tier doing it.

    Why bother: queued jobs are the only redis data that cannot be regenerated, and they do not
    move with the endpoint. Copying redis instead would import the old server's worker-registry
    keys (phantom workers, jobs started by processes that no longer exist), and the transports
    that could copy it -- SYNC, MIGRATE, DEBUG -- are exactly what managed providers block.

    Unbounded on purpose. The wait's scale is the QUEUE, not a job, so any timeout default would
    be as arbitrary as the job-sized 300 briefly reused here, and a bound whose only action is
    "revert, try again" tells the operator nothing the plan did not already print before they
    committed to the run. So it waits, reporting the remaining count every poll, and a signal is
    the way out -- `frappe_maintenance_mode` restores producers on the way past.
    """
    config = bench.bench_config.workers or WorkersConfig()
    current_queue = _current_queue_url(bench)
    output.change_head(f"Producers paused, {plan.queued_jobs} job(s) still queued")

    warned_unreadable = False
    while True:
        depth = redis_queue_depth(current_queue, orchestrator.container_command_runner())
        if depth is not None and sum(depth) == 0:
            output.print("Queue is empty; nothing will be left behind by the switch")
            return
        if depth is None and not warned_unreadable:
            # An unreadable queue waits forever and reads exactly like a slow drain. Said ONCE:
            # this loop polls every few seconds and a warning per poll is noise.
            warned_unreadable = True
            output.warning(
                f"Cannot read the queue at {current_queue}, so fmx cannot tell whether it is draining. "
                "This will wait indefinitely; Ctrl-C and check that redis is reachable."
            )
        remaining = sum(depth) if depth else "an unknown number of"
        output.change_head(f"Waiting for the queue to drain, {remaining} job(s) left (Ctrl-C to abort)")
        time.sleep(config.drain_poll)


def _current_queue_url(bench: Bench) -> str:
    """The queue URL the bench is LEAVING -- the one whose backlog matters.

    Read from the saved config, which at this point still describes the old endpoint only if the
    save has not happened yet; `apply_update` saves first, so this reads the NEW value. Hence the
    container prefix fallback is not enough: the probe must dial the OLD server, which is why the
    caller resolves it before the config is written.
    """
    from frappe_manager.utils.helpers import get_bench_connection_config, get_container_name_prefix

    redis = bench.bench_config.redis
    return get_bench_connection_config(
        get_container_name_prefix(bench.name),
        redis.cache if redis else None,
        redis.queue if redis else None,
    )["redis_queue"]


def _apply_container_work(bench: Bench, plan: UpdatePlan, output) -> None:
    """Render compose and act on the accumulated container set, once each."""
    if plan.redis_change:
        # `common_site_config.json` is where every bench process reads its redis from, not the
        # compose environment, so the config save alone changes nothing that runs. Written before
        # the recreate below, which is what makes the processes pick it up.
        output.change_head("Pointing the bench at its new redis")
        redis_keys = {
            key: value
            for key, value in bench.bench_config.get_commmon_site_config_data().items()
            if key.startswith("redis_")
        }
        bench.set_common_bench_config(redis_keys)
        output.print(
            f"Pointed the bench at redis_cache={redis_keys['redis_cache']}, redis_queue={redis_keys['redis_queue']}"
        )

    if plan.regenerate_compose:
        compose_inputs = bench.bench_config.export_to_compose_inputs()
        # FRAPPE_ENV reaches no compose input of its own (`export_to_compose_inputs` omits it), so
        # every caller that renders this file has to re-inject it or the running environment
        # silently reverts to whatever the file already said.
        compose_inputs.setdefault("environment", {}).setdefault("frappe", {})
        compose_inputs["environment"]["frappe"]["FRAPPE_ENV"] = bench.bench_config.environment_type.value
        bench.generate_compose(compose_inputs)

        if plan.recreate_everything:
            if bench.workers.compose_file_manager.compose_path.exists():
                bench.workers.generate_compose()
            if bench.admin_tools.compose_file_manager.compose_path.exists():
                bench.admin_tools.generate_compose()

    if plan.redis_change and plan.redis is not None:
        # `set_service_disabled` puts a suppressed redis service in the `disabled` profile, which
        # stops compose STARTING it -- it does not stop one already running, and a `compose up`
        # silently ignores a service whose profile is inactive.
        #
        # Only the sides that actually moved out, because `[redis]` is per side: a bench with an
        # external queue and a local cache must keep its `redis-cache` container running.
        # Removed by NAME rather than with `down --remove-orphans`, which would take the workers
        # and admin-tools containers too: fm's compose files share one directory, so one project.
        moved_out = [
            service
            for service, url in (("redis-cache", plan.redis.cache), ("redis-queue", plan.redis.queue))
            if url
        ]
        if moved_out:
            output.change_head(f"Removing fmx's own {', '.join(moved_out)}")
            bench.docker_client.compose.rm(services=moved_out, stop=True, force=True)
            remaining = {status.get("Service") for status in bench.docker_client.compose.get_all_services_status()}
            removed = [service for service in moved_out if service not in remaining]
            if removed:
                output.print(f"Removed {', '.join(removed)}")

    if plan.recreate_everything:
        output.change_head("Recreating containers")
        bench.docker_client.compose.up(detach=True, force_recreate=True)
        running = sorted(
            status.get("Service")
            for status in bench.docker_client.compose.get_all_services_status()
            if status.get("State") == "running"
        )
        output.print(f"Recreated {len(running)} container(s): {', '.join(running)}")
        # The workers and admin-tools containers are separate compose projects with their own
        # DockerClient; recreating the bench project alone leaves them running under the OLD
        # restart policy while the rendered compose files claim the new one.
        if bench.workers.compose_file_manager.compose_path.exists():
            bench.workers.docker_client.compose.up(services=[], detach=True, force_recreate=True, pull="never")
        if bench.admin_tools.compose_file_manager.compose_path.exists():
            bench.admin_tools.enable(force_recreate_container=True)
    elif plan.recreate_services:
        # One call for the whole accumulated set. Three separate arms used to each force-recreate
        # on their own, so a multi-flag run destroyed and recreated `frappe` up to three times.
        services = sorted(plan.recreate_services)
        output.change_head(f"Recreating {', '.join(services)}")
        bench.docker_client.compose.up(services=services, detach=True, force_recreate=True)
        running = sorted(
            status.get("Service")
            for status in bench.docker_client.compose.get_all_services_status()
            if status.get("Service") in services and status.get("State") == "running"
        )
        output.print(f"Recreated {len(running)} container(s): {', '.join(running)}")
        # Unlike `recreate_everything` above, this arm never calls `bench.workers.generate_compose()`,
        # so a `compose up` here would read whatever image the workers file was last written
        # with. Re-pin to the bench's record first so this lighter recreate cannot leave the
        # workers on a different image than the frappe container it just recreated.
        if bench.workers.compose_file_manager.compose_path.exists():
            from frappe_manager.site_manager.modules.deploy_orchestrator import pin_workers_to_current_deployment

            pin_workers_to_current_deployment(bench.workers)
            bench.workers.docker_client.compose.up(services=[], detach=True, pull="never", force_recreate=False)

    if plan.reconfigure_supervisor:
        output.change_head("Regenerating supervisord config")
        bench.supervisor.setup_supervisor(bench.path, force=True)
        output.effect("Regenerated supervisord config")

    if plan.reconfigure_common_site_config:
        _apply_common_site_config_reconfigure(bench, output)

    if plan.reconfigure_workers:
        output.change_head("Regenerating the workers compose")
        bench.sync_workers_compose(
            force_recreate=True,
            include_default_workers=plan.workers_include_default_workers,
            include_custom_workers=plan.workers_include_custom_workers,
        )

    if plan.sync_dev_packages:
        output.change_head("Syncing dev packages")
        if bench.bench_config.environment_type == FMBenchEnvType.dev:
            bench.install_dev_packages()
        else:
            bench.remove_dev_packages()

    if plan.run_runtime_setup:
        _setup_runtime(bench, plan, output)
    elif plan.restart_web or plan.restart_workers:
        _apply_pending_restarts(bench, plan, output)


def _apply_pending_restarts(bench: Bench, plan: UpdatePlan, output) -> None:
    """Bounce whichever processes a reconfigure/sync arm asked for, once each -- the lightweight
    counterpart to `_setup_runtime`'s restart tail, for arms that touch no Python/Node env.
    """
    if plan.restart_web:
        output.change_head("Restarting web services (frappe, socketio)")
        bench.restart_web_containers_services(use_container_restart=False)
    if plan.restart_workers:
        output.change_head("Restarting worker services (schedule, workers)")
        bench.restart_workers_containers_services(use_container_restart=False)


def _apply_common_site_config_reconfigure(bench: Bench, output) -> None:
    """Rewrite common_site_config.json with fmx's defaults (redis wiring, container prefix,
    `install_apps`, the web/socketio ports, developer_mode), atomically: a temp file written
    inside the same `sites/` directory, then `os.replace` onto the real path. The old
    `open(path, "w")` truncated a file every running container has open; a crash mid-write left
    that inode corrupt for frappe, socketio, schedule and the workers all at once. B10.
    """
    output.change_head("Rewriting common_site_config.json with fmx's defaults")
    common_bench_config_path = host_bench_dir(bench.path) / "sites" / "common_site_config.json"
    if not common_bench_config_path.exists():
        raise BenchException(bench.name, message="common_site_config.json not found.")
    current = json.loads(common_bench_config_path.read_text())
    current.update(bench.bench_config.get_commmon_site_config_data())
    fd, tmp_path_str = tempfile.mkstemp(dir=common_bench_config_path.parent, prefix=".common_site_config.json.")
    tmp_path = Path(tmp_path_str)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(current, fh)
        tmp_path.replace(common_bench_config_path)
    except BaseException:
        tmp_path.unlink()
        raise
    output.effect("Rewrote common_site_config.json")



def _install_db_ca(bench: Bench, plan: UpdatePlan, output) -> None:
    """Reinstall the external database CA: site PEM, bench ca-bundle, and the recorded path."""
    assert plan.db_ca is not None
    output.change_head("Refreshing the external database CA")
    try:
        # install_site_ca performs the first two writes together on purpose: config/tls/<site>/db-ca.pem
        # for the site AND config/tls/ca-bundle.pem for the worker and schedule containers, which take
        # dumps fm never wraps. Refreshing only the per-site file is the trap this flag exists to
        # prevent: the site connects again while the bundle still carries the expired certificate, so
        # dumps and restores stay broken until someone notices.
        container_ca_path = db_tls.install_site_ca(bench.path, bench.site_name, plan.db_ca)
    except (OSError, ValueError) as error:
        output.display_error(str(error))
        raise typer.Exit(1) from error

    database_config = bench.bench_config.get_database_config()
    assert database_config is not None
    # Absolute, but deliberately not resolved: a rotation is usually driven through a stable symlink
    # (certbot's live/ layout is the idiom), and following it would record the versioned file instead.
    database_config.ca = str(plan.db_ca.absolute())
    output.effect(f"Installed CA at {container_ca_path} and rebuilt the bench ca-bundle.pem")
    # No restart notice: config/ is bind-mounted as a directory into frappe, socketio, schedule and
    # the workers, and the copy rewrites the same file in place, so running containers already see it.
    if plan.db_ca_had_previous:
        output.info("Running containers read the new CA on their next database connection; no restart needed.")
    else:
        output.warning(
            f"{bench.site_name} was configured without database TLS: sites/{bench.site_name}/site_config.json "
            "carries no db_ssl_ca, so Frappe keeps connecting WITHOUT TLS -- this CA only serves the "
            "dumps fmx takes (my.cnf and ca-bundle.pem). Add db_ssl_ca to that site config to turn "
            "TLS on for the site itself.",
        )


def _setup_runtime(bench: Bench, plan: UpdatePlan, output) -> None:
    """Rebuild the Python/Node environment and bring the processes back on it.

    Only reached when a version actually CHANGED: an identical `--python`/`--node` request is a
    no-op in the plan, because this path costs ~2 minutes and interrupts in-flight jobs to arrive
    where the bench already was.
    """
    output.change_head("Setting up new runtime environment")
    venv_recreated = bench.app_manager.setup_python_and_node_environments(
        use_run=True, recreate_python_env=plan.recreate_python_env
    )
    output.effect("Runtime versions updated")

    if venv_recreated:
        # `recreate_venv` left the pre-repair venv as env.bak and this is the only place that can
        # close that transaction: a venv with no apps in it is worse than whatever the operator
        # asked to repair, so anything that fails between here and the last install puts the old
        # environment back rather than leaving the bench on an empty one.
        try:
            apps_txt_path = host_bench_dir(bench.path) / "sites" / "apps.txt"
            if apps_txt_path.exists():
                installed_apps = [line.strip() for line in apps_txt_path.read_text().splitlines() if line.strip()]
                apps_list = [
                    AppConfig.from_dict({"app": name, "branch": None}, github_token=bench.bench_config.github_token)
                    for name in installed_apps
                ]
                output.change_head("Reinstalling apps into new virtual environment")
                output.info(f"Found {len(apps_list)} installed apps: {', '.join([a.name for a in apps_list])}")
                bench.app_manager.install_apps(
                    apps_list=apps_list,
                    github_token=bench.bench_config.github_token,
                    use_uv=bench.bench_config.use_uv,
                    skip_clone=True,
                    use_run=True,
                )
                output.effect("All apps reinstalled")
            else:
                output.warning("No apps.txt found, skipping app reinstallation")
        except BaseException:
            # `BaseException`, not `Exception`: Ctrl-C (`KeyboardInterrupt`) and a scoped SIGTERM/
            # SIGHUP handler's converted signal (see `rq_suspended`/`frappe_maintenance_mode`,
            # which install one around this call whenever the plan touches workers) must restore
            # exactly like a real failure does -- an operator who hits Ctrl-C mid-reinstall gets
            # the same half-built venv a crash would leave, and deserves the same recovery.
            output.warning("Environment rebuild failed; restoring the previous environment")
            bench.app_manager.restore_venv_backup(use_run=True)
            # `_apply_plan` already saved `bench_config.toml` with the NEW python/node version
            # before any container was touched (see its docstring). That is fine when the
            # container half merely failed to apply the recorded config -- a re-run finishes the
            # job. Here the venv itself just went back to the OLD one, so leaving the config
            # naming the NEW version would not self-heal: a parameterless re-run would see nothing
            # to do and leave the bench on an env built for a version its own config no longer
            # requests a rebuild for. Revert the fields this plan changed back to what planning
            # captured as `previous_python_version`/`previous_node_version`, and save again.
            reverted = False
            if plan.python_version is not None:
                bench.bench_config.python_version = plan.previous_python_version
                reverted = True
            if plan.node_version is not None:
                bench.bench_config.node_version = plan.previous_node_version
                reverted = True
            if reverted:
                bench.save_bench_config()
            raise

    if plan.restart_web:
        output.change_head("Restarting web services (frappe, socketio)")
        bench.restart_web_containers_services(use_container_restart=False)

    if plan.restart_workers:
        output.change_head("Restarting worker services (schedule, workers)")
        bench.restart_workers_containers_services(use_container_restart=False)
