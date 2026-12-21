"""
BenchOrchestrator - Complex workflow orchestration for bench operations

This module handles multi-step orchestration workflows that require coordination
between multiple modules and services. It extracts complex business logic from
the main Bench class to keep it as a thin facade.

The orchestrator encapsulates:
- Bench creation workflow
- Bench startup workflow
- Alias domain updates workflow
- Other complex multi-step operations

By centralizing orchestration logic here, we maintain separation of concerns:
- Individual modules handle specific responsibilities
- Orchestrator coordinates between modules
- Bench class remains a simple interface
"""

import copy
import json
import re
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

from frappe_manager import CONTAINER_BENCH_DIR, CONTAINER_SITES_DIR
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, blocks, get_global_output_handler
from frappe_manager.output_manager.rich_output import RichOutputHandler
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    DatabaseConfig,
    DatabaseEngine,
    SwitchConfig,
    read_default_site,
)
from frappe_manager.site_manager.exceptions import BenchException, BenchOperationException
from frappe_manager.site_manager.modules import db_probe, db_probe_postgres, db_tls
from frappe_manager.site_manager.modules.proxy_confirm import (
    container_network_ip,
    wait_for_proxy_text,
    wait_for_proxy_upstream_ip,
    wait_for_proxy_upstream_live,
)
from frappe_manager.site_manager.provisioner import provision
from frappe_manager.utils.site import host_bench_dir

if TYPE_CHECKING:
    from frappe_manager.site_manager.site import Bench

# Where the bench's own interpreter lives. Stage two of the probe runs `python -c` and needs
# pymysql, which is installed into `env/`; the container's bare `python` resolves to the uv
# default interpreter and carries no database driver at all, so the probe exec puts the venv
# first on PATH and a bare `python` becomes the interpreter the site itself runs.
BENCH_VENV_BIN = f"{CONTAINER_BENCH_DIR}/env/bin"

# curl's own `--max-time 5` in the probe command bounds curl itself (a server that accepts
# and never answers is a failure, not a hang); this bounds the docker exec call CARRYING
# curl, since dispatch/startup overhead on top of curl's own timer is not covered by it.
BENCH_SERVER_PROBE_EXEC_TIMEOUT_SECONDS = 10

# The sleep between probe attempts. Multiplied by the attempt count, this is the wall clock an
# operator waits, which is the number shown beside the step and quoted when it gives up.
BENCH_SERVER_PROBE_POLL_INTERVAL_SECONDS = 2
SUPERVISORD_POLL_INTERVAL_SECONDS = 2

# `compose run --rm` narrates the throwaway container's lifecycle on the same stream as the
# command's own output (" Container <name> Creating", "... Created", and so on). The probe parses
# the FIRST line of a reply positionally, so an unfiltered lifecycle line is read as the query
# result: a schema that exists is reported absent, which then picks the wrong flow. Stripping
# belongs here at the docker boundary rather than in db_probe, which stays transport-agnostic.
_COMPOSE_LIFECYCLE_NOISE = re.compile(
    r"^\s*(Container|Network|Volume|Image)\s+\S+\s+"
    r"(Creating|Created|Starting|Started|Stopping|Stopped|Removing|Removed|"
    r"Recreate|Recreated|Waiting|Healthy|Running|Pulling|Pulled|Built|Building)\s*$"
)


def _strip_compose_noise(lines: list[str]) -> str:
    """Drop compose's lifecycle narration, keeping the command's real output."""
    return "\n".join(line for line in lines if not _COMPOSE_LIFECYCLE_NOISE.match(line))


# The three services that together serve a site: nginx proxies to frappe (the app) and socketio
# (websockets). schedule and the workers compose are not part of this -- a worker outage degrades
# background jobs, not the site itself.
WEB_CONTAINER_SERVICES: tuple[str, ...] = ("frappe", "nginx", "socketio")

# `create`/`start` wait this long for the SHARED front proxy to list the bench's own nginx
# container before warning instead of failing: unlike a rolling swap's ADD side
# (`PROXY_CONFIRM_DEADLINE` in deploy_orchestrator, 15s), there is no live OLD replica here to
# fall back on, so aborting on a slow render would fail a bench that IS up; matches the 60s a
# loaded host was measured needing for docker-gen's debounce to catch up (`PROXY_DROP_DEADLINE`).
PROXY_SERVE_CONFIRM_DEADLINE = 60.0


def missing_web_containers(bench) -> list[str]:
    """Web-tier services with no RUNNING container under fmx's own canonical name.

    Matched by NAME, not just by compose's service state: a rolling swap interrupted mid-scale
    can leave a service's container up under docker compose's own auto-generated name (the
    canonical ``container_name`` was shed for the scale-up and never restored), which `compose
    ps`/`get_all_services_status` still reports against the right Service key even though nothing
    answers under the name everything else (the bench's own nginx upstream, `fmx shell`) expects.
    Never raises: any failure in the probe itself is not evidence of a missing container.
    """
    try:
        statuses = list(bench.docker_ops.docker_client.compose.get_all_services_status())
        container_names = dict(bench.compose_file_manager.get_container_names())
    except Exception:
        return []
    # Empty is "no information", not "everything is missing" -- a compose file that does not
    # exist yet (or a probe that returned nothing) is not evidence a web container is down.
    if not container_names:
        return []
    running_names = {status.get("Name") for status in statuses if status.get("State") == "running"}
    return [
        service
        for service in WEB_CONTAINER_SERVICES
        if service in container_names and container_names[service] not in running_names
    ]


def _rolling_render_stuck(compose_file_manager) -> bool:
    """``start_bench``'s image-pin guard below is keyed off an IMAGE mismatch, which never
    catches a rolling swap killed mid-flight that never changed the image at all (`fmx restart
    --rolling`). Thin wrapper over the shared check (`compose_shape.rolling_render_stuck`) so
    this module and `deploy_orchestrator`'s own refusal cannot drift on what "stuck" means."""
    from frappe_manager.site_manager.modules.compose_shape import rolling_render_stuck

    return rolling_render_stuck(compose_file_manager)


