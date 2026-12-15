"""What `fm update` will do, decided before anything is done.

`fm update` is the one command that mutates a live bench along many independent axes at once,
and it used to decide and act in the same pass: a long `if flag:` table where each arm wrote
config, re-rendered compose and force-recreated containers on the spot. Three defects came
straight out of that shape, and all three are structural rather than careless:

* **A refused update changed things.** Validation that lives inside a worker fires mid-table.
  `fm update BENCH -e prod --upload-limit BOGUS` exited 1 having already recreated the frappe
  container as prod, while `bench_config.toml` still said dev and `fm info` still reported dev
  -- and `republish_site_map` re-injects FRAPPE_ENV from that file, so an unrelated later
  command would silently flip serving back. Three checks had already been hoisted by hand, each
  after its own incident, each with a comment explaining the same scar.
* **A no-op did work.** `-e prod` on a bench already in prod recreated the web container every
  time, because only `--restart-policy` had an equality check.
* **One run restarted the same container repeatedly.** Three arms each called
  `compose.up(force_recreate=True)`; a four-flag invocation destroyed and recreated the frappe
  container three times, measured from the docker event stream.

So planning is separated from applying, and the split is the fix: **planning may refuse and
touches nothing; applying takes a built plan and has no refusal path.** "A refused `fm update`
must change nothing" stops being a comment to remember and becomes a property of the shape --
there is nothing to undo, because nothing has run. Container work is accumulated into a SET and
performed once. An empty plan is reported and does nothing at all.

Same plan/execute seam `utils/prune.py` already uses (`plan_session_prune` ->
`execute_session_prune`), which is also what makes `--dry-run` honest here rather than a second
code path that can drift from the real one.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import typer
from pydantic import ValidationError

from frappe_manager import EnableDisableOptionsEnum
from frappe_manager.output_manager import blocks
from frappe_manager.output_manager.plan import Hint, Plan
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    FMBenchEnvType,
    RedisConfig,
    RestartPolicyEnum,
    WorkersConfig,
    extract_node_version_requirement,
    extract_python_version_requirement,
    parse_node_version_for_runtime,
    parse_python_version_for_runtime,
    read_default_site,
    requests_immutable_runtime_inputs,
    validate_node_version_compatibility,
    validate_python_version_compatibility,
)
from frappe_manager.site_manager.exceptions import BenchNotRunning
from frappe_manager.site_manager.modules.compose_shape import unsupported_redis_scheme
from frappe_manager.site_manager.site import UPLOAD_LIMIT_RE, Bench
from frappe_manager.utils.site import host_bench_dir

# Named rather than derived so the plan can be reported without a docker call.
_ALL_BENCH_SERVICES = "all bench services"


def is_immutable_update_request(
    python_version: str | None,
    node_version: str | None,
    developer_mode: EnableDisableOptionsEnum | None = None,
) -> bool:
    """True when an update requests changes that are immutable in image runtime.

    Thin adapter over ``requests_immutable_runtime_inputs``, which holds the rule beside the
    schema so ``fm create`` enforces the same one. This maps update's tri-state
    ``--developer-mode`` onto the predicate's boolean. Apps no longer reach this command -- they
    moved to ``fm apps add``, which answers the same image-runtime redirect on its own -- so this
    adapter, unlike the shared predicate, carries no ``apps`` parameter.
    """
    return requests_immutable_runtime_inputs(
        python_version=python_version,
        node_version=node_version,
        developer_mode_enable=developer_mode == EnableDisableOptionsEnum.enable,
    )



@dataclass
class UpdatePlan:
    """One `fm update` invocation's decided work.

    Built by `plan_update`, which validates and may refuse. Consumed by `apply_update`, which
    cannot refuse: by the time a plan exists, every check has passed.

    Targets are `None` when that axis is not changing -- either because the flag was not passed,
    or because the requested value already equals the recorded one. That second case is the whole
    point of planning: it is how a no-op stays a no-op instead of recreating a container to arrive
    where it already is.
    """

    bench_name: str

    db_ca: Path | None = None
    db_ca_had_previous: bool = False
    developer_mode: bool | None = None
    environment: FMBenchEnvType | None = None
    restart_policy: RestartPolicyEnum | None = None
    upload_limit: str | None = None
    # The named half of `BENCH/SITE` when `--upload-limit` is site-scoped; None means the target
    # is the bench default. `upload_limit` alone cannot say which, since both scopes end up as
    # the same normalized string.
    upload_limit_site: str | None = None
    python_version: str | None = None
    node_version: str | None = None
    # The recorded value BEFORE this plan's change, captured at planning time -- the only place
    # that still has it, since `_apply_plan` overwrites `bench_config.python_version`/`node_version`
    # in place before the container work that can fail or be interrupted. An interrupted reinstall
    # restores `env.bak`, so the config must go back to naming this version too, or it would claim
    # a Python/Node the restored venv was never built on.
    previous_python_version: str | None = None
    previous_node_version: str | None = None
    recreate_python_env: bool = True
    # `redis` carries None both for "not changing" and for "revert to the fm-managed
    # containers", so the intent needs its own flag. Everything else on this list can say
    # "unchanged" with None because None is not a legal value for it.
    redis: RedisConfig | None = None
    redis_change: bool = False
    # Pending work on the redis the bench is leaving. Producers must be paused and the backlog
    # drained before the switch, because queued jobs do NOT move with the endpoint.
    quiesce_producers: bool = False
    queued_jobs: int = 0

    regenerate_compose: bool = False
    recreate_services: set[str] = field(default_factory=set)
    recreate_everything: bool = False
    run_runtime_setup: bool = False
    restart_web: bool = False
    restart_workers: bool = False
    kill_timeout: int = 0
    # The four `fmx start` rewrite flags, moved here (Decided: `fmx start` only starts).
    reconfigure_supervisor: bool = False
    reconfigure_common_site_config: bool = False
    reconfigure_workers: bool = False
    workers_include_default_workers: bool = True
    workers_include_custom_workers: bool = True
    sync_dev_packages: bool = False
    # The site this bench answers with when a bench command names none. Carried as the site NAME
    # rather than a bool so apply writes what planning decided, not what it re-derives.
    default_site: str | None = None

    changes: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def writes_bench_config(self) -> bool:
        """Whether `apply_update` must save bench_config.toml itself.

        `--upload-limit` is excluded because it owns its own save at the point its other writes
        need it; counting it here would produce a second, redundant write of the same file.
        """
        # `redis_change` is tested, not `redis`: clearing `[redis]` sets the target to None, which
        # an `is not None` scan reads as "not changing" and would silently skip the save, leaving
        # the recreated containers on a config the file no longer describes.
        return self.redis_change or any(
            value is not None
            for value in (
                self.db_ca,
                self.developer_mode,
                self.environment,
                self.restart_policy,
                self.python_version,
                self.node_version,
            )
        )

    @property
    def is_empty(self) -> bool:
        """True when there is nothing to change.

        Deliberately ignores `already`: those are the axes a flag asked for and found already
        satisfied, which is precisely the case that must do nothing.
        """
        return not self.changes

    @property
    def touches_workers(self) -> bool:
        """Whether applying this plan interrupts RQ workers.

        Three paths count. The runtime restart cycles them through supervisor, a restart-policy
        change recreates the whole workers project, and `--reconfigure-workers` regenerates and
        recreates the workers compose directly -- the most violent of the three, since a
        recreated container never gets the SIGINT courtesy at all, and the one that used to kill
        in-flight jobs with no warning whatsoever.
        """
        return self.restart_workers or self.recreate_everything or self.reconfigure_workers

    @property
    def container_work(self) -> str | None:
        """One line naming every container this plan will touch, or None for none.

        Built from the accumulated set rather than per-arm, which is what keeps a multi-flag run
        from recreating the same container once per flag.
        """
        if self.recreate_everything:
            return f"recreate {_ALL_BENCH_SERVICES}, workers and admin tools"
        parts = []
        if self.recreate_services:
            parts.append(f"recreate {', '.join(sorted(self.recreate_services))}")
        if self.reconfigure_supervisor:
            parts.append("restart the supervisor-managed processes")
        if self.reconfigure_common_site_config:
            parts.append("rewrite common_site_config.json and restart web")
        if self.reconfigure_workers:
            parts.append("regenerate and recreate the workers compose")
        if self.sync_dev_packages:
            parts.append("sync dev packages and restart web/workers")
        if self.restart_web:
            parts.append("restart web processes (frappe, socketio)")
        if self.restart_workers:
            parts.append("restart workers")
        return "; ".join(parts) or None

    def worker_work(self, *, drain: bool, drain_timeout: int) -> str | None:
        """How the workers will be treated, for the plan report.

        Stated up front precisely because it is the part that can destroy someone's work: a
        20-minute report job either gets waited for or gets killed, and which one it is should be
        visible from `--dry-run` rather than discovered afterwards.
        """
        if not self.touches_workers:
            return None
        if drain:
            return f"drain first (wait up to {drain_timeout}s for in-flight jobs, abort if still busy)"
        return f"interrupt in-flight jobs (SIGINT, force-stop after {self.kill_timeout}s)"


def _plan_redis(
    plan: UpdatePlan,
    config,
    *,
    redis_cache: str | None,
    redis_queue: str | None,
    no_redis_cache: bool,
    no_redis_queue: bool,
    no_redis: bool,
    abandon_queued: bool,
    queue_depth,
) -> None:
    """Move either redis side between an external server and fm's own per-bench container.

    `[redis]` used to be a one-way door: `fm create` wrote it and nothing changed it afterwards,
    so moving a bench onto a managed redis (or back off one) meant hand-editing
    bench_config.toml -- which was also the only path with NO validation, since create's scheme
    refusal never sees a hand edit.

    The two sides are independent, which is what the usual managed-redis shape actually wants:
    the queue moves out because it is the stateful half worth paying a provider for, while the
    cache stays local because it is throwaway and latency-sensitive. Frappe has always taken the
    two as separate config keys; requiring both was fm's restriction, not the framework's.
    """
    if no_redis and (redis_cache or redis_queue or no_redis_cache or no_redis_queue):
        raise typer.BadParameter(
            "--no-redis already covers both sides; it cannot combine with the per-side flags."
        )
    for flag, url, revert in (
        ("cache", redis_cache, no_redis_cache),
        ("queue", redis_queue, no_redis_queue),
    ):
        if url and revert:
            raise typer.BadParameter(
                f"--redis-{flag} and --no-redis-{flag} are opposite intents: one points that side at an "
                "external server, the other brings it back to fmx's own container."
            )

    if not (redis_cache or redis_queue or no_redis_cache or no_redis_queue or no_redis):
        return

    current = config.redis
    # Start from what is recorded and apply only the sides this invocation names, so moving the
    # queue out does not silently drag the cache with it.
    wanted_cache = current.cache if current else None
    wanted_queue = current.queue if current else None
    if no_redis:
        wanted_cache = wanted_queue = None
    if redis_cache:
        wanted_cache = redis_cache
    if redis_queue:
        wanted_queue = redis_queue
    if no_redis_cache:
        wanted_cache = None
    if no_redis_queue:
        wanted_queue = None

    for flag, url in (("--redis-cache", redis_cache), ("--redis-queue", redis_queue)):
        problem = unsupported_redis_scheme(url) if url else None
        if problem:
            raise typer.BadParameter(f"{flag}: {problem}")

    wanted: RedisConfig | None = None
    if wanted_cache or wanted_queue:
        try:
            wanted = RedisConfig(cache=wanted_cache, queue=wanted_queue)
        except ValidationError as error:
            raise typer.BadParameter(f"--redis-cache / --redis-queue: {error.errors()[0]['msg']}") from error

    if (wanted_cache, wanted_queue) == (
        current.cache if current else None,
        current.queue if current else None,
    ):
        plan.already.append(
            "redis is already " + (_describe_redis(current) if current else "fmx's own per-bench containers")
        )
        return

    plan.redis, plan.redis_change = wanted, True
    plan.changes.append(f"redis  {_describe_redis(current)} -> {_describe_redis(wanted)}")

    # The queue side is the only redis data that cannot be regenerated. The cache is derived
    # (doctype meta, table columns) and WANTS to be cold after a cutover; realtime is pub/sub with
    # nothing at rest. Pending jobs are work someone is waiting for, and they stay on the server
    # being left behind -- so rather than copy redis (whose worker-registry keys would import
    # phantom workers, and whose transport is blocked on the managed providers people move TO),
    # producers are paused and the backlog is drained to zero first. Nothing to migrate then.
    queue_side_moves = (wanted_queue or None) != (current.queue if current else None)
    if queue_side_moves and not abandon_queued:
        depth = queue_depth() if queue_depth else None
        if depth is None:
            # "Could not count" is not "empty": an unreachable endpoint or a provider that
            # restricts the commands RQ uses lands here, and silence would read as nothing to lose.
            plan.warnings.append(
                "could not count what is queued on the current redis; if jobs are pending they "
                "will be left behind -- check before proceeding, or pass --abandon-queued to accept it.",
            )
        elif sum(depth) > 0:
            pending, started = depth
            plan.quiesce_producers = True
            plan.queued_jobs = pending
            plan.changes.append(
                f"queue  {pending} pending and {started} in flight: producers pause (maintenance page, "
                "HTTP 503) until the backlog drains, since queued jobs do not move with the endpoint"
            )
        else:
            plan.already.append("the current queue is empty, so no maintenance window is needed")

    # Every process holds its redis connection from `common_site_config.json`, and a side's
    # per-bench CONTAINER appears or disappears with it (`redis_service_specs` keys each
    # container's compose profile off that side being named). So the whole bench is re-rendered
    # and recreated rather than a named subset: leaving the old container up would keep a queue
    # nothing reads, and leaving frappe up would keep it dialling the endpoint it booted with.
    plan.regenerate_compose = True
    plan.recreate_everything = True
    plan.warnings.append(
        "queued jobs and cached sessions do NOT move with the endpoint: anything still in the old "
        "queue is left there, and sessions are invalidated by a cache change.",
    )


def _describe_redis(redis: RedisConfig | None) -> str:
    """One phrase naming where each side lives, for the plan report.

    Spelled per side because a split is the interesting case: "external" alone would hide which
    half actually moved.
    """
    if redis is None:
        return "fmx's own per-bench containers"
    local = "fmx's own container"
    return f"cache {redis.cache or local}, queue {redis.queue or local}"


def _refuse_immutable_runtime(bench: Bench, output) -> None:
    output.display_error(
        f"{bench.name} is image runtime; code, apps, Python/Node and developer mode are immutable -- "
        "ship changes with 'fmx bake' then 'fmx switch'. "
        "'fmx update' on an image bench still changes environment, restart policy and the database CA, "
        "and APM is 'fmx telemetry enable'.",
    )
    raise typer.Exit(1)


def plan_update(
    bench: Bench,
    output,
    *,
    environment: FMBenchEnvType | None = None,
    developer_mode: EnableDisableOptionsEnum | None = None,
    upload_limit: str | None = None,
    # The site half of `BENCH/SITE`, None when only `BENCH` was given. Scopes `--upload-limit`
    # to that site's own `SiteConfig.upload_limit` instead of the bench default.
    upload_limit_site: str | None = None,
    restart_policy: RestartPolicyEnum | None = None,
    python_version: str | None = None,
    node_version: str | None = None,
    default_site: str | None = None,
    skip_version_check: bool = False,
    recreate_python_env: bool | None = None,
    db_ca: Path | None = None,
    redis_cache: str | None = None,
    redis_queue: str | None = None,
    no_redis_cache: bool = False,
    no_redis_queue: bool = False,
    no_redis: bool = False,
    abandon_queued: bool = False,
    reconfigure_supervisor: bool = False,
    reconfigure_common_site_config: bool = False,
    reconfigure_workers: bool = False,
    workers_include_default_workers: bool = True,
    workers_include_custom_workers: bool = True,
    sync_dev_packages: bool = False,
    # Injected rather than called from here: planning must stay side-effect free and unit
    # testable, and counting a queue means execing a probe inside the bench container.
    queue_depth: Callable[[], tuple[int, int] | None] | None = None,
) -> UpdatePlan:
    """Decide the whole update, refusing anything invalid, without touching the bench.

    Every refusal in this command lives here. Nothing below writes a file, renders a compose or
    speaks to docker, so a refusal cannot leave half an update applied -- which is what made the
    old mid-table validation a data-integrity bug rather than a usability one.
    """
    plan = UpdatePlan(bench_name=bench.name)
    config = bench.bench_config

    if config.runtime == BenchRuntime.image and is_immutable_update_request(
        python_version=python_version, node_version=node_version, developer_mode=developer_mode
    ):
        _refuse_immutable_runtime(bench, output)

    database_config = None
    if db_ca is not None:
        database_config = config.get_database_config()
        if database_config is None:
            output.display_error(
                f"{bench.site_name} has no \\[database] entry in bench_config.toml: the bench uses the fmx-managed "
                "'mariadb' container, whose TLS material fmx owns, so there is no external CA to refresh.",
            )
            raise typer.Exit(1)

    # Hoisted out of `Bench.update_upload_limit`, which keeps its own guard for its other callers.
    # Raised from in there it fired mid-table, after an --environment change in the same run had
    # already recreated the frappe container, and before the terminal save.
    if upload_limit is not None and not UPLOAD_LIMIT_RE.match(upload_limit):
        raise typer.BadParameter(
            f"Invalid upload limit format: '{upload_limit}'. Use format like '50M' or '1G'.",
        )

    # Preserved as a precondition of planning, not of applying: every container action below needs
    # a running bench, so a plan for a stopped one could never be executed.
    if not bench.running:
        raise BenchNotRunning(bench_name=bench.name)

    # Both python and node are validated before either is accepted into the plan.
    current_versions: dict = {}
    frappe_python_req: str | None = None
    frappe_node_req: str | None = None
    if python_version or node_version:
        frappe_app_path = host_bench_dir(bench.path) / "apps" / "frappe"
        current_versions = bench.app_manager.get_current_runtime_versions(use_run=True)

        if frappe_app_path.exists():
            if python_version:
                frappe_python_req = extract_python_version_requirement(frappe_app_path)
            if node_version:
                frappe_node_req = extract_node_version_requirement(frappe_app_path)

        if python_version and frappe_python_req and not skip_version_check:
            is_compatible, error_msg = validate_python_version_compatibility(python_version, frappe_python_req)
            if not is_compatible:
                output.change_head("Python version validation failed")
                blocks.fact(output, "Python", f"{current_versions.get('python') or 'not set'} -> {python_version}")
                blocks.fact(output, "Frappe requires", frappe_python_req)
                output.display_error(f"{error_msg}", emoji_code=":cross_mark:")
                suggested = parse_python_version_for_runtime(frappe_python_req)
                if suggested:
                    blocks.hint(output, f"--python {suggested}")
                blocks.hint(output, "--skip-version-check", because="bypasses this validation (not recommended)")
                raise typer.Exit(code=2)

        if node_version and frappe_node_req and not skip_version_check:
            is_compatible, error_msg = validate_node_version_compatibility(node_version, frappe_node_req)
            if not is_compatible:
                output.change_head("Node version validation failed")
                blocks.fact(output, "Node", f"{current_versions.get('node') or 'not set'} -> {node_version}")
                blocks.fact(output, "Frappe requires", frappe_node_req)
                output.display_error(f"{error_msg}", emoji_code=":cross_mark:")
                suggested = parse_node_version_for_runtime(frappe_node_req)
                if suggested:
                    blocks.hint(output, f"--node {suggested}")
                blocks.hint(output, "--skip-version-check", because="bypasses this validation (not recommended)")
                raise typer.Exit(code=2)

    if db_ca is not None:
        assert database_config is not None
        plan.db_ca = db_ca
        plan.db_ca_had_previous = bool(database_config.ca)
        plan.changes.append(f"database CA  reinstall from {db_ca}")

    if developer_mode is not None:
        wanted = developer_mode == EnableDisableOptionsEnum.enable
        if wanted == bool(config.developer_mode):
            plan.already.append(f"developer mode is already {'enabled' if wanted else 'disabled'}")
        else:
            plan.developer_mode = wanted
            plan.changes.append(f"developer mode  {'disabled -> enabled' if wanted else 'enabled -> disabled'}")

    if environment is not None:
        if environment == config.environment_type:
            # `--restart-policy` was the only arm with this check, so `-e prod` on a prod bench
            # recreated the web container on every invocation.
            plan.already.append(f"environment is already '{environment.value}'")
        else:
            plan.environment = environment
            plan.changes.append(f"environment  {config.environment_type.value} -> {environment.value}")
            plan.regenerate_compose = True
            plan.recreate_services.add("frappe")

    if default_site:
        # Frappe's own answer, read from common_site_config.json, not fm's recorded primary: that
        # file is what `bench` reads when no --site is named, so it is the thing being changed.
        #
        # The site comes from the ADDRESS, not `bench.site_name`: the primary is itself derived
        # from `default_site`, so comparing against it made every invocation a no-op -- including
        # `fm update BENCH/other.localhost --default-site`, which reported the site it was
        # replacing as already default.
        current = read_default_site(bench.path)
        if current == default_site:
            plan.already.append(f"default site is already {default_site}")
        else:
            plan.default_site = default_site
            plan.changes.append(f"default site    {current or 'unset'} -> {default_site}")

    if restart_policy is not None:
        if restart_policy == config.restart_policy:
            plan.already.append(f"restart policy is already '{restart_policy.value}'")
        else:
            plan.restart_policy = restart_policy
            plan.changes.append(f"restart policy  {config.restart_policy.value} -> {restart_policy.value}")
            plan.regenerate_compose = True
            # Docker cannot change a container's restart policy in place through compose, so the
            # whole project is recreated -- including the workers and admin-tools projects, which
            # have their own compose files and would otherwise keep running under the old policy
            # while the rendered files claim the new one.
            plan.recreate_everything = True
            if restart_policy == RestartPolicyEnum.no and config.environment_type == FMBenchEnvType.prod:
                plan.warnings.append(
                    "restart policy 'no' on a production bench: containers will not auto-recover "
                    "from failures or system reboots",
                )

    if upload_limit is not None:
        normalized = upload_limit.upper()
        if upload_limit_site:
            current = config.effective_upload_limit(upload_limit_site)
            if normalized == current.upper():
                plan.already.append(f"upload limit ({upload_limit_site}) is already {normalized}")
            else:
                plan.upload_limit = normalized
                plan.upload_limit_site = upload_limit_site
                plan.changes.append(f"upload limit ({upload_limit_site})  {current} -> {normalized}")
        elif normalized == (config.upload_limit or "").upper():
            plan.already.append(f"upload limit (bench default) is already {normalized}")
        else:
            plan.upload_limit = normalized
            plan.changes.append(f"upload limit (bench default)  {config.upload_limit} -> {normalized}")
            # A site's own override wins and survives a bench-level change (the decided contract);
            # name the sites this bench-wide write deliberately left untouched.
            kept = config.sites_with_own_upload_limit()
            if kept:
                sites = config.sites or {}
                named = ", ".join(f"{s} ({sites[s].upload_limit})" for s in kept)
                plan.changes.append(f"kept their own upload limit: {named}")

    _plan_redis(
        plan,
        config,
        redis_cache=redis_cache,
        redis_queue=redis_queue,
        no_redis_cache=no_redis_cache,
        no_redis_queue=no_redis_queue,
        no_redis=no_redis,
        abandon_queued=abandon_queued,
        queue_depth=queue_depth,
    )

    if not workers_include_default_workers and not workers_include_custom_workers:
        raise typer.BadParameter(
            "--no-include-default-workers with --no-include-custom-workers regenerates an EMPTY worker set, "
            "which deletes docker-compose.workers.yml and leaves the bench with no workers at all: keep one "
            "of the two."
        )

    if reconfigure_supervisor:
        plan.reconfigure_supervisor = True
        plan.restart_web = True
        plan.restart_workers = True
        plan.changes.append("supervisor  regenerate supervisord config and restart the affected programs")

    if reconfigure_common_site_config:
        plan.reconfigure_common_site_config = True
        plan.restart_web = True
        plan.changes.append("common_site_config.json  rewrite with fmx's defaults and restart web")

    if reconfigure_workers:
        plan.reconfigure_workers = True
        plan.workers_include_default_workers = workers_include_default_workers
        plan.workers_include_custom_workers = workers_include_custom_workers
        plan.changes.append("workers  regenerate docker-compose.workers.yml and recreate the worker containers")

    if sync_dev_packages:
        plan.sync_dev_packages = True
        plan.restart_web = True
        plan.restart_workers = True
        verb = "install" if config.environment_type == FMBenchEnvType.dev else "remove"
        plan.changes.append(f"dev packages  {verb} and restart web/worker processes")

    if python_version and python_version != config.python_version:
        plan.python_version = python_version
        plan.previous_python_version = config.python_version
        plan.changes.append(f"python  {config.python_version or 'not set'} -> {python_version}")
    elif python_version:
        plan.already.append(f"python is already '{python_version}'")

    if node_version and node_version != config.node_version:
        plan.node_version = node_version
        plan.previous_node_version = config.node_version
        plan.changes.append(f"node  {config.node_version or 'not set'} -> {node_version}")
    elif node_version:
        plan.already.append(f"node is already '{node_version}'")

    # With no version change, `--recreate-python-env` alone means "rebuild the venv standalone" --
    # it already meant "rebuild the venv" for the version-change case, so it gets the standalone
    # meaning too rather than a new flag.
    version_changed = bool(plan.python_version or plan.node_version)
    rebuild_only = recreate_python_env is True and not version_changed

    if version_changed or rebuild_only:
        # Default True alongside a version change: a new interpreter needs a fresh venv.
        plan.recreate_python_env = True if recreate_python_env is None else recreate_python_env
        plan.run_runtime_setup = True
        plan.restart_web = True
        plan.restart_workers = True
        plan.kill_timeout = (config.workers or WorkersConfig()).kill_timeout
        if rebuild_only:
            plan.changes.append(
                f"runtime  rebuild the venv at the recorded python {config.python_version or 'default'} "
                f"/ node {config.node_version or 'default'}, and reinstall the apps",
            )
        if skip_version_check:
            _warn_incompatible(plan, requested=plan.python_version, req=frappe_python_req, node=False)
            _warn_incompatible(plan, requested=plan.node_version, req=frappe_node_req, node=True)

    # A full recreate already restarts every process, so the runtime-setup restarts would be a
    # second bounce of containers that came up seconds earlier.
    if plan.recreate_everything:
        plan.recreate_services.clear()
        plan.restart_web = False
        plan.restart_workers = False

    # Sets it for every worker-touching arm that did not already (today only the python/node
    # rebuild path does): `worker_work`'s no-drain report and the no-drain warning both need a
    # real number, not the 0 a plan with nothing else touching workers defaults to.
    if plan.touches_workers and not plan.kill_timeout:
        plan.kill_timeout = (config.workers or WorkersConfig()).kill_timeout

    return plan


def _warn_incompatible(plan: UpdatePlan, *, requested: str | None, req: str | None, node: bool) -> None:
    """`--skip-version-check` accepted an incompatible version; say so in the plan.

    Reported rather than refused, which is what the flag is for -- but it belongs in the plan so
    `--dry-run` shows it before the venv is rebuilt, not after.
    """
    if not requested or not req:
        return
    validate = validate_node_version_compatibility if node else validate_python_version_compatibility
    compatible, _ = validate(requested, req)
    if compatible:
        return
    label = "Node" if node else "Python"
    flag = "--node" if node else "--python"
    plan.warnings.append(f"{label} {requested} is incompatible with frappe's requirement {req}")
    suggested = (parse_node_version_for_runtime if node else parse_python_version_for_runtime)(req)
    if suggested:
        plan.warnings.append(f"consider {flag} {suggested} instead")


def report_plan(output, plan: UpdatePlan, *, dry_run: bool, drain: bool, drain_timeout: int) -> None:
    """Print what the plan will do, or that it will do nothing.

    Always prints a line for an empty plan, never nothing: `fm migrate --dry-run` prints nothing
    when there is nothing pending, and its own documentation has to warn scripts not to trust the
    exit code alone. One unconditional line is cheaper than that footnote.
    """
    if plan.is_empty:
        already = f" ({'; '.join(plan.already)})" if plan.already else ""
        output.print(f"{plan.bench_name}: nothing to do{already}")
        return

    output.print(f"{'Would change' if dry_run else 'Changing'} {plan.bench_name}:")
    for change in plan.changes:
        output.print(f"  {change}", emoji_code="")
    for line in plan.already:
        output.print(f"  unchanged: {line}", emoji_code="")
    container_work = plan.container_work
    if container_work:
        output.print(f"  containers: {container_work}", emoji_code="")
    worker_work = plan.worker_work(drain=drain, drain_timeout=drain_timeout)
    if worker_work:
        output.print(f"  workers: {worker_work}", emoji_code="")
    for warning in plan.warnings:
        output.warning(warning)


def build_plan(
    plan: UpdatePlan,
    config_before,
    bench: Bench,
    *,
    drain: bool,
    drain_timeout: int,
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
) -> Plan:
    """The one `Plan` behind `fmx update --json`: every setting this invocation named (changed
    or not, with its before/after), which containers get recreated, how workers are treated,
    and the plan's warnings -- so a script reading the document sees the destructive half the
    card already names, instead of the settings-only payload this replaces.

    The workers row carries `level="warning"` only on the force-stop arm (no `--drain`): that
    is the one that can cut off an in-flight job, so a reader filtering on `level` sees it
    without parsing the row's prose.

    `report_plan`'s card stays hand-printed rather than this `Plan`'s own `render()`: its lines
    are pinned verbatim by existing tests, and this port is not a sign-off on changing them. It
    reads `plan.container_work`/`plan.worker_work()`/`plan.warnings` -- the same `UpdatePlan`
    fields `report_plan` prints -- so the two still cannot show something the other forgot.
    """
    doc_plan = Plan(f"{bench.name} update plan")
    settings = doc_plan.section("settings")

    if environment is not None:
        after = plan.environment.value if plan.environment is not None else environment.value
        settings.fact("environment", after, before=config_before.environment_type.value)

    if developer_mode is not None:
        wanted = developer_mode == EnableDisableOptionsEnum.enable
        settings.fact("developer_mode", wanted, before=bool(config_before.developer_mode))

    if restart_policy is not None:
        after = plan.restart_policy.value if plan.restart_policy is not None else restart_policy.value
        settings.fact("restart_policy", after, before=config_before.restart_policy.value)

    if upload_limit is not None:
        normalized = upload_limit.upper()
        before = (
            config_before.effective_upload_limit(upload_limit_site)
            if upload_limit_site
            else config_before.upload_limit
        )
        settings.fact("upload_limit", normalized, before=before)
        settings.fact("", f"scope: {upload_limit_site or 'bench default'}")
        if plan.upload_limit is not None and not upload_limit_site:
            kept = config_before.sites_with_own_upload_limit()
            if kept:
                sites = config_before.sites or {}
                named = ", ".join(f"{s} ({sites[s].upload_limit})" for s in kept)
                settings.fact("", f"kept their own upload limit: {named}")

    if python_version:
        settings.fact("python_version", plan.python_version or python_version, before=config_before.python_version)

    if node_version:
        settings.fact("node_version", plan.node_version or node_version, before=config_before.node_version)

    if default_site_target:
        settings.fact(
            "default_site", plan.default_site or default_site_target, before=read_default_site(bench.path)
        )

    if db_ca is not None:
        settings.fact("database_ca", str(db_ca), before="present" if plan.db_ca_had_previous else "absent")

    current_redis = config_before.redis
    current_cache = current_redis.cache if current_redis else None
    current_queue = current_redis.queue if current_redis else None

    if redis_cache or no_redis_cache or no_redis:
        after_cache = (plan.redis.cache if plan.redis is not None else None) if plan.redis_change else current_cache
        settings.fact("redis_cache", after_cache, before=current_cache)

    if redis_queue or no_redis_queue or no_redis:
        after_queue = (plan.redis.queue if plan.redis is not None else None) if plan.redis_change else current_queue
        settings.fact("redis_queue", after_queue, before=current_queue)

    if plan.container_work:
        doc_plan.section("containers").fact("containers", plan.container_work)

    if plan.touches_workers:
        worker_text = plan.worker_work(drain=drain, drain_timeout=drain_timeout)
        drain_hint = Hint(
            achieves="finish in-flight jobs before the containers are touched",
            action="--drain",
            cost=f"wait up to {drain_timeout}s, abort if still busy",
            condition=drain,
        )
        kill_hint = Hint(
            achieves="skip waiting and touch the containers immediately",
            action="--no-drain",
            cost=f"force-stop in-flight jobs after {plan.kill_timeout}s",
            condition=not drain,
        )
        workers_section = doc_plan.section("workers")
        # `.warn` only without `--drain`: that is the arm that force-stops an in-flight job,
        # the row an agent filtering on `level` must not read as routine.
        fact_method = workers_section.fact if drain else workers_section.warn
        fact_method("workers", worker_text, hints=[drain_hint, kill_hint])

    if plan.warnings:
        warnings_section = doc_plan.section("warnings")
        for warning in plan.warnings:
            warnings_section.fact("", warning)

    return doc_plan