class BenchOrchestrator:
    """
    Orchestrator for complex multi-step bench workflows.

    This class coordinates between multiple modules to execute complex
    workflows that require specific sequencing and error handling.

    Attributes:
        bench: Reference to parent Bench instance
        logger: Logger instance for this orchestrator

    Example:
        >>> orchestrator = BenchOrchestrator(bench_instance)
        >>> orchestrator.create_bench(bench_only=False)
    """

    def __init__(self, bench: "Bench", output_handler: OutputHandler | None = None):
        """
        Initialize orchestrator with bench reference.

        Args:
            bench: Parent Bench instance that owns this orchestrator
            output_handler: Output handler for UI/logging (defaults to RichOutputHandler)
        """
        self.logger = get_logger(component="orchestrator")
        self.bench = bench
        self.output = output_handler or get_global_output_handler()

        # Decided by the external database gate between phase 1 and phase 2. None means this
        # bench has no `[database]` entry and sits on the `mariadb` container, where nothing
        # in this feature runs and the create is what it has always been.
        self._external_flow: db_probe.Flow | None = None
        # The schema this run provisioned, so a later phase failing can name exactly what fm
        # created and offer to drop it. Never survives the run: a later invocation holds no
        # admin credentials and has no business dropping anything.
        self._provisioned: DatabaseConfig | None = None
        # Read by `_phase2_initialize_bench`, which is where the app clone finally makes frappe's
        # own version requirement readable. Held on the instance rather than passed through every
        # phase signature, like `_provisioned` above.
        self._skip_version_check: bool = False
        self._drop_provisioned_db: bool | None = None

    def create_bench(
        self,
        bench_only: bool = False,
        remove_on_failure: bool = False,
        skip_version_check: bool = False,
        drop_provisioned_db: bool | None = None,
    ) -> None:
        """
        Orchestrate the complete bench creation workflow using 5-phase approach.

        Phase 1: Prepare Structure
            - Check Docker images
            - Create directories
            - Generate docker-compose.yml with FRAPPE_ENV

        Phase 2: Initialize Bench (using docker compose run --rm)
            - Configure common_site_config.json
            - Setup supervisor configs
            - Clone apps
            - Detect Python/Node versions
            - Install dependencies
            - Build assets
            - All done in one-off containers (auto-removed)

        Phase 3: Start and Verify Bench
            - Start containers with docker compose up
            - Wait for services
            - Verify bench server responding

        Phase 4: Create Site
            - Create empty site in running container (no apps installed yet)
            - Set admin password and sync config

        Phase 5: Finalize
            - Setup workers
            - Set migration state
            - Save config
            - Verify infrastructure

        Phase 6: Install Apps
            - Install all apps to site (fresh site: `install-app` already applies every patch,
              fixture, customization and after_install hook a `migrate` would -- see
              `_phase6_install_apps`)
            - Graceful failure (bench remains functional if app installation fails)

        Args:
            bench_only: If True, creates the bench (config, directory, workspace/image and containers) with no site in it. `fm create BENCH/SITE` adds a site into it afterwards.
            remove_on_failure: If True, `_handle_creation_failure` removes the bench directory and its containers without prompting, interactively or not, instead of asking (interactive) or declining and reporting (non-interactive). Never reaches the external-schema offer above it in `_handle_creation_failure`, which stays prompt-or-decline regardless.

        Raises:
            Exception: If any step in the creation process fails
        """
        bench = self.bench
        self._skip_version_check = skip_version_check
        self._drop_provisioned_db = drop_provisioned_db

        bench.docker_ops.check_required_docker_images_available()

        apps_installed = self._run_creation(bench_only, remove_on_failure=remove_on_failure)

        if apps_installed is False:
            # The teardown was already offered (and possibly declined); what is left is to fail.
            # Falling off the end here reported exit 0 on a bench whose site was never finished.
            # Phase 6 fails for either reason, so this stays generic: the specific cause was already
            # printed as a warning, with the exact command to re-run.
            raise BenchException(
                bench.name,
                message="Bench creation failed: the site was not fully set up. See the warning above.",
            )

    def _run_creation(self, bench_only: bool, *, remove_on_failure: bool = False) -> bool | None:
        """Run the creation pipeline and hand back phase 6's verdict.

        None means there is no verdict: a bench-only create has no phase 6, and a phase that raised
        was already reported and cleaned up after by `_handle_creation_failure`.

        `bench_only` stops the pipeline before SITE creation (phase 4), not before bench
        initialization. The workspace, the cloned/seeded apps and the running containers are the
        BENCH; `fm create BENCH/SITE` afterwards finds them already there and has no code path
        that runs phase 2 later, so skipping it here would leave that promise permanently broken.
        Only the site-dependent steps are skipped: the external-database gate (there is no site
        yet for it to decide a flow for), phase 4 itself, and phase 6 (nothing to install apps
        into). The image runtime honours the same predicate in `_create_image_bench`.
        """
        bench = self.bench

        try:
            self._phase1_prepare_structure()

            if bench.bench_config.runtime == BenchRuntime.image:
                return self._create_image_bench(bench_only=bench_only)

            if not bench_only:
                # Between phase 1 and phase 2, and the placement is the whole point. See
                # `_external_database_gate`. No-op for a bench on the `mariadb` container.
                self._external_database_gate()

            if bench.bench_config.apps_from:
                self._phase2_seed_from_image()
            else:
                self._phase2_initialize_bench()
            self._phase3_start_and_verify_bench()

            if bench_only:
                self._phase5_finalize(bench_only=True)
                self._report_bench_only_created()
                return None

            # `bench_config.sites`/`site_creation` were set in memory by `commands/create.py`
            # before this pipeline ever started; saved to disk HERE, before `new-site` runs, so a
            # kill or a caught failure after this point leaves fmx's own record behind instead of
            # nothing -- the first write of bench_config.toml for a fresh bench used to be phase
            # 5's, below, which is AFTER the site already exists. The window this opens is also
            # closed against `fmx switch`: `DeployOrchestrator._check_sites_before_deploy` refuses
            # outright while `site_creation` is set, rather than migrating a site fmx itself does
            # not yet consider done.
            bench.save_bench_config(print_message=False)
            self._phase4_create_site()
            self._phase5_finalize()

            apps_installed = self._skip_phase6_for_attach() if self._attaching else self._phase6_install_apps()

            if bench.bench_config.apps_from:
                # The phase-3 health probe hits the server BEFORE the site exists;
                # Frappe caches that route miss in redis -- flush it or the fresh
                # site 404s until a manual clear-cache.
                self.output.change_head("Clearing website route cache")
                clear_cmd = " ".join(bench.app_manager.bench_cli_cmd + ["--site", bench.site_name, "clear-cache"])
                try:
                    bench.app_manager._container_run(clear_cmd)
                    self.output.print(f"Cleared website route cache for {bench.site_name}")
                except Exception as e:
                    # File-only until now, while the documented symptom -- the fresh site 404ing
                    # until someone runs clear-cache by hand -- lands on the operator with no
                    # clue that this step is the cause.
                    self.logger.warning(f"{bench.name}: clear-cache failed: {e}")
                    self.output.warning(
                    f"Could not clear the website route cache ({e}). The new site may answer 404 until you run: "
                    f"fmx shell {bench.name} -c 'bench --site {bench.site_name} clear-cache'"
                    )

            self._report_created_bench(apps_installed)
            return apps_installed

        except Exception as e:
            self._handle_creation_failure(e, remove_on_failure=remove_on_failure)
            return None

    def _report_created_bench(self, apps_installed: bool) -> None:
        """Describe the finished bench, or offer to tear down one whose apps never installed."""
        bench = self.bench

        if apps_installed:
            bench.info()

            # Adminer and Mailpit are no longer turned on with a dev bench: Adminer is a database
            # console on the bench's own hostname, and `--environment dev` is not always a laptop.
            # Naming the command here is the whole cost of that default, so it is not optional.
            if not bench.bench_config.admin_tools:
                blocks.hint(
                    self.output,
                    f"fmx tools enable {bench.name}",
                    because="database console and mail catcher are off",
                )

            if ".localhost" not in bench.primary_domain:
                self.output.print(
                    "Please note that you will have to add a host entry to your system's hosts file to access the bench locally",
                )
        else:
            remove_status = bench.remove_bench()
            if not remove_status:
                bench.info()

    def _resolve_companion_image(self, image: str, explicit: str | None) -> str:
        """Where ``image``'s nginx companion comes from, in order (there is no fourth source,
        and nothing is ever computed):

        1. ``explicit``, when already known -- ``fm create --nginx-image`` may have recorded it
           into ``[deployments].current.nginx_image`` before this ever runs.
        2. The ``fm.nginx.image`` label baked into ``image`` -- pulled first, since the label
           lives INSIDE the image and cannot be read before it is local.
        3. Refuse, naming ``--nginx-image``, the bench, and the image: reached for a third-party
           image, or one baked by an fm that predates the label.
        """
        if explicit:
            return explicit
        from frappe_manager.site_manager.modules.transport import TransportError, resolve_recorded_nginx_image

        bench = self.bench
        try:
            companion = resolve_recorded_nginx_image(bench.docker_client, image, output=self.output)
        except TransportError as e:
            raise BenchOperationException(bench.name, message=str(e)) from e
        if companion:
            return companion
        raise BenchOperationException(
            bench.name,
            message=(
                f"'{image}' carries no recorded nginx companion for bench '{bench.name}': fmx does not guess "
                "a companion's name, and this image predates the fm.nginx.image label or was not built by "
                "fmx. Pass --nginx-image to name it explicitly."
            ),
        )

    def _create_image_bench(self, *, bench_only: bool = False) -> bool | None:
        """Bootstrap an image-mode bench from a pre-built app image.

        No provisioning: the image already carries app code, Python/Node and
        baked assets. Phase 1/5 generation projects the image shape (compose_shape),
        so this path only creates the site and installs the image's baked apps.

        `bench_only` honours the same predicate `_run_creation` uses for the mount runtime,
        stopping before SITE creation rather than before bench preparation: there is no clone
        or venv to build here, but there IS an image to fetch and containers to bring up, so
        those still run. Skipped: the external-database gate (site-scoped -- there is no site yet
        to gate), phase 4, and phase 6.
        """
        from frappe_manager.site_manager.bench_config import AppConfig
        from frappe_manager.site_manager.modules.transport import fetch_image
        from frappe_manager.utils.docker import host_run_cp

        bench = self.bench
        current = bench.bench_config.deployments.current
        image = current.app_image

        # Host-side config + supervisor (mode-agnostic, no image needed).
        common_site_config_data = bench.bench_config.get_commmon_site_config_data()
        bench.set_common_bench_config(common_site_config_data)
        bench.supervisor.setup_supervisor(bench.path, force=True, use_run=True)

        # Resolve the companion BEFORE the fetch/regen below can pin to it. Phase 1 already
        # projected the compose from `current.nginx_image`; when `--nginx-image` was omitted at
        # create, that was None (no shape at all -- see compose_shape.runtime_shape), so the
        # compose must be regenerated here once the label gives a real answer, before phase 3
        # brings up containers.
        nginx_image = self._resolve_companion_image(image, current.nginx_image)
        if nginx_image != current.nginx_image:
            # Resolved from the image's own label rather than a flag, and a wrong assets image
            # serves stale statics with nothing saying where the choice came from.
            self.output.info(f"Companion nginx image: {nginx_image} (resolved from the image label)")
            current.nginx_image = nginx_image
            bench.generate_compose(bench.bench_config.export_to_compose_inputs())

        fetch_image(bench.docker_client, image, nginx_image, output=self.output)

        apps_txt = host_bench_dir(bench.path) / "sites" / "apps.txt"
        host_run_cp(image, f"{CONTAINER_SITES_DIR}/apps.txt", str(apps_txt), bench.docker_client)
        baked = [n.strip() for n in apps_txt.read_text().splitlines() if n.strip()]
        bench.bench_config.apps_list = [AppConfig.from_string(n) for n in baked]
        # The seeded path prints the equivalent fact; an image-runtime create said nothing, so
        # "which apps is this bench actually serving?" had no answer after it finished.
        self.output.print(f"Found {len(baked)} app(s) in {image}: {', '.join(baked)}")

        if not bench_only:
            # The same gate the mount runtime runs between phase 1 and phase 2, placed at the first
            # point this path can run a container at all: there is no phase 2 here, and the probe
            # goes through `compose run --rm` on the `frappe` service, whose image is the app image
            # `fetch_image` just made local. Still ahead of the containers, the site and every write,
            # and `apps_list` is already the baked set the attach parity check compares against.
            self._external_database_gate()

        self._phase3_start_and_verify_bench()

        apps_installed: bool | None = None
        if not bench_only:
            # Same early save as the mount-runtime pipeline's `_run_creation`: before `new-site`,
            # not after, so a kill leaves fmx's own `[sites]`/`[site_creation]` record behind.
            bench.save_bench_config(print_message=False)
            self._phase4_create_site()
            apps_installed = self._skip_phase6_for_attach() if self._attaching else self._phase6_install_apps()

        self._phase5_finalize(bench_only=bench_only)

        # Workers compose was generated image-shaped in phase 5; just bring them up.
        bench.workers.docker_client.compose.up(services=[], detach=True, pull="never", wait=True, stream=False)

        if bench_only:
            self._report_bench_only_created()
            return None

        self._report_created_bench(apps_installed)
        return apps_installed

    def _phase1_prepare_structure(self) -> None:
        """Phase 1: Create directories and docker-compose.yml"""
        bench = self.bench

        self.output.change_head("Creating Bench Directory")
        bench.path.mkdir(parents=True, exist_ok=True)

        self.output.change_head("Generating bench compose")
        compose_inputs = bench.bench_config.export_to_compose_inputs()

        if "environment" not in compose_inputs:
            compose_inputs["environment"] = {}

        compose_inputs["environment"]["frappe"] = compose_inputs["environment"].get("frappe", {})
        compose_inputs["environment"]["frappe"]["FRAPPE_ENV"] = bench.bench_config.environment_type.value

        bench.generate_compose(compose_inputs)
        services = bench.compose_file_manager.get_services_list()
        self.output.print(f"Generated bench compose with {len(services)} service(s): {', '.join(sorted(services))}")

        base_image = bench.bench_config.base_image
        if base_image:
            from frappe_manager.site_manager.modules.transport import image_present, pull_failure_message

            if not image_present(bench.docker_client, base_image):
                self.output.change_head(f"Pulling base image {base_image}")
                # Streamed, not captured: this is the first thing a new bench does and the image
                # runs to gigabytes, so a captured pull leaves one static line for minutes and
                # reads as a hang. live_lines collapses docker's redraws to one line per layer.
                try:
                    streamed = cast(
                        "Iterator[tuple[str, bytes]]", bench.docker_client.pull(base_image, stream=True)
                    )
                    self.output.live_lines(streamed, padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE)
                except DockerException as e:
                    raise BenchOperationException(bench.name, pull_failure_message(base_image, e)) from e
                blocks.fact(self.output, "Pulled base image", base_image)
        # Seeded creates get .uv/.fnm (and everything else) from the SEED image --
        # pre-copying runtimes from the base image would version-mismatch the venv.
        bench.create_compose_dirs(
            copy_runtimes=bench.bench_config.runtime != BenchRuntime.image and not bench.bench_config.apps_from
        )

        # Do NOT seed `default_site` here, even best-effort. Measured on a live server: setting
        # it this early makes phase 3's Host-less probe stop 404ing and route into a real
        # `frappe.init()` against a site whose `site_config.json` exists (external-db creates
        # write it before phase 2) but whose schema has no tables until phase 4 -- an
        # AttributeError: is_ajax crash, a 500 on every retry, and the create times out before
        # `new-site` ever runs. `_attach_existing_site` sets `default_site` itself, safely,
        # because by then phase 4 has already passed.

    def _phase2_initialize_bench(self) -> None:
        """Phase 2: Initialize bench using docker compose run (no persistent containers)"""
        bench = self.bench

        self.output.change_head("Initializing bench (this may take several minutes)")

        self.output.change_head("Configuring common_site_config.json")
        common_site_config_data = bench.bench_config.get_commmon_site_config_data()
        bench.set_common_bench_config(common_site_config_data)

        bench.supervisor.setup_supervisor(bench.path, force=True, use_run=True)

        provision(
            bench.app_manager,
            bench.bench_config.apps_list,
            output=self.output,
            use_uv=bench.bench_config.use_uv,
            github_token=bench.bench_config.github_token,
            use_run=True,
            skip_version_check=self._skip_version_check,
        )

    def _phase2_seed_from_image(self) -> None:
        """Phase 2 (seeded): materialize the workspace from a baked image instead of
        provisioning -- the image already carries apps (with .git), env, runtimes and
        built assets at the exact paths the mount bind exposes, so no clone /
        dependency install / asset build is needed. ``--apps`` entries are OVERRIDES
        applied on top: cloned fresh (identity = the cloned app's Python module name,
        not the repo string), replacing the baked copy or adding a new app."""
        from frappe_manager.site_manager.bench_config import AppConfig
        from frappe_manager.site_manager.modules.transport import fetch_one
        from frappe_manager.site_manager.modules.workspace_seed import materialize_workspace_from_image
        from frappe_manager.utils.docker import host_run_cp

        bench = self.bench
        image = bench.bench_config.apps_from
        # For seeded creates, create() stores the raw --apps entries (no frappe
        # auto-injection) -- they are override requests, not the bench app set.
        overrides = list(bench.bench_config.apps_list)

        self.output.change_head(f"Seeding workspace from image {image}")
        # `--apps-from` reads a workspace out of ONE image and runs no companion at all: this is a
        # mount bench, whose nginx container is fm's stock image (`compose_shape.MountShape`).
        # `fetch_image` demands a pair; that pair does not exist here, so pull just this image.
        fetch_one(bench.docker_client, image, output=self.output)
        frappe_bench_dir = host_bench_dir(bench.path)
        materialize_workspace_from_image(bench.docker_client, image, frappe_bench_dir, output=self.output)

        apps_txt = frappe_bench_dir / "sites" / "apps.txt"
        host_run_cp(image, f"{CONTAINER_SITES_DIR}/apps.txt", str(apps_txt), bench.docker_client)
        baked = [n.strip() for n in apps_txt.read_text().splitlines() if n.strip()]
        bench.bench_config.apps_list = [AppConfig.from_string(n) for n in baked]
        self.output.info(f"Seeded workspace from {image} (apps: {', '.join(baked)})")

        if overrides:
            self._apply_seed_overrides(overrides, frappe_bench_dir, baked)

        if bench.bench_config.python_version or bench.bench_config.node_version:
            # --python/--node with --apps-from: swap the copied toolchain. The
            # setup helper no-ops when the image's venv already satisfies the
            # requirement; otherwise it recreates the venv, and every app (baked +
            # overrides) is reinstalled into it (same sequence as `fm update`).
            self.output.change_head("Applying requested Python/Node versions to the seeded runtime")
            venv_recreated = bench.app_manager.setup_python_and_node_environments(
                use_run=True, recreate_python_env=True
            )
            if venv_recreated:
                self.output.change_head("Reinstalling apps into the recreated venv")
                bench.app_manager.install_apps(
                    apps_list=bench.bench_config.apps_list,
                    github_token=bench.bench_config.github_token,
                    use_uv=bench.bench_config.use_uv,
                    skip_clone=True,
                    use_run=True,
                )
                # Same obligation `fm update` meets after a rebuild: the seeded image's own
                # venv is only stashed as `env.bak` to survive `install_apps` failing, not to
                # leak forever once apps are proven in the new one.
                bench.app_manager.commit_venv_backup(use_run=True)

        self.output.change_head("Configuring common_site_config.json")
        common_site_config_data = bench.bench_config.get_commmon_site_config_data()
        bench.set_common_bench_config(common_site_config_data)
        bench.supervisor.setup_supervisor(bench.path, force=True, use_run=True)

    def _apply_seed_overrides(self, overrides: list, frappe_bench_dir, baked: list[str]) -> None:
        """Graft ``--apps`` overrides onto the seeded workspace.

        Delegates to :meth:`BenchAppManager.graft_apps` (shared with
        ``fm apps add``). Fresh bench: replaced baked copies are removed,
        not stashed. Added apps need no site handling here -- phase 6 installs
        every app in ``apps_list`` to the new site.
        """
        self.bench.app_manager.graft_apps(overrides, stash=False, use_run=True)

    def _phase3_start_and_verify_bench(self) -> None:
        """Phase 3: Start containers and verify bench server responding.

        Runs identically whether a site exists yet or not, including on a `bench_only` create
        that will never reach one this run: `verify_bench_server_responding` below already
        treats a 404 as healthy, which is exactly what a Host that resolves to no site directory
        produces (`IncorrectSitePath`, a 404, from Frappe's own site resolution) -- "no site yet"
        and "no site ever, this run" fail the same way and are accepted the same way. Only phase
        5's `is_bench_created` demands a literal `200 OK`, which is why THAT check, not this one,
        is the one skipped for `bench_only` (see `_phase5_finalize`).
        """
        bench = self.bench

        self.output.change_head("Starting bench services")
        bench.docker_client.compose.up(
            services=[],
            detach=True,
            pull="never",
            force_recreate=False,
        )

        bench.site_manager.wait_for_required_services()

        # Redis identity collision check: right beside the readiness probe above, which just
        # proved the container can dial both `[redis]` endpoints. Create-only (this method is
        # not on `fm start`/`fm restart`'s path), so a colliding pair fails the create instead
        # of producing a bench whose queue a later restore would eat. See
        # `BenchSiteManager.check_redis_identity_collision`.
        bench.site_manager.check_redis_identity_collision()

        self.verify_bench_server_responding()

    def verify_bench_server_responding(self) -> None:
        """Verify bench server is working before site creation"""
        bench = self.bench

        # An image bench's entrypoint chowns the whole baked workspace before supervisord starts,
        # and that is O(image contents) on an overlayfs copy-up: measured at 2m14s for a frappe-only
        # image, against the 30s that is ample for a mount bench, where the workspace is a bind
        # mount with nothing to copy. One number for both made `fm create --runtime image` fail
        # deterministically, every time, on a container that then came up fine a minute later.
        supervisord_retries = 600 if bench.bench_config.runtime == BenchRuntime.image else 30
        # `is_supervisord_running`'s `timeout` counts ITERATIONS, each followed by a 2s sleep, so
        # the wall clock an operator waits -- and the number quoted when it gives up -- is twice
        # the figure passed in.
        supervisord_seconds = supervisord_retries * SUPERVISORD_POLL_INTERVAL_SECONDS

        self.output.change_head("Waiting for supervisord inside the bench", limit=f"{supervisord_seconds}s")

        if not bench.supervisor.is_supervisord_running(
            timeout=supervisord_retries, interval=SUPERVISORD_POLL_INTERVAL_SECONDS
        ):
            raise Exception(
                f"Supervisord did not start within {supervisord_seconds}s. On an image bench the "
                "entrypoint prepares the baked workspace before supervisord runs, so a very large "
                f"image can outlast this; check 'fmx logs {bench.name}' for where it stopped."
            )

        max_retries = 30
        probe_seconds = max_retries * BENCH_SERVER_PROBE_POLL_INTERVAL_SECONDS
        self.output.change_head("Verifying bench server is responding", limit=f"{probe_seconds}s")

        last_seen = "nothing"
        for i in range(max_retries):
            try:
                result = bench.docker_client.compose.exec(
                    service="frappe",
                    # --max-time: a server that accepts and never answers (deadlocked, frozen) is a failure, not a hang.
                    command='curl -s -o /dev/null --max-time 5 -w "%{http_code}" http://localhost:80',
                    user="frappe",
                    stream=False,
                    expected_failure=True,
                    exec_timeout=BENCH_SERVER_PROBE_EXEC_TIMEOUT_SECONDS,
                )
                status_code = "".join(result.stdout).strip()

                if status_code.isdigit() and 200 <= int(status_code) < 500:
                    # Any answer the application itself produced proves gunicorn is up, which is
                    # everything this check claims to verify. 404 is the COMMON case: at this
                    # point in every create the named site's directory does not exist yet -- or,
                    # on `bench_only`, never will -- so this Host-less request resolves to a site
                    # Frappe cannot find. 301 is equally normal on an existing bench: a
                    # logged-out visitor to `/` is redirected to `/login` whenever the home page
                    # is the desk, which used to fail this check for 60s and report a healthy
                    # bench as "not being served" (measured on a 1.0.0 upgrade). 5xx stays a
                    # failure -- the process answered, but with its own collapse -- and so does
                    # curl's 000, which means nothing accepted the connection at all.
                    self.output.print("Bench server is responding correctly")
                    self.output.info(f"gunicorn answered {status_code} on attempt {i + 1}")
                    return

            except Exception as e:
                last_seen = f"error: {e}"
                self.logger.debug(f"Bench server check attempt {i + 1}: {e}")
            else:
                last_seen = f"HTTP {status_code}" if status_code else "no response"

            if i < max_retries - 1:
                time.sleep(BENCH_SERVER_PROBE_POLL_INTERVAL_SECONDS)

        # "Not responding" covered refused, 502 and timeout alike; the last observation decides
        # whether to raise the startup timeout or go read the app's logs.
        raise Exception(f"Bench server not responding after {probe_seconds} seconds (last: {last_seen})")

    def verify_site_reachable_through_nginx(self) -> None:
        """Verify the site answers THROUGH the bench nginx, not just inside the app container.

        ``verify_bench_server_responding`` above asks gunicorn about itself, so it cannot see the
        proxy in front of it. Two real outages exited 0 behind that blind spot: nginx left stopped
        while web containers were restarted, and nginx still proxying to the addresses its
        upstreams had before they were recreated. In both the app answered 200 from inside its own
        container while every request from outside failed, for as long as it was left.

        Probed from the frappe container because it has curl and shares the bench network, with
        the site's Host header so nginx routes it like real traffic. 404 counts (a bench whose
        site is not created yet) and so does 401 (basic auth in front of it): both prove nginx is
        up, resolved its upstream and got an answer, which is the whole claim. So does a 301: a
        bench whose home page is the desk redirects a logged-out `/` to `/login`, and rejecting
        that reported a serving site as one nothing was in front of. A 5xx is NOT accepted --
        nginx's own 502 (no upstream) and its maintenance 503 both land there, and neither
        proves the chain this exists to prove.
        """
        bench = self.bench
        self.output.change_head("Verifying the site answers through nginx", limit="30s")

        for attempt in range(15):
            try:
                result = bench.docker_client.compose.exec(
                    service="frappe",
                    command=(
                        'curl -s -o /dev/null --max-time 10 -w "%{http_code}" '
                        f'-H "Host: {bench.site_name}" http://nginx:80'
                    ),
                    user="frappe",
                    stream=False,
                    expected_failure=True,
                )
                code = "".join(result.stdout).strip()
                if code.isdigit() and 200 <= int(code) < 500:
                    self.output.print("Site is reachable through nginx")
                    self.output.info(f"nginx answered {code} for Host {bench.site_name} on attempt {attempt + 1}")
                    return
            except Exception as e:
                self.logger.debug(f"nginx reachability attempt {attempt + 1}: {e}")
            if attempt < 14:
                time.sleep(2)

        raise Exception(
            f"the bench nginx did not serve {bench.site_name} after 30 seconds: the app may be "
            f"running while nothing in front of it is"
        )

    def verify_site_serving(self, *, check_bench_server: bool = True) -> None:
        """The app answering inside its own container cannot see an nginx that is down or holds
        old addresses, so the site is also asked for through the bench nginx. `check_bench_server`
        is False for a caller that never touched the web containers."""
        if check_bench_server:
            self.verify_bench_server_responding()
        self.verify_site_reachable_through_nginx()

    def confirm_proxy_serving(self) -> None:
        """Warn (never raise) unless the SHARED front proxy (`fm_nginx-proxy`) already lists the
        bench's own nginx container -- `verify_site_serving`/`is_bench_created` above only ever
        curl INSIDE the bench's own containers, so a docker-gen render still catching up on the
        bench's own nginx IP (the same debounce `deploy_orchestrator._wait_for_proxy_ip` polls
        for during a rolling swap) was invisible: the bench reported served while nothing from
        outside reached it yet. The bench IS up either way, so a slow render warns, not fails.
        Scoped to `bench.site_name`'s OWN upstream block, not a whole-file search: the proxy is
        SHARED across every bench it fronts, so an unscoped ``ip in config_text`` can be
        satisfied by an entirely different bench's live address."""
        bench = self.bench
        self.output.change_head(
            "Waiting for the shared proxy to route the bench", limit=f"{int(PROXY_SERVE_CONFIRM_DEADLINE)}s"
        )
        nginx_container = bench.compose_file_manager.get_container_names().get("nginx")
        ip = container_network_ip(bench.docker_client, nginx_container) if nginx_container else None
        if not ip or not wait_for_proxy_upstream_ip(
            bench.site_name, ip, present=True, deadline=PROXY_SERVE_CONFIRM_DEADLINE
        ):
            self._warn_proxy_not_serving()

    def confirm_proxy_serving_domains(self, domains: list[str]) -> None:
        """Warn (never raise) unless the SHARED front proxy's rendered config already has a LIVE
        upstream member for every one of ``domains`` -- `domain add` force-recreates the bench
        nginx container to pick up the new `VIRTUAL_HOST`, and docker-gen can write the header
        comment for a brand new alias before the recreated container has an IP on the frontend
        network, leaving an empty upstream that answers every request 502. Checking for the
        comment alone (`wait_for_proxy_text`) would report success for exactly that domain;
        `wait_for_proxy_upstream_live` waits for an actual `server host:port;` line instead."""
        self.output.change_head(
            "Waiting for the shared proxy to route the new domain(s)",
            limit=f"{int(PROXY_SERVE_CONFIRM_DEADLINE)}s",
        )
        if not wait_for_proxy_upstream_live(domains, deadline=PROXY_SERVE_CONFIRM_DEADLINE):
            self._warn_proxy_not_serving()

    def confirm_proxy_serving_certificate(self, domain: str) -> None:
        """Warn (never raise) unless the SHARED front proxy's rendered config already serves
        HTTPS for ``domain`` -- `ssl add` places the certificate on disk and HUPs docker-gen to
        re-render (`NginxController.reload`), but never replaces the bench's own nginx container,
        so `confirm_proxy_serving`'s IP check proves nothing about whether the NEW certificate is
        actually live yet."""
        self.output.change_head(
            f"Waiting for the shared proxy to serve the new certificate for {domain}",
            limit=f"{int(PROXY_SERVE_CONFIRM_DEADLINE)}s",
        )
        marker = f"ssl_certificate /etc/nginx/certs/{domain}.crt;"
        if not wait_for_proxy_text(marker, deadline=PROXY_SERVE_CONFIRM_DEADLINE):
            self._warn_proxy_not_serving()

    def _warn_proxy_not_serving(self) -> None:
        self.output.warning(
            f"{self.bench.name} is running, but the proxy is not serving it yet: "
            f"run `fmx info {self.bench.name}` to check"
        )

    def _phase4_create_site(self) -> None:
        """Phase 4: Create empty site (no apps installed yet)

        Provisioning an external schema happens HERE and not at probe time. Phases 2 and 3 take
        minutes, and a failure in either would otherwise strand a schema and a login on a server
        fm cannot clean up on any later run. The cost of the split is that the probe's emptiness
        verdict is minutes stale by now, so it is re-checked immediately before the write, which
        is the check standing between `--force` and someone's data.
        """
        bench = self.bench

        if self._attaching:
            self._attach_existing_site()
            bench.sync_bench_config_configuration()
            return

        if self._external_flow is not None:
            self._recheck_external_schema()

        if self._external_flow is db_probe.Flow.provision:
            self._provision_external_schema()

        self.output.change_head(f"Creating bench site {bench.site_name}")
        bench.site_manager.create_bench_site()

        bench.set_bench_site_config(bench.site_name, {"admin_password": bench.bench_config.admin_pass})
        bench.sync_bench_config_configuration()


    @property
    def _attaching(self) -> bool:
        """True once the gate has decided this create attaches to an existing Frappe site.

        Every skip attach needs hangs off this one predicate, evaluated at the call site: no
        `bench new-site` command is constructed anywhere on that path, and phase 6 is not called.
        Neither is a flag checked inside those code paths, because a flag saying "do not destroy
        the data" is not a safety mechanism. `bootstrap_database` runs OUTSIDE `new-site`'s
        `if setup:` block, so `--no-setup-db` does not skip it, and it opens with a
        `DROP TABLE IF EXISTS` per core doctype: there is no shape of that command which is safe
        against a schema that already holds a site.
        """
        return self._external_flow is db_probe.Flow.attach

    def _external_database(self, site: str | None = None) -> DatabaseConfig:
        """The `[database."<site>"]` entry driving this create. Only called once the gate ran.

        `site` defaults to the bench's own, which is every call from the create pipeline; a
        site-add (`_add_site_to_bench`, commands/create.py) names the new one and every lookup
        below has to follow it rather than the bench's primary site.
        """
        site = site or self.bench.site_name
        database = self.bench.bench_config.get_database_config(site)
        if database is None:
            raise BenchOperationException(
                self.bench.name,
                "the external database configuration for this site went missing mid-create.",
            )
        return database

    def _external_database_gate(self, site: str | None = None) -> None:
        """Stage one of the database preflight, the flow decision, and the per-site config file.

        Returns immediately when this site has no `[database]` entry, which is every bench on the
        `mariadb` container: that create runs exactly the phases it has always run, in the same
        order, and never opens a probe connection.

        Why it sits between phase 1 and phase 2. The compose file exists by now, so the probe
        reaches the server through `compose run --rm` on the bench's REAL networks rather than
        the default bridge, and a preflight that passes from the wrong network is the worst kind
        of preflight. Phase 1 has written nothing but directories and that compose file, both of
        which `_handle_creation_failure` already cleans up. And everything expensive -- cloning
        apps, installing dependencies, building assets, fetching the app image -- is still ahead,
        which is the entire reason to probe here rather than at the first connection.

        Why the `mariadb` client. It is all that exists in the image at this moment. The
        container's `python` resolves to the uv default interpreter and `pymysql` lives in
        `env/`, both of which phase 2 creates, and the image runtime has no phase 2 at all. That
        is not a compromise either: the CLI is the stack Frappe shells out to for the initial SQL
        import, for restores and for dumps, and it is the half that needs the option file.

        `site` defaults to the bench's own; `_add_site_to_bench` passes the site being added, so
        every path below -- the TLS install, the probe, the written `site_config.json` -- follows
        it instead of the bench's primary site.
        """
        bench = self.bench
        config = bench.bench_config
        site = site or bench.site_name
        database = config.get_database_config(site)

        if database is None:
            return

        mysql_home = None
        if database.ca:
            self.output.change_head("Installing the database CA")
            db_tls.install_site_ca(bench.path, site, Path(database.ca))
            mysql_home = db_tls.site_mysql_home(site)
            self.output.info(f"Installed {database.ca} for {site} and refreshed the CA bundle")

        attach = config.attach_existing_site
        # Only a password the OPERATOR supplied can be authenticated. On the provisioning path fm
        # mints one for a login that does not exist yet, and offering it to the probe would both
        # fail the credentials check and suppress the refusal that catches a pre-existing login
        # whose password fm does not know.
        site_password = None if config.db_password_generated else config.db_password

        self.output.change_head(f"Probing {database.host}:{database.resolved_port} from the bench container")
        if database.type is DatabaseEngine.postgres:
            # A different client, different failure vocabulary and different checks -- see
            # `db_probe_postgres`. The admin credentials are the ones that log in, because Postgres
            # has no anonymous connection and the site's own role does not exist yet.
            result = db_probe_postgres.probe_stage_one(
                self._probe_runner(use_run=True),
                host=database.host,
                port=database.resolved_port,
                user=config.db_admin_user or database.login_user,
                password=config.db_admin_password or site_password,
                dbname=database.name,
                site_login=database.login_user,
                sslrootcert=database.ca,
            )
        else:
            result = db_probe.probe_stage_one(
                self._probe_runner(use_run=True),
                host=database.host,
                port=database.resolved_port,
                admin_user=config.db_admin_user,
                admin_password=config.db_admin_password,
                site_user=database.login_user,
                site_password=site_password,
                schema=database.name,
                mysql_home=mysql_home,
                bench_apps=tuple(app.name for app in config.apps_list),
                attach=attach,
            )
        self._report_probe_checks(result)

        decision = db_probe.decide_flow(
            result,
            attach=attach,
            credentials=db_probe.CredentialInputs(
                site_password_given=site_password is not None,
                admin_given=bool(config.db_admin_user and config.db_admin_password),
                db_name=database.name,
                db_user=database.user,
            ),
            schema=database.name,
            host=database.host,
        )
        if decision.refused:
            raise BenchOperationException(bench.name, decision.message, suggestions=list(decision.suggestions))

        self._external_flow = decision.flow
        self.output.print(decision.message)

        # The only per-site config source Frappe reads, and it has to exist before anything
        # connects, because TLS has no CLI flag. Phase 4's direct `setup_database` call reads its
        # `db_ssl_*` keys and `rds_db` like any other connection, which is the whole reason
        # provisioning is a direct call rather than `new-site --db-root-username`. `rds_db` goes
        # in only on the provisioning path: `grant_all_privileges` is the single thing in Frappe
        # that reads it and only `setup_database` reaches it, so on adopt-empty or attach the key
        # would imply behaviour it does not have.
        self.output.change_head(f"Writing sites/{site}/site_config.json")
        bench.create_bench_site_config(
            config.get_site_config_data(site, provisioning=decision.flow is db_probe.Flow.provision),
            site=site,
        )
        blocks.fact(self.output, "Wrote", f"sites/{site}/site_config.json")

        if self._attaching:
            self._disable_migrate_for_attach()
            self._report_attach_warnings()

    def prepare_site_database(self, site: str) -> None:
        """External-database preflight for a site added to an existing bench.

        `_add_site_to_bench` (commands/create.py) calls this instead of inlining
        `_phase4_create_site`'s sequence: that method's tail (`set_bench_site_config` with the
        admin password, `sync_bench_config_configuration`'s supervisor restart) is bench-wide and
        primary-site shaped, and running it on every site-add would restart the bench's frappe
        server for sites that never asked for one. This covers only the database half: the gate,
        the immediately-before-write recheck, and provisioning when the gate decided to.

        A no-op when `site` has no `[database]` entry: fm's own server provisions the schema
        itself, the way `bench new-site` always has.
        """
        self._external_database_gate(site=site)
        if self._attaching:
            # The CLI refuses `--attach-existing-site` on `fm create BENCH/SITE`
            # (`_refuse_unhonoured_site_flags`) precisely so this is never reached: attach records
            # the attached site as the bench's default and skips its app install, both of which
            # only make sense for a bench's first site.
            raise BenchOperationException(
                self.bench.name,
                f"attaching {site} to an existing database is not supported when adding a site to "
                "a bench that already exists.",
            )
        if self._external_flow is not None:
            self._recheck_external_schema(site=site)
        if self._external_flow is db_probe.Flow.provision:
            self._provision_external_schema(site=site)

    def _probe_runner(self, *, use_run: bool) -> db_probe.Runner:
        """Run one probe command in the bench container and hand back its combined output.

        `use_run` picks `compose run --rm` over `exec`. Stage one happens between phase 1 and
        phase 2, when no container is up, and going through the bench's own compose service is
        what puts the probe on the bench's real networks. Stage two runs in phase 4, where the
        containers are already up and an exec is both cheaper and closer to how the site runs.

        The command is `shlex.quote`d rather than concatenated into the shell string: both
        `compose.run` and `compose.exec` shlex-split what they are handed, and every probe
        command carries quotes of its own (the SQL, the python source), so quoting is the only
        thing that survives the round trip intact.

        A non-zero exit is answered with the output rather than an exception, because the
        client's own `ERROR <code> (…)` line is where the entire diagnosis lives and `db_probe`
        parses it.
        """
        bench = self.bench
        # `env/bin` first so a bare `python` is the interpreter the site itself runs, the only one
        # carrying pymysql; the image's `python` is the uv default and has no database driver.
        # Harmless before the venv exists, since stage one runs no python at all.
        prefix = f"export PATH={BENCH_VENV_BIN}:$PATH; "

        def run(command: str) -> str:
            wrapped = f"/bin/bash -c {shlex.quote(prefix + command)}"
            try:
                if use_run:
                    output = cast(
                        "SubprocessOutput",
                        bench.docker_client.compose.run(
                            service="frappe",
                            command=wrapped,
                            rm=True,
                            entrypoint="/exec-entrypoint.sh",
                            stream=False,
                            expected_failure=True,
                        ),
                    )
                else:
                    output = cast(
                        "SubprocessOutput",
                        bench.docker_client.compose.exec(
                            service="frappe",
                            command=wrapped,
                            user="frappe",
                            workdir=CONTAINER_BENCH_DIR,
                            stream=False,
                            expected_failure=True,
                        ),
                    )
            except DockerException as e:
                return _strip_compose_noise(e.output.combined) if e.output else str(e)
            return _strip_compose_noise(output.combined)

        return run

    def _report_probe_checks(self, result: db_probe.ProbeResult) -> None:
        """Print every check individually, which is the point of running a preflight at all.

        One pass/fail verdict hides which of a dozen independent things is wrong, and nearly all
        of them are separately actionable: a server setting, a missing grant, a CA that does not
        verify, a certificate that cannot name the endpoint. Failures are not raised from here;
        `decide_flow` folds them into one refusal so the operator reads the decision in the
        probe's own words rather than fm's paraphrase.
        """
        for check in result.checks:
            if check.status is db_probe.CheckStatus.fail:
                self.output.display_error(f"{check.name}: {check.detail}")
            elif check.status is db_probe.CheckStatus.warn:
                self.output.warning(f"{check.name}: {check.detail}")
            else:
                self.output.info(f"{check.name}: {check.detail}")

    def _report_attach_warnings(self) -> None:
        """The two attach warnings the probe cannot collect, because they are not about the server.

        App parity and files-on-disk come out of `probe_stage_one` and were already printed, one
        per line, by `_report_probe_checks`. These two are facts about fm's own state: whether an
        encryption key was handed over, and whether another bench fm manages already points at
        this schema.

        None of them refuse. Attach writes nothing to the database, so every one is recoverable
        afterwards, and a create command has no business interrogating someone's data to
        second-guess them about it.
        """
        bench = self.bench
        database = self._external_database()

        if not bench.bench_config.encryption_key:
            self.output.warning(
                "no encryption key provided; if this database holds encrypted secrets (mail"
                " passwords, OAuth secrets, API tokens) Frappe will mint a new key on first use"
                " and those values will not be readable. Hashed login passwords are unaffected:"
                " they are stored key-independently."
            )

        for other in self._benches_sharing_schema(database):
            self.output.warning(
                f"bench {other} already points at {database.name} on {database.host}. Frappe"
                " prefixes its redis keys with db_name and not with the site name, so two benches"
                " on one schema share cache keys, and a restore calling delete_keys('') on either"
                " clears the other one too."
            )

    def _benches_sharing_schema(self, database: DatabaseConfig) -> list[str]:
        """Other benches fm manages whose site already points at this schema on this host."""
        from frappe_manager import CLI_BENCHES_DIRECTORY

        sharing: list[str] = []
        if not CLI_BENCHES_DIRECTORY.is_dir():
            return sharing

        for bench_dir in sorted(CLI_BENCHES_DIRECTORY.iterdir()):
            if not bench_dir.is_dir() or bench_dir.name == self.bench.name:
                continue
            sites_dir = host_bench_dir(bench_dir) / "sites"
            for site_config_path in sites_dir.glob("*/site_config.json"):
                try:
                    site_config = json.loads(site_config_path.read_text())
                except (OSError, ValueError) as e:
                    self.logger.debug(f"{bench_dir.name}: unreadable site config {site_config_path}: {e}")
                    continue
                if site_config.get("db_name") == database.name and site_config.get("db_host") == database.host:
                    sharing.append(bench_dir.name)
                    break
        return sharing

    def _recheck_external_schema(self, site: str | None = None) -> None:
        """Re-take the emptiness verdict immediately before phase 4 writes anything.

        The probe's answer is minutes stale by now: phases 2 and 3 sit in between and both take
        real time. This is the check standing between `--force` and someone's data, so it is
        deliberately re-run against the server rather than remembered from the gate.

        Which stack it runs on follows from which login exists. On the adopt-empty path the site
        login is already on the server, so stage two runs: pymysql out of the bench venv, reading
        the exact `db_ssl_*` shapes from the site file, which is the exact driver and config the
        site will use, and a probe that exercises only one of the two stacks can pass while the
        create fails. On the provisioning path that login does not exist yet, so stage one
        re-runs with the admin credentials instead, and Frappe's own `setup_database` connection
        moments later is the driver-level check there.

        `site` defaults to the bench's own; see `_external_database`.
        """
        bench = self.bench
        config = bench.bench_config
        site = site or bench.site_name
        database = self._external_database(site)

        self.output.change_head(f"Re-checking schema {database.name} on {database.host}")

        if database.type is DatabaseEngine.postgres:
            # Stage one again, both flows. There is no postgres stage two yet: that one connects
            # with the driver the site will use, and psycopg2 is not in the bench env. Re-running
            # stage one still answers the question this step exists for -- has the database changed
            # since the preflight -- through the client that is actually installed.
            result = db_probe_postgres.probe_stage_one(
                self._probe_runner(use_run=False),
                host=database.host,
                port=database.resolved_port,
                user=config.db_admin_user or database.login_user,
                password=config.db_admin_password,
                dbname=database.name,
                site_login=database.login_user,
                sslrootcert=database.ca,
            )
        elif self._external_flow is db_probe.Flow.provision:
            result = db_probe.probe_stage_one(
                self._probe_runner(use_run=False),
                host=database.host,
                port=database.resolved_port,
                admin_user=config.db_admin_user,
                admin_password=config.db_admin_password,
                site_user=database.login_user,
                schema=database.name,
                mysql_home=db_tls.site_mysql_home(site) if database.ca else None,
            )
        else:
            result = db_probe.probe_stage_two(
                self._probe_runner(use_run=False),
                site=site,
                schema=database.name,
            )

        self._report_probe_checks(result)

        decision = db_probe.decide_flow(result, attach=False, schema=database.name, host=database.host)
        if decision.refused or decision.flow is not self._external_flow:
            raise BenchOperationException(
                bench.name,
                "the external schema is no longer what the preflight found minutes ago, so fmx"
                f" stopped before writing anything to it. {decision.message}",
            )

    def _provision_external_schema(self, site: str | None = None) -> None:
        """Have Frappe create the schema, the login and the grant, under the advisory lock.

        fm issues no SQL of its own here. `provision_external_schema` calls Frappe's
        `setup_database` directly, so Frappe keeps ownership of the `CREATE USER` dialect and the
        privilege list it already maintains, and it takes `GET_LOCK('fm:create:<schema>', 0)` on
        the very connection that provisions. That is what closes the window the re-check above
        only narrows: two operators, or two `fm create` runs, can otherwise both read "absent"
        and both proceed. The admin password travels on the container's stdin and never reaches a
        flag, a file or a process listing.

        `site` defaults to the bench's own; see `_external_database`.
        """
        bench = self.bench
        config = bench.bench_config
        site = site or bench.site_name
        database = self._external_database(site)

        if not config.db_admin_user or not config.db_admin_password:
            raise BenchOperationException(
                bench.name,
                f"schema {database.name!r} does not exist on {database.host} and no admin"
                " credentials were supplied, so fmx has nothing to create it with. Pass"
                " --db-admin-user together with --db-admin-password, or point --db-name at a"
                " schema that already exists.",
            )

        self.output.change_head(f"Provisioning schema {database.name} on {database.host}")
        bench.site_manager.provision_external_schema(
            admin_user=config.db_admin_user,
            admin_password=config.db_admin_password,
            site=site,
        )
        # Only from here does a later failure have something to offer to undo.
        self._provisioned = database
        self.output.effect(f"Frappe created schema {database.name} and login {database.login_user} on {database.host}")

    def _attach_existing_site(self) -> None:
        """Build the site directory around a database that already holds a Frappe site.

        A Frappe site is a directory plus a database. The database is already there, tables and
        all, so the only thing missing is the directory, and `create_site_dirs` calls Frappe's
        own `make_site_dirs` to make it: the layout stays authoritative instead of five paths fm
        hardcodes, and it runs as the container user so the ownership is right.

        No `bench new-site` in any form, no bootstrap, no migrate, no install-app. Attach
        performs zero writes to the database and the schema is left exactly as found.

        `admin_password` is deliberately not written into `site_config.json` the way the normal
        path writes it: fm did not set this site's Administrator password and recording one would
        make `fm info` report a password that does not open the site.
        """
        bench = self.bench
        database = self._external_database()

        self.output.change_head(f"Attaching {bench.name} to the existing site in {database.name}")
        bench.site_manager.create_site_dirs(bench.site_name)
        self.output.effect(
            f"Created site dirs for {bench.site_name}; nothing written to {database.name} on {database.host}"
        )

        # Attach never calls `create_bench_site` -- it wraps `new-site`/`bootstrap_database`, which DROPs
        # core tables, exactly what attach must not do -- so it never gets `default_site` set for free like
        # every other path. Safe to set it here: attach's schema already holds real tables and phase 4 has
        # already run, unlike phase 1, where setting it early 500s a provisioning create.
        #
        # Only when the bench HAS no default. `_add_site_to_bench` passes `set_default=False`, so every
        # other way of adding a site leaves the existing default alone; attach wrote it unconditionally,
        # which would silently repoint a bench already serving other sites at the one just attached.
        # `--default-site` is how an operator asks for that on purpose.
        if read_default_site(bench.path) is None or self.bench.bench_config.set_default_site:
            bench.set_common_bench_config({"default_site": bench.site_name})
            self.output.info(f"Recorded {bench.site_name} as the bench's default site")

    def _disable_migrate_for_attach(self) -> None:
        """Turn `[switch].migrate` off as soon as the attach decision is made.

        This is what keeps attach's promise PAST the create. The key already exists and already
        has a reader, so no provenance field is needed: `false` short-circuits the `"auto"` probe,
        `schema_step` becomes false, and the maintenance window and the pre-migrate dump fall away
        with it, which also makes the minimal-downtime rolling swap eligible. Left at its `True`
        default, `fm switch` would migrate data that predates fm, against an app set the parity
        check only warns about.

        It is written here, beside the site file, rather than after the pipeline. It is a setting,
        not a record of completion, and a create that dies in a later phase still leaves the
        bench directory and its `[database]` entry on disk. Writing it last meant a phase-5
        failure produced exactly the bench this flag exists to protect: attached to someone's
        data, with migrate still on. Measured, not hypothetical.
        """
        bench = self.bench
        # Guarded reconstruction, not the unconditional-replace hazard: `SwitchConfig(migrate=False)`
        # only runs when `switch` is None, i.e. there was no `[switch]` table to lose in the first
        # place (`import_from_toml` builds `switch` via `SwitchConfig(**dict(data["switch"]))` when
        # the table is present, so None means genuinely absent, not "loaded but empty"). When a
        # `[switch]` table WAS loaded, the else branch mutates that same instance's `.migrate`
        # field in place, so both any stray key retained on it and every other operator-set field
        # (migrate_timeout, backup_db, ...) ride along unchanged into the save below.
        if bench.bench_config.switch is None:
            bench.bench_config.switch = SwitchConfig(migrate=False)
        else:
            bench.bench_config.switch.migrate = False
        bench.save_bench_config()
        self.output.effect("Wrote \\[switch].migrate = false to bench_config.toml")

    def _skip_phase6_for_attach(self) -> bool:
        """Phase 6 does not run on attach.

        `_phase6_install_apps` writes to the database (`bench install-app`, one call per app),
        which is the one thing attach promises not to do, so it is never called. Returns True in
        place of phase 6's success flag: nothing ran, so nothing failed, and the bench is
        complete. Supervisor, the nginx site map and the workers are unaffected.
        """
        bench = self.bench

        self.output.change_head("Skipping app installation and bench migrate")
        self.output.print(
            "Attached site: phase 6 is skipped entirely, because bench install-app and bench"
            " migrate both write to the database. If the schema does need reconciling against"
            f" this bench's apps, that is yours to run when you choose: fmx shell {bench.name},"
            f" then bench --site {bench.site_name} migrate."
        )

        return True

    def _offer_to_drop_provisioned_schema(self) -> None:
        """Offer to undo the one thing this run created on a server fm does not own.

        Reachable only when THIS run provisioned: fm still holds the admin credentials in memory
        and knows the schema was absent seconds before it created it, so it can name exactly what
        it made. Prompted, never automatic, and never on a later invocation, which holds neither
        the credentials nor the knowledge. Declining is the default and the non-interactive
        answer, and it leaves the schema in place for the create to simply be re-run.

        The drop goes through Frappe's own `DbManager`, the same way the provisioning went
        through Frappe's own `setup_database`, so fm still authors no SQL and the admin password
        still travels only on stdin. It runs before `remove_bench`, which takes the compose file
        and the container with it.
        """
        database = self._provisioned
        if database is None:
            return
        # One offer per run, whatever else fails on the way out.
        self._provisioned = None

        bench = self.bench
        admin_user = bench.bench_config.db_admin_user
        admin_password = bench.bench_config.db_admin_password
        if not admin_user or not admin_password:
            return

        # A decision, not a permission: dropping a schema changes WHAT happens, so it gets its
        # own flag and `--yes` must never answer it. Unset, we still ask.
        if self._drop_provisioned_db is not None:
            answer = "yes" if self._drop_provisioned_db else "no"
        else:
            self.output.stop()
            answer = self.output.prompt_ask(
                prompt=(
                    f"This run created schema '{database.name}' and login '{database.login_user}'@'%' on"
                    f" '{database.host}'. Neither existed when it started. Drop them?"
                ),
                choices=["yes", "no"],
                default="no",
                required_flag="--drop-provisioned-db or --keep-provisioned-db",
            )
        if answer != "yes":
            self.output.effect(f"Left schema {database.name} on {database.host} exactly as it is", changed=False)
            return

        from frappe_manager.site_manager.modules.bench_site import BENCH_PYTHON

        script = "\n".join(
            [
                "import sys",
                "import frappe",
                f'frappe.init({json.dumps(bench.site_name)}, sites_path=".")',
                f"frappe.flags.root_login = {json.dumps(admin_user)}",
                "frappe.flags.root_password = sys.stdin.readline().strip()",
                'frappe.local.session = frappe._dict({"user": "Administrator"})',
                "from frappe.database.mariadb.setup_db import get_root_connection",
                "from frappe.database.db_manager import DbManager",
                "manager = DbManager(get_root_connection())",
                f"manager.drop_database({json.dumps(database.name)})",
                f'manager.delete_user({json.dumps(database.login_user)}, "%")',
            ],
        )

        try:
            bench.site_manager._container_exec_argv(
                [BENCH_PYTHON, "-c", script],
                stdin_data=f"{admin_password}\n",
                workdir=CONTAINER_SITES_DIR,
            )
        except Exception as e:
            self.output.display_error(
                f"Could not drop schema {database.name} on {database.host}: {e}. It is still"
                " there, and fmx will not hold the admin credentials on any later run, so this"
                " one is yours to clean up by hand."
            )
            return

        self.output.effect(f"Dropped schema {database.name} and login {database.login_user} on {database.host}")

    def _phase5_finalize(self, *, bench_only: bool = False) -> None:
        """Phase 5: Finalize bench infrastructure.

        `bench_only` skips only the final web verification below. Workers, the upload limit and
        the HSTS override all run unconditionally: `apply_upload_limit`/`apply_hsts` already
        no-op gracefully when there is no site config or domain yet (see their own docstrings),
        which is exactly the site-less shape a bench-only create leaves them in.
        """
        bench = self.bench

        self.output.change_head("Configuring bench workers")
        bench.sync_workers_compose(
            force_recreate=True,
            setup_supervisor=False,
            start=bench.bench_config.runtime != BenchRuntime.image,
        )
        self.output.info("Configured bench workers")

        # A site's site_config.json and the proxy vhost can both take the limit once one exists,
        # the proxy vhost can take the HSTS override too, and every domain gets the upstream-retry
        # fragment regardless. Without this a new bench advertised its configured upload_limit and
        # hsts while nginx served its own 1M default and the bench's own hardcoded STS header
        # unstripped, and a removed peer's address hung for nginx's 60s connect default instead of
        # retrying, so all three only became true after an unrelated `fm start` or (upload limit
        # only) `fm update --upload-limit`.
        self.output.change_head("Applying upload size limit")
        bench.apply_upload_limit()
        self.output.info(f"Applied upload size limit ({bench.bench_config.upload_limit})")
        bench.apply_hsts()
        bench.apply_proxy_retry()

        from datetime import datetime

        from frappe_manager.migration_manager.version import Version
        from frappe_manager.site_manager.bench_config import SchemaState
        from frappe_manager.utils.helpers import get_current_fm_version

        current_fm_version = Version(get_current_fm_version())
        version = str(current_fm_version.version)
        last_migration_date = datetime.now().isoformat()
        if bench.bench_config.schema_state is not None:
            # Mutate the loaded instance rather than rebuilding it: SchemaState is
            # extra="allow", so a stray key already retained inside [schema]
            # only survives this call if it stays on the SAME instance the config load
            # returned. A fresh SchemaState(version=..., last_migration_date=...)
            # here would construct without the stray kwarg and silently drop it on every
            # bench creation/finalize that reaches this phase. Same pattern as
            # bench_migration_state.py's set_bench_migration_version.
            bench.bench_config.schema_state.version = version
            bench.bench_config.schema_state.last_migration_date = last_migration_date
        else:
            bench.bench_config.schema_state = SchemaState(
                version=version,
                last_migration_date=last_migration_date,
            )

        # The site (if any) now exists and is recorded: the kill window `[site_creation]` exists
        # for is closed, whether or not apps (phase 6, after this) finish installing.
        bench.bench_config.site_creation = None
        bench.save_bench_config()

        self.output.change_head("Verifying bench infrastructure")
        # `is_bench_created` demands a literal `HTTP/1.1 200 OK` -- a served homepage -- which
        # only exists once phase 4 has created a site; unlike phase 3's probe (see its
        # docstring), this one does NOT already tolerate a site-less bench. There is nothing new
        # to verify here for one either: phase 3 already confirmed supervisord is up and the
        # containers are answering, which is the only "bench infrastructure" a site-less bench
        # has.
        if not bench_only and not bench.is_bench_created():
            raise Exception("Bench site is inactive or unresponsive.")

        # `is_bench_created`/phase 3's probe only ever curl INSIDE the bench's own containers, so
        # neither sees a SHARED front proxy (`fm_nginx-proxy`) that has not re-rendered its vhost
        # config onto the bench's own nginx IP yet -- `create` used to report success while the
        # site was unreachable from outside until that render caught up.
        if not bench_only:
            self.confirm_proxy_serving()

        self.logger.info(f"{bench.name}: bench infrastructure verified and ready")

    def _phase6_install_apps(self) -> bool:
        """Phase 6: Install apps to site with graceful failure handling.

        No `bench migrate` after the loop: on a fresh site `install-app` already applies every
        patch for that app (Frappe stamps a freshly installed app's patches as already-run
        instead of replaying them), syncs its doctypes/fixtures/customizations/dashboards/jobs,
        and runs its `after_install` hook. `migrate`'s extra work past that -- `before_migrate`/
        `after_migrate` hooks, the search-index rebuild, `touched_tables.json` -- is written for
        an UPGRADE, where those hooks check for stale state that a brand-new site never has,
        so it is a same-result rerun here, not a second correctness step. Measured: dropping it
        leaves `list-apps`, `tabPatch Log`/`tabDocType`/`tabDefaultValue`/
        `tabInstalled Application` row counts and login identical between a create that ran it
        and one that didn't, on both Frappe v15 and v16. The one real difference on v15 --
        `sites/<site>/indexes/web_routes` does not exist until something builds it -- is not a
        gap either: `frappe.website.website_generator.WebsiteGenerator.on_change` queues an
        incremental index update on every save of a published page, unconditionally, so the first
        web page an operator publishes builds the index without ever running `migrate`.

        Returns:
            True if apps installed successfully, False if failed
        """
        bench = self.bench

        self.output.change_head("Installing apps to site")

        try:
            bench.app_manager.install_apps_to_site()
        except Exception as e:
            from frappe_manager import CLI_DIR
            from frappe_manager.utils.helpers import capture_and_format_exception

            self.logger.error(f"{bench.name}: App installation to site failed: {e}\n{capture_and_format_exception()}")

            self.output.stop()
            self.output.warning(
                "App Installation Failed\n\n"
                f"Error: {e}\n\n"
                "Good News: The bench is configured correctly and running!\n"
                "- Containers are healthy ✓\n"
                "- Site created ✓\n"
                "- Workers configured ✓\n"
                "- All apps available at bench level ✓\n\n"
                "What happened?\n"
                "Some apps failed to install in the site. This is usually due to:\n"
                "- App dependency conflicts\n"
                "- Database migration errors\n"
                "- Missing Python packages\n\n"
                "How to fix:\n"
                f"1. Shell into the bench: fmx shell {bench.name}\n"
                "2. Install apps manually:\n"
                f"   bench --site {bench.site_name} install-app <app_name>\n"
                "3. Check logs for specific errors:\n"
                f"   fmx logs {bench.name} -f\n\n"
                f"📋 Check detailed logs at: {CLI_DIR / 'logs' / 'fm.log'}\n",
            )
            return False
        else:
            self.output.info("Apps installed")
            return True

    def _report_bench_only_created(self) -> None:
        """The bench-only tail, shared by both runtimes.

        Phase 2 (or its seed/image equivalent) and phase 5 already did the real work: the
        workspace or image, the containers, the migration stamp and the config save are all in
        place by the time this runs. What is left is only the message -- `_report_created_bench`
        assumes a site (it offers to tear the bench down when phase 6's apps did not install),
        which has no meaning on a create that never reached phase 6.
        """
        self.output.effect(f"Created bench: {self.bench.name}", emoji_code=":white_check_mark:")

    def _handle_creation_failure(self, exception: Exception, *, remove_on_failure: bool = False):
        """Handle failures during bench creation with cleanup."""
        from frappe_manager import CLI_DIR
        from frappe_manager.utils.helpers import capture_and_format_exception

        bench = self.bench

        # Not printed here: every path below now raises `exception`, and `cli_entrypoint` (main.py) is
        # the one place that prints a command's fatal error -- printing it here too would show the
        # operator the same text twice. The log-path guidance below is create-specific advice, not a
        # restatement of the exception, so it stays.
        exception_traceback_str = capture_and_format_exception()
        self.logger.error(f"{bench.name}: NOT WORKING\n Exception: {exception_traceback_str}")

        log_path = CLI_DIR / "logs" / "fm.log"
        error_message = [
            "There has been some error creating/starting the bench.",
            f":mag: Please check the logs at {log_path}",
        ]
        self.output.display_error("\n".join(error_message))

        self._offer_to_drop_provisioned_schema()

        if not bench.exists:
            # `bench.path.mkdir()` is the very first substantive statement of phase 1, run
            # before docker-compose generation, the base-image pull or `create_compose_dirs` --
            # all of which run only after it succeeds. So the ONLY way a failure reaches this
            # method with `bench.exists` still False is `mkdir()` itself failing (permission
            # denied, no space left on device, an existing file blocking the same path). Rare,
            # but there being nothing to remove is not the same thing as nothing having gone
            # wrong -- the create must still fail.
            raise exception

        if remove_on_failure:
            # `delete_fm_managed_db=True` is explicit, not left for `_resolve_site_schema` to prompt --
            # unanswered, that prompt raises `NonInteractiveError` from inside `remove_bench` with nobody
            # there to answer it. Affects only the fm-managed mariadb schema; an external schema was
            # already declined above by `_offer_to_drop_provisioned_schema`, flag or no flag.
            bench.remove_bench(prompt=False, delete_fm_managed_db=True)
            self.output.warning(
                f"--remove-on-failure: removed the failed bench {bench.name!r} and its containers "
                f"from {bench.path}. The create still failed."
            )
            raise exception

        if not self.output.is_interactive():
            # No TTY, or --non-interactive: declining is the deliberate answer for a destructive action
            # taken with nobody watching, not a silent auto-yes -- the bench stays, and exactly where it
            # is and how to remove it are printed. Still re-raises `exception` below: returning cleanly
            # here would let `_run_creation`'s `except` swallow it and `fm create` exit 0 on a create
            # that built nothing.
            self.output.warning(
                f"Non-interactive: leaving the failed bench {bench.name!r} at {bench.path} for "
                f"inspection. Remove it with: fmx delete {bench.name} --yes"
            )
            raise exception

        remove_status = bench.remove_bench()
        if not remove_status:
            bench.info()

        # Matching the two branches above: a script (CI, `&&` chain, wrapper) reads the exit code, not
        # this text, so returning cleanly here would report success (exit 0) on a bench that was never
        # finished.
        raise exception

    def _remove_stale_rolling_replicas(self, bench) -> None:
        """Before force-recreating `frappe`/`nginx` in `start_bench`'s rolling-shape heal below,
        remove whichever of the two live replicas a killed `--rolling` left behind still holds
        the CANONICAL `container_name` -- the pre-swap one, never promoted because the swap
        never reached its own `_rename` (`deploy_orchestrator._rolling_swap`). Done directly
        (`docker rm -f`), not through compose: letting `compose up --force-recreate` discover
        the surplus container itself races its own removal of this one against the survivor's
        claim on the freed name ("Error when allocating new name: Conflict ... already in use",
        confirmed against real `docker compose`, not inferred). Best-effort and silent on any
        probe failure -- this only ever runs on an ALREADY broken shape, so a failure here just
        leaves the force-recreate below to hit the same race it would have hit without this,
        not a new one."""
        try:
            statuses = list(bench.docker_ops.docker_client.compose.get_all_services_status())
            canonical_names = dict(bench.compose_file_manager.get_container_names())
        except Exception:
            return
        for service in ("frappe", "nginx"):
            canonical = canonical_names.get(service)
            if not canonical:
                continue
            names = {status.get("Name") for status in statuses if status.get("Service") == service}
            if len(names) > 1 and canonical in names:
                try:
                    bench.docker_ops.docker_client.rm(canonical, force=True)
                except DockerException as e:
                    self.output.warning(f"Could not remove the stale rolling replica {canonical!r}: {e}")

    def start_bench(self) -> None:
        """
        Start what is stopped, from the files as they are, and nothing else.

        No flags: a container whose compose file has drifted from it is never recreated here,
        not even a stopped one -- it starts from its existing image/config, same as any other
        stopped container. Rewriting config and recreating a running container live elsewhere
        now: `fmx update` and `fmx restart --recreate`.
        """
        bench = self.bench

        bench.docker_ops.check_required_docker_images_available()

        was_running = bench.running

        # The main compose must agree with the deploy record BEFORE anything comes up: the
        # workers' own re-pin below (`pin_workers_to_current_deployment`) always re-affirms
        # the bench's record -- `deployments.current`, or wherever an open switch's own pin
        # names (`in_progress.pinned_image`) -- regardless of what the main compose currently
        # says. Left alone, a main compose stuck on a different image (a switch interrupted
        # between rendering it and recording, or a stale pin left by an earlier partial
        # operation) would bring the web tier up on ONE image while the workers land on
        # ANOTHER -- one bench silently split
        # across two images. Skipped while parked: a mid-switch bench is the operator's to
        # resolve (`fmx switch --previous` / dismiss), not something a plain start re-pins out
        # from under them. Whatever mismatch this creates between the (now corrected) compose
        # file and whatever image the containers are still actually running is exactly what
        # `mismatched_containers` already reports after start, naming `fmx restart --recreate`.
        deployments = bench.bench_config.deployments
        image_mode = bench.bench_config.runtime == BenchRuntime.image
        if image_mode and deployments is not None:
            try:
                images = bench.compose_file_manager.get_all_images()
                compose_image = images.get("frappe", {}).get("image")
                compose_nginx_image = images.get("nginx", {}).get("image")
            except Exception:
                compose_image = compose_nginx_image = None
            current = deployments.current
            parked = deployments.in_progress is not None
            if not parked and compose_image and current is not None and compose_image != current.app_image:
                bench.docker_ops.render_image_compose(current.app_image, current.nginx_image)
            # `fmx restart --rolling` killed mid-flight leaves frappe/nginx scaled with
            # `container_name` stripped and the SAME image already in the file -- the pin
            # mismatch above never fires for it, since nothing about the image changed, only the
            # shape. A rolling `fmx switch` killed mid-swap leaves that SAME stripped shape
            # behind a now-PARKED bench, so this runs regardless of `parked`: re-rendering
            # restores `container_name` on whatever image the file ALREADY has -- deciding
            # nothing about which image wins, only the shape -- so `_frappe_running` (and so
            # `fmx switch --dismiss`/finish) sees the bench as up again instead of refusing
            # forever, waiting on a start that never heals it.
            elif compose_image and compose_nginx_image and _rolling_render_stuck(bench.compose_file_manager):
                bench.docker_ops.render_image_compose(compose_image, compose_nginx_image)
                # Re-rendering the FILE back to canonical shape only fixes what `compose up`
                # reads; it says nothing about which of the two now-live containers survives.
                # A killed `--rolling` leaves BOTH replicas running, and the plain `up` below
                # reconciles scale 2 -> 1 by keeping container-number 1 (the pre-swap replica)
                # and removing number 2 (the one the swap had just brought up) -- confirmed
                # against real `docker compose`, not inferred. But number 2 was the LAST WRITER
                # of the shared state both services key their liveness check off: frappe's
                # entrypoint `rm -rf`s and rebinds `/fm-sockets/frappe.sock` on every start
                # (last-writer-wins, see `render_image_compose`'s rolling comment), so once
                # removed, the path left behind is number 2's abandoned socket -- number 1 is
                # still running but its OWN bind to that path was unlinked out from under it,
                # so `supervisorctl` against it hangs until `verify`'s 600s give up ("Supervisord
                # did not start"). nginx has no such rebind: its pidfile at the host-bound
                # `/var/run/nginx.pid` is simply whichever replica wrote it last (number 2), so
                # once number 2 is gone a reload against number 1 signals a pid that no longer
                # exists anywhere ("kill(<pid>,1) failed: No such process"). Force-recreating the
                # two scaled services here, before the general start below, makes whichever
                # container the scale-down keeps re-run ITS OWN entrypoint -- reclaiming the
                # socket and writing a pidfile that actually matches what is running.
                #
                # Force-recreate alone still raced, confirmed against real `docker compose`: with
                # number 2 as the keeper, compose renames IT into number 1's canonical name while
                # number 1 is still mid-stop, not yet removed -- "Error when allocating new name:
                # Conflict ... already in use" on number 2, then "Error while Stopping" on number
                # 1, both containers left behind, `fmx start` exit 1. `_remove_stale_rolling_
                # replicas` removes number 1 itself first, freeing its name before compose ever
                # tries to claim it, so there is only ONE container per service left below --
                # nothing left to race.
                self._remove_stale_rolling_replicas(bench)
                bench.docker_ops.start(services=["frappe", "nginx"], force_recreate=True, pull="never")

        self.output.change_head("Starting bench services")
        bench.docker_ops.start(services=[], force_recreate=False, pull="never")
        # Read back from docker AFTER the start, not from the compose file's planned service
        # list, and worded as STATE rather than an action: `fm start` on an already-running
        # bench starts nothing, and "Started 6 container(s)" would be the same false claim as
        # the admin-tools line fixed ten lines below.
        running = [
            status.get("Service")
            for status in bench.docker_ops.docker_client.compose.get_all_services_status()
            if status.get("State") == "running"
        ]
        self.output.info(f"{len(running)} container(s) up: {', '.join(sorted(s for s in running if s))}")

        if bench.admin_tools.compose_file_manager.compose_path.exists():
            self.output.change_head("Starting admin tools services")
            # Inside the guard: the line used to print on every `fm start`, including the common
            # case where the tools were already up and `enable()` was never called.
            if not bench.admin_tools.is_running():
                try:
                    bench.admin_tools.enable(force_recreate_container=False)
                    self.output.info("Started admin tools services")
                except Exception as e:
                    # Admin tools are a bonus on top of the bench, the same call the 1.0.0
                    # migration already makes for them: measured on a real host where all eight
                    # bench containers were healthy and the site was serving, and `fmx start`
                    # still exited 1 because adminer did not come up.
                    self.output.warning(
                        f"{bench.name}: admin tools did not start ({e}). The bench itself is "
                        f"unaffected; retry them with 'fmx tools enable {bench.name}'."
                    )

            if not bench._is_service_running("nginx"):
                bench.docker_ops.start(services=["nginx"], force_recreate=False, pull="never")

        bench.site_manager.wait_for_required_services()

        if bench.workers.compose_file_manager.exists():
            self.output.change_head("Starting bench workers services")
            # Re-pin BEFORE compose up: `compose up` recreates a drifted container onto
            # whatever the FILE says, not onto `deployments.current`, so a stale workers pin
            # (left behind by a failed rolling swap or a pin-only `fm ssl add`) would otherwise
            # silently move the workers off the image the web tier is running.
            from frappe_manager.site_manager.modules.deploy_orchestrator import pin_workers_to_current_deployment

            pin_workers_to_current_deployment(bench.workers)
            bench.workers.docker_client.compose.up(
                services=[],
                detach=True,
                pull="never",
                force_recreate=False,
            )

        bench.save_bench_config()
        running_now = [
            status.get("Service")
            for status in bench.docker_ops.docker_client.compose.get_all_services_status()
            if status.get("State") == "running"
        ]
        if was_running:
            self.output.effect(
                f"{bench.name} is already running: {len(running_now)} container(s) up",
                emoji_code=":white_check_mark:",
            )
        else:
            self.output.print(
                f"{len(running_now)} container(s) up: {', '.join(sorted(s for s in running_now if s))}"
            )

    def update_alias_domains(
        self,
        add_domains: list[str] | None = None,
        remove_domains: list[str] | None = None,
        site: str | None = None,
    ):
        """Add or remove alternate hostnames for ONE site, without restarting services.

        SSL certificates are NOT generated for a new alias; the caller is told to run
        `fmx ssl add <bench>/<domain>`.

        `site` defaults to the bench's primary site. That default is a SELECTION, so it is allowed
        to fail on a bench where no site is named after the bench: attaching an alias to a guessed
        site would route a hostname at someone else's schema, which is exactly what moving aliases
        out of a bench-level list removed.
        """
        bench = self.bench
        target = site or bench.site_name

        sites = bench.bench_config.sites or {}
        entry = sites.get(target)
        if entry is None:
            self.output.stop()
            known = ", ".join(f"'{s}'" for s in sorted(sites)) or "no sites"
            raise ValueError(f"bench '{bench.name}' has no site '{target}'. It serves {known}.")

        backup_aliases = copy.deepcopy(entry.alias_domains or [])
        current_aliases = set(backup_aliases)

        add_list = add_domains if add_domains else []
        remove_list = remove_domains if remove_domains else []

        # A site's own name is its canonical domain, so it cannot also be one of its alternates.
        if target in add_list:
            self.output.info(f"Dropped '{target}' from the alias additions: a site's own domain cannot be its alias")
            add_list = [d for d in add_list if d != target]

        if target in remove_list:
            self.output.stop()
            raise ValueError(f"Cannot remove '{target}': it is the site's own domain, not an alias.")

        # A domain resolves to exactly one site, and `get_site_mappings` would silently overwrite,
        # so a hostname already serving a SIBLING site is refused here rather than stolen.
        siblings = {name: e for name, e in sites.items() if name != target}
        for domain in list(add_list):
            owner = next(
                (name for name, e in siblings.items() if domain == name or domain in (e.alias_domains or [])),
                None,
            )
            if owner is not None:
                self.output.stop()
                raise ValueError(
                    f"Cannot add '{domain}' to '{target}': it already belongs to site '{owner}' in this bench."
                )

        added_domains = []
        for domain in add_list:
            if domain in current_aliases:
                self.output.info(f"Domain '{domain}' already an alias of '{target}'; skipped")
            else:
                current_aliases.add(domain)
                added_domains.append(domain)

        for domain in added_domains:
            if domain.startswith("*."):
                self.output.warning(f"Wildcard domain '{domain}' requires DNS-01 challenge and Cloudflare credentials")

        removed_domains = []
        for domain in remove_list:
            if domain not in current_aliases:
                self.output.info(f"Domain '{domain}' not an alias of '{target}'; skipped")
            else:
                current_aliases.remove(domain)
                removed_domains.append(domain)

        if not added_domains and not removed_domains:
            self.output.print("No changes to apply")
            return

        if added_domains:
            self.output.effect(f"Added aliases to '{target}': {', '.join(added_domains)}")
        if removed_domains:
            self.output.effect(f"Removed aliases from '{target}': {', '.join(removed_domains)}")

        updated_aliases = sorted(current_aliases)
        entry.alias_domains = updated_aliases

        try:
            # An alias is only real once compose and nginx carry it, so bench_config.toml is
            # written after the render succeeds. Nothing in that path reads the file back.
            self._update_alias_domains_lightweight()

            # A new alias has no `vhost.d` entry of its own yet, so it fell back to the proxy's 1M
            # default (the bench's own hardcoded HSTS header unstripped, and nginx's 60s connect
            # timeout instead of an in-request retry) until an unrelated `fm start` happened to
            # heal it. Same shape `add_site_to_bench` uses for a freshly added site
            # (commands/create.py): all three run unconditionally so a change to just one is never
            # skipped by short-circuiting the others, and the proxy reloads once for whichever
            # changed. `entry.alias_domains` is already updated above, so `bench.domains` here
            # includes the new alias and `apply_upload_limit` resolves its owning site's effective
            # limit itself.
            upload_limit_changed = bench.apply_upload_limit()
            hsts_changed = bench.apply_hsts()
            retry_changed = bench.apply_proxy_retry()
            if (upload_limit_changed or hsts_changed or retry_changed) and bench.services.is_service_running(
                "nginx-proxy"
            ):
                bench.services.nginx_controller.reload()

            self.output.change_head("Saving configuration")
            bench.save_bench_config()

            if added_domains:
                self.confirm_proxy_serving_domains(added_domains)
                for domain in added_domains:
                    blocks.hint(self.output, f"fmx ssl add {bench.name}/{domain}", because="adds SSL for the new alias domain")

        except Exception as e:
            entry.alias_domains = backup_aliases
            # `ensure_fm_nginx_confs`, reached through generate_compose, writes the file on its
            # own when it mints an auth password, so the restore is persisted rather than left
            # as an in-memory assignment the next fm run reads straight past.
            try:
                bench.save_bench_config(print_message=False)
            except Exception as restore_error:
                self.logger.error(f"{bench.name}: failed to restore alias domains on disk: {restore_error}")
            self.output.stop()
            self.logger.error(f"Failed to update alias domains: {e}")
            raise Exception(f"Failed to update alias domains: {e}") from e

    def _update_alias_domains_lightweight(self):
        bench = self.bench

        self.output.change_head("Updating compose configuration")
        bench.generate_compose(bench.bench_config.export_to_compose_inputs())
        self.output.info("Updated compose configuration with new domains")

        self.output.change_head("Applying changes")

        nginx_config_path = bench.path / "configs" / "nginx" / "conf" / "conf.d" / "default.conf"
        if nginx_config_path.exists():
            nginx_config_path.unlink()

        bench.docker_client.compose.up(
            services=["nginx"],
            detach=True,
            pull="never",
            force_recreate=True,
        )

        self.output.print("Applied configuration changes")

