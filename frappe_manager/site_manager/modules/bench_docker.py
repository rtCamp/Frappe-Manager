import os
import shlex
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, cast

from frappe_manager import (
    CLI_DEFAULT_DELIMETER,
    CLI_SERVICES_DIRECTORY,
    COMMON_SITE_CONFIG_FILE,
    CONTAINER_BENCH_DIR,
)
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerClient, DockerException
from frappe_manager.docker.compose_file import ComposeFile
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.site_manager import NON_BASH_SUPPORTED_SERVICES
from frappe_manager.site_manager.bench_config import BenchConfig, BenchRuntime
from frappe_manager.utils.docker import host_run_cp
from frappe_manager.utils.helpers import get_container_name_prefix, get_current_fm_version
from frappe_manager.utils.network import get_proxy_ip_on_frontend


# Mirrors `BenchOrchestrator.verify_bench_server_responding`'s `supervisord_retries` budget for
# the exact same event (supervisord starting inside this bench's frappe container), so an
# operator never gets a different deadline depending on which code path happened to be watching
# for it. An image runtime's entrypoint chowns the whole baked workspace before supervisord
# starts -- measured at 2m14s for a frappe-only image, O(image contents) on an overlayfs
# copy-up -- while a mount runtime's workspace is a bind mount with nothing to copy and starts in
# seconds.
FRAPPE_LOGS_TILL_START_TIMEOUT_SECONDS: dict[BenchRuntime, int] = {
    BenchRuntime.image: 1200,
    BenchRuntime.mount: 60,
}


class BenchDockerOps:
    """Handles all Docker and compose operations for a bench."""

    def __init__(
        self,
        docker_client: DockerClient,
        compose_file_manager: ComposeFile,
        config: BenchConfig,
        path: Path,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize BenchDockerOps.

        Args:
            docker_client: Docker client for operations
            compose_file_manager: Compose file manager
            config: Bench configuration
            path: Path to bench directory
            output_handler: Handler for output operations
        """
        self.logger = get_logger(component="docker")
        self.docker_client = docker_client
        self.compose_file_manager = compose_file_manager
        self.config = config
        self.path = path
        self.output = output_handler or get_global_output_handler()

    def _is_service_running(self, service: str) -> bool:
        """Check if a specific service is running."""
        try:
            all_statuses = self.docker_client.compose.get_all_services_status()
            return any(status["Service"] == service and status["State"] == "running" for status in all_statuses)
        except DockerException:
            return False

    # The services fm's own bench template declares, and the only ones it ever starts. Anything
    # else in the compose file was put there by an operator: fm leaves it alone, so it must not
    # decide whether the BENCH is running. Measured: adding one service by hand made
    # `fmx restart` refuse forever, naming `fmx start`, which does not start a service fm does
    # not own either -- a refusal with no way out of it.
    FM_BENCH_SERVICES = frozenset({"frappe", "nginx", "socketio", "schedule", "redis-cache", "redis-queue"})

    def is_running(self) -> bool:
        """Check if all of fm's own bench services are running.

        Services suppressed via the ``disabled`` compose profile are excluded: fm
        deliberately never starts them (a bench on an external redis), so counting
        them would report a healthy bench as broken. A service an operator ADDED is
        excluded for the same reason -- fm never starts it, so its state says nothing
        about whether fm's bench is up.
        """
        try:
            services = [
                service
                for service in self.compose_file_manager.get_services_list(exclude_disabled=True)
                if service in self.FM_BENCH_SERVICES
            ]
            containers = self.compose_file_manager.get_container_names().values()
            all_statuses = self.docker_client.compose.get_all_services_status()
            running_statuses = {
                status["Service"]: status["State"] for status in all_statuses if status.get("Name") in containers
            }
            return all(running_statuses.get(s) == "running" for s in services)
        except DockerException:
            return False

    def get_services_running_status(self) -> dict:
        """Get the running status of all services fm actually starts.

        Suppressed services are left out rather than reported as not running: a
        leftover container from before the service was disabled must not turn up
        in the status of a bench that is doing exactly what it was configured to.
        """
        try:
            services = set(self.compose_file_manager.get_services_list(exclude_disabled=True))
            containers = self.compose_file_manager.get_container_names().values()
            all_statuses = self.docker_client.compose.get_all_services_status()
            return {
                status["Service"]: status["State"]
                for status in all_statuses
                if status.get("Name") in containers and status["Service"] in services
            }
        except DockerException:
            return {}

    def generate_compose(self, inputs: dict) -> None:
        """
        Generate the compose file for the bench based on the given inputs.

        Args:
            inputs: Dictionary containing environment, labels, users, etc.
        """
        with self.compose_file_manager:
            environments = inputs.get("environment")
            labels = inputs.get("labels")
            users = None

            if "user" in inputs:
                users = {}
                for container_name, user_data in inputs["user"].items():
                    users[container_name] = (user_data["uid"], user_data["gid"])

            # No domain aliases on bench nginx — internal DNS resolution for all domains
            # is handled via extra_hosts (pointing to the global proxy).
            # The proxy discovers domains via VIRTUAL_HOST env var, not network aliases.

            # The proxy IP is read live from Docker, not cached, so it's still correct if the proxy was
            # recreated after a restart.
            proxy_ip = get_proxy_ip_on_frontend()

            if proxy_ip:
                all_domains = self.config.domains
                extra_hosts = [f"{domain}:{proxy_ip}" for domain in all_domains]
                for service in ["frappe", "socketio", "schedule"]:
                    self.compose_file_manager.set_extrahosts(service, extra_hosts)

            # Outbound HTTPS trust: a dev certificate, or a --custom --ca certificate, needs its CA in
            # the container's trust store so a server-side call to the bench's own domain (PDF/print,
            # OAuth, get_url fetches) does not fail with an unknown-CA error. A Let's Encrypt or
            # bare --custom (no --ca) certificate chains to a public root and needs nothing here.
            from frappe_manager.docker import DockerVolumeMount, DockerVolumeType
            from frappe_manager.site_manager.modules.ssl_ca_trust import (
                CA_TRUST_ENV_VARS,
                CONTAINER_CA_PATH,
                resolve_ca_trust,
                strip_managed_ca_volumes,
            )

            ca_bundle_host = resolve_ca_trust(self.path, self.config, CLI_SERVICES_DIRECTORY)
            ca_services = ["frappe", "socketio", "schedule"]
            for svc in ca_services:
                # Strip any fm-managed CA mount -- current name or the pre-rename legacy one -- BEFORE
                # deciding whether to add today's, on every regen: this compose file is loaded from
                # disk and mutated in place (unlike the workers compose, rebuilt from the template
                # each time), so appending unconditionally would grow a duplicate mount on every later
                # regen, and would never clean up a bench upgraded from before the rename.
                original_vols = self.compose_file_manager.get_service_volumes(svc)
                vols = strip_managed_ca_volumes(original_vols)
                original_envs = self.compose_file_manager.get_envs(svc) or {}
                envs = dict(original_envs)
                # Also true when the bench's last dev/custom-ca certificate was just removed: there is
                # nothing left to trust, but a stale mount/env pair from before must still be dropped.
                had_stale = len(vols) != len(original_vols) or any(var in envs for var in CA_TRUST_ENV_VARS)
                for var in CA_TRUST_ENV_VARS:
                    envs.pop(var, None)

                if ca_bundle_host:
                    vols.append(
                        DockerVolumeMount(
                            host=str(ca_bundle_host),
                            container=CONTAINER_CA_PATH,
                            type=DockerVolumeType.bind,
                            compose_path=self.compose_file_manager.compose_path,
                            read_only=True,
                        )
                    )
                    envs["NODE_EXTRA_CA_CERTS"] = CONTAINER_CA_PATH
                    # Python requests library honors this env var
                    envs["REQUESTS_CA_BUNDLE"] = CONTAINER_CA_PATH

                if ca_bundle_host or had_stale:
                    self.compose_file_manager.set_service_volumes(svc, vols)
                    # append=False: `envs` above is already the full, correctly-popped set; append=True
                    # merges against whatever is still on disk, which would silently resurrect a var
                    # this block just popped.
                    self.compose_file_manager.set_envs(svc, envs, append=False)

            # BENCH-scoped, so it comes from the bench name, not `network_aliases[0]` -- that list's first
            # entry is the primary SITE's domain now that it's built from `self.config.domains`, and using
            # it here would put this prefix out of step with the leftover-container cleanup (site.py),
            # admin tools, database config and workers compose, which all still derive it from the bench
            # name.
            self.compose_file_manager.configure_bench(
                prefix=get_container_name_prefix(self.config.name),
                version=get_current_fm_version(),
                envs=environments,
                labels=labels,
                users=users,
                network_name="site-network",
                auto_save=False,
            )

            # A disabled NewRelic must not leave its license key behind: `configure_bench` above merges
            # envs (append=True), so a key the exporter stops emitting is retained, not dropped -- and
            # this one is a credential. Popped explicitly and written back with append=False, same as the
            # CA trust block above. NEWRELIC_ENABLED itself stays: fm-web-server.sh tests it at boot for
            # the plain-gunicorn branch, even on a container recreated from an older file. Read from the
            # MERGED compose env, not bench_config, so a caller handing in partial inputs sees what the
            # file will actually say.
            frappe_envs = dict(self.compose_file_manager.get_envs("frappe") or {})
            if (
                frappe_envs.get("NEWRELIC_ENABLED") != "true"
                and frappe_envs.pop("NEWRELIC_LICENSE_KEY", None) is not None
            ):
                self.compose_file_manager.set_envs("frappe", frappe_envs, append=False)

            # CLIENT_MAX_BODY_SIZE is retired: nothing reads it anymore, but the merge above (append=True)
            # would otherwise keep a stale copy forever on every bench that already has one, so it's
            # popped here once, on the next regen.
            nginx_envs = dict(self.compose_file_manager.get_envs("nginx") or {})
            if nginx_envs.pop("CLIENT_MAX_BODY_SIZE", None) is not None:
                self.compose_file_manager.set_envs("nginx", nginx_envs, append=False)

            # Set unconditionally on every regen, not just once: this compose file is mutated in place,
            # never re-rendered from the template (see the CA mount comment above), so a bench that
            # existed before this alias was introduced would otherwise never get it. `set_network_alias`
            # is idempotent, so this is a no-op write on a bench that already has it, not a growing list.
            self.compose_file_manager.set_network_alias("nginx", "site-network", ["nginx-site"])

            restart_policy = inputs.get("restart_policy", "no")
            self.compose_file_manager.set_all_services_restart(restart_policy)

            # Mode shape (image + code-service volumes) is a pure projection of
            # bench_config via compose_shape -- the same specs deploy re-pins use,
            # so every writer produces the identical shape (create/update/deploy).
            from frappe_manager.site_manager.modules.compose_shape import apply_specs, bench_service_specs

            apply_specs(self.compose_file_manager, bench_service_specs(self.config))
            self.ensure_sites_assets_symlink()

    def render_image_compose(self, deploy_image: str, nginx_image: str, rolling: bool = False) -> str:
        """Re-pin the bench compose to ``deploy_image`` + its companion ``nginx_image``
        (deploy/switch/rollback).

        Thin delegator over the compose_shape projection -- the same specs
        ``generate_compose`` uses, with ``deploy_image``/``nginx_image`` as the candidate pair (so
        deploy shapes the NEW pair without mutating deployments mid-pipeline).
        ``rolling=True`` sheds container_name on the scaled web services so
        ``compose up --scale`` is accepted; the canonical render restores them.
        The companion is resolved by the caller (``DeployOrchestrator._resolve_nginx_image``) and
        passed in here -- never derived. Returns
        ``nginx_image`` unchanged, for callers still shaped around a return value. Idempotent.
        """
        from frappe_manager.site_manager.bench_config import BenchRuntime
        from frappe_manager.site_manager.modules.compose_shape import (
            RenderContext,
            apply_specs,
            bench_service_specs,
        )

        if self.config.runtime != BenchRuntime.image:
            raise ValueError("render_image_compose is only valid for image runtime")

        with self.compose_file_manager:
            specs = bench_service_specs(
                self.config,
                RenderContext(deploy_image=deploy_image, deploy_nginx_image=nginx_image, rolling=rolling),
            )
            apply_specs(self.compose_file_manager, specs)

            # Rolling swap: shed container_name on the scaled web
            # services so `compose up --scale <svc>=2` is accepted; the canonical
            # (non-rolling) render restores them so get_container_names() keeps
            # working between deploys. The fm-sockets mount stays: the entrypoint
            # rewrites supervisord to /fm-sockets/<svc>.sock and clears stale
            # sockets, so the new replica takes over the canonical socket
            # (last-writer-wins) during the overlap.
            services = self.compose_file_manager.get_services_list()
            prefix = get_container_name_prefix(self.config.name)
            for spec in specs:
                if not spec.rolling or spec.name not in services:
                    continue
                if rolling:
                    self.compose_file_manager.remove_container_name(spec.name)
                else:
                    self.compose_file_manager.set_container_name(
                        spec.name, f"{prefix}{CLI_DEFAULT_DELIMETER}{spec.name}"
                    )

        self.ensure_sites_assets_symlink()
        self.output.info(f"Rendered image-mode compose pinned to {deploy_image}")
        return nginx_image

    def _seed_nginx_conf(self, conf_dir: Path, nginx_image: str) -> None:
        """Lay the nginx image's `/etc/nginx` onto the host without clobbering fm's overlays.

        `docker cp <dir> <existing dir>` nests instead of merging: copying `/etc/nginx` straight
        onto a `conf/` that already holds `custom/real-ip.conf` produces `conf/nginx/nginx.conf`,
        which nginx never reads. So the image content lands in a scratch directory first and is
        merged in file by file, and anything already on the host wins. That keeps fm's own
        `custom/` and `http_auth/` overlays intact and makes the whole step idempotent.
        """
        conf_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(dir=conf_dir.parent) as scratch:
            staged = Path(scratch) / "conf"
            host_run_cp(
                nginx_image,
                source="/etc/nginx",
                destination=str(staged),
                docker=self.docker_client,
            )
            for item in sorted(staged.rglob("*")):
                target = conf_dir / item.relative_to(staged)
                # `modules` in the nginx image is a symlink to /usr/lib/nginx/modules, which does
                # not exist inside the staged copy. Recreate the link itself rather than following
                # it: `is_dir()` and `copy2()` both resolve the target and blow up on a dangling
                # one. `exists()` is also False for a broken link, hence the explicit is_symlink.
                if item.is_symlink():
                    if not target.is_symlink() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(os.readlink(item), target)
                elif item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                elif not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)

    def ensure_sites_assets_symlink(self, frappe_bench_dir: Path | None = None) -> None:
        """Idempotently (re)create the host `sites/assets -> CONTAINER_BENCH_DIR/assets` symlink
        on an image bench.

        Baked assets live at `<CONTAINER_BENCH_DIR>/assets`, OUTSIDE the whole-`sites/` data bind
        (see compose_shape.data_binds), so this symlink is how a container's mounted
        `sites/assets` still resolves to them -- the target path exists only inside the
        container, never on the host, so `is_symlink()` (not `exists()`) is the idempotency
        check: a dangling link still reports `exists() is False`.

        `create_compose_dirs` runs only at create, so a bench whose host `sites/` predates the
        whole-sites layout never gets this link from there; this is the shared call every later
        writer of the image compose (`generate_compose`, `render_image_compose`) and `fmx start`
        use instead, so the link keeps existing across the bench's whole life, not just at birth.

        No-op on mount runtime: the whole `./workspace` bind already carries the host's real
        `apps/<app>/.../public` tree, so there is nothing for a link to resolve.

        A real directory or file already sitting at the host path is left untouched (it may be
        user data) and warned about once, rather than deleted to make room for the link.
        """
        if self.config.runtime != BenchRuntime.image:
            return
        bench_dir = frappe_bench_dir or (self.path / "workspace" / "frappe-bench")
        sites_assets = bench_dir / "sites" / "assets"
        if sites_assets.is_symlink():
            return
        if sites_assets.exists():
            self.output.warning(
                f"{sites_assets} exists and is not fm's managed assets symlink; leaving it in "
                "place (served assets may not match the image build)"
            )
            return
        sites_assets.parent.mkdir(parents=True, exist_ok=True)
        sites_assets.symlink_to(f"{CONTAINER_BENCH_DIR}/assets")

    def create_compose_dirs(self, copy_runtimes: bool = True) -> bool:
        """
        Create the necessary directories for the Compose setup.

        Returns:
            True if directories are created successfully
        """
        self.output.change_head("Creating required directories")

        workspace_path = self.path / "workspace"
        workspace_path.mkdir(parents=True, exist_ok=True)

        frappe_bench_dir = workspace_path / "frappe-bench"
        frappe_bench_dir.mkdir(parents=True, exist_ok=True)

        (frappe_bench_dir / "sites").mkdir(parents=True, exist_ok=True)
        (frappe_bench_dir / "logs").mkdir(parents=True, exist_ok=True)
        (frappe_bench_dir / "config").mkdir(parents=True, exist_ok=True)
        (frappe_bench_dir / "config" / "pids").mkdir(parents=True, exist_ok=True)
        # Image runtime ships app code in the image; the host has no bind-mounted apps/.
        if self.config.runtime != BenchRuntime.image:
            (frappe_bench_dir / "apps").mkdir(parents=True, exist_ok=True)

        apps_txt = frappe_bench_dir / "sites" / "apps.txt"
        if not apps_txt.exists():
            apps_txt.write_text("frappe\n")

        common_site_config = frappe_bench_dir / "sites" / COMMON_SITE_CONFIG_FILE
        if not common_site_config.exists():
            common_site_config.write_text("{}")

        if self.config.runtime == BenchRuntime.image:
            self.ensure_sites_assets_symlink(frappe_bench_dir)

        configs_path = self.path / "configs"
        configs_path.mkdir(parents=True, exist_ok=True)

        nginx_dir = configs_path / "nginx"
        nginx_dir.mkdir(parents=True, exist_ok=True)

        # The bind mount replaces /etc/nginx wholesale, so the image's base config must be seeded onto
        # the host or nginx has nothing to read. Guarded on the marker file (nginx.conf itself), not on
        # `conf/` existing: `ensure_fm_nginx_confs` (generate_compose) already writes `conf/custom/
        # real-ip.conf` before this runs, so a directory-existence guard always skips seeding and every
        # bench ships with a dead web server.
        nginx_image = self.compose_file_manager.yml["services"]["nginx"]["image"]
        nginx_conf_dir = nginx_dir / "conf"

        if not (nginx_conf_dir / "nginx.conf").exists():
            self._seed_nginx_conf(nginx_conf_dir, nginx_image)

        nginx_subdirs = ["logs", "cache", "run", "html"]

        for directory in nginx_subdirs:
            new_dir = nginx_dir / directory
            new_dir.mkdir(parents=True, exist_ok=True)

        # Skipped in image mode: .uv/.fnm live in the app image (data-only binds).
        if copy_runtimes:
            frappe_image = self.compose_file_manager.yml["services"]["frappe"]["image"]

            uv_dir = workspace_path / "frappe-bench" / ".uv"
            if not uv_dir.exists():
                uv_dir_abs = str(uv_dir.absolute())
                host_run_cp(
                    frappe_image,
                    source=f"{CONTAINER_BENCH_DIR}/.uv",
                    destination=uv_dir_abs,
                    docker=self.docker_client,
                )

            fnm_dir = workspace_path / "frappe-bench" / ".fnm"
            if not fnm_dir.exists():
                fnm_dir_abs = str(fnm_dir.absolute())
                host_run_cp(
                    frappe_image,
                    source=f"{CONTAINER_BENCH_DIR}/.fnm",
                    destination=fnm_dir_abs,
                    docker=self.docker_client,
                )

        return True

    def start(
        self,
        services: list | None = None,
        force_recreate: bool = False,
        pull: Literal["missing", "never", "always"] = "never",
    ) -> None:
        """
        Start bench services.

        Args:
            services: List of specific services to start (None for all)
            force_recreate: Force recreate containers
            pull: Pull policy (never, always, missing)
        """
        self.output.change_head("Starting bench services")

        self.docker_client.compose.up(services=services or [], detach=True, pull=pull, force_recreate=force_recreate)
        # No completion line here: `compose.up` on an already-running bench starts nothing, so
        # "Started bench services" would claim work that did not happen. The caller reports
        # STATE read back from docker (bench_orchestrator.py:1519) and owns the answer.

    def stop(self, timeout: int = 10) -> None:
        """
        Stop bench services.

        Args:
            timeout: Timeout in seconds for stopping containers
        """
        self.output.change_head("Stopping bench services", limit=f"{timeout}s each")
        self.docker_client.compose.stop(services=[], timeout=timeout)
        self.output.effect("Stopped bench services")

    def remove_containers(self, remove_volumes: bool = True, timeout: int = 5) -> None:
        """
        Remove bench containers.

        Args:
            remove_volumes: Whether to remove volumes
            timeout: Timeout for removal
        """
        if self.compose_file_manager.exists():
            self.output.change_head("Removing bench containers")
            output = self.docker_client.compose.down(
                remove_orphans=True,
                volumes=remove_volumes,
                timeout=timeout,
                stream=True,
            )
            self.output.live_lines(
                cast("Iterator[tuple[str, bytes]]", output), padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE
            )
            self.output.effect("Removed bench containers")
        else:
            self.output.info("Skipped containers removal: no bench compose file found")

    def shell(
        self,
        compose_service: str,
        user: str | None = None,
        shell_path: str | None = None,
        use_run: bool = False,
        site: str | None = None,
        extra_run_args: list[str] | None = None,
    ) -> None:
        """
        Spawn a shell for the specified service.

        Args:
            compose_service: The name of the service
            user: The name of the user (defaults to "frappe" for frappe service)
            shell_path: Path to shell executable (overrides auto-detection)
            use_run: Use 'docker compose run --rm' instead of 'docker compose exec'
            site: Exported into the container as FRAPPE_SITE, which sits above
                common_site_config's default_site in Frappe's own resolution, so bare
                `bench` commands in the shell target this site.
        """
        self.output.change_head("Spawning shell")

        if compose_service == "frappe" and not user:
            user = "frappe"

        if not use_run and not self._is_service_running(compose_service):
            self.output.display_error(f"Cannot spawn shell. Compose service '{compose_service}' not running!")
            return

        self.output.stop()

        if not shell_path:
            shell_path = "/bin/bash" if compose_service not in NON_BASH_SUPPORTED_SERVICES else "sh"

        if use_run:
            run_cmd = self.docker_client.compose.docker_compose_cmd + [
                "run",
                "--rm",
                "--entrypoint",
                "/exec-entrypoint.sh",
            ]
            if site:
                run_cmd += ["--env", f"FRAPPE_SITE={site}"]
            # Use lightweight exec-entrypoint.sh that only handles UID/GID mismatch.
            # It never cds and the image's WORKDIR is /workspace, one level above
            # the bench, so the frappe service needs the same --workdir exec gets.
            if compose_service == "frappe":
                run_cmd += ["--workdir", CONTAINER_BENCH_DIR]
            if extra_run_args:
                run_cmd += extra_run_args
            run_cmd += [compose_service, shell_path]

            import os

            with self.output.handoff():
                os.execvp(run_cmd[0], run_cmd)
        else:
            exec_cmd = self.docker_client.compose.docker_compose_cmd + ["exec"]

            if site:
                exec_cmd += ["--env", f"FRAPPE_SITE={site}"]

            if user:
                exec_cmd += ["--user", user]

            if compose_service == "frappe":
                exec_cmd += ["--workdir", CONTAINER_BENCH_DIR]

            exec_cmd += [compose_service, shell_path]

            import os

            with self.output.handoff():
                os.execvp(exec_cmd[0], exec_cmd)

    def execute_command(
        self,
        compose_service: str,
        command: str,
        user: str | None = None,
        shell_path: str | None = None,
        use_run: bool = False,
        site: str | None = None,
        extra_run_args: list[str] | None = None,
    ) -> int:
        """
        Execute a single command in the specified service and return exit code.

        Args:
            compose_service: The name of the service
            command: The command to execute
            user: The name of the user (defaults to "frappe" for frappe service)
            shell_path: Path to shell executable (overrides auto-detection)
            use_run: Use 'docker compose run --rm' instead of 'docker compose exec'
            site: Exported into the container as FRAPPE_SITE, which sits above
                common_site_config's default_site in Frappe's own resolution, so a bare
                `bench` command in `command` targets this site.

        Returns:
            Exit code of the executed command
        """
        if compose_service == "frappe" and not user:
            user = "frappe"

        if not use_run and not self._is_service_running(compose_service):
            self.output.display_error(f"Cannot execute command. Compose service '{compose_service}' not running!")
            return 1

        if not shell_path:
            shell_path = "/bin/bash" if compose_service not in NON_BASH_SUPPORTED_SERVICES else "sh"

        if use_run:
            run_args: dict[str, Any] = {
                "service": compose_service,
                "command": f"{shell_path} -c {shlex.quote(command)}",
                "rm": True,
                "use_shlex_split": True,
                "stream": False,
                "entrypoint": "/exec-entrypoint.sh",
                # Use lightweight exec-entrypoint.sh that only handles UID/GID mismatch
            }
            # exec-entrypoint.sh never cds and the image's WORKDIR is /workspace, one
            # level above the bench, so the frappe service needs the same --workdir
            # the exec branch below passes -- otherwise `bench ...` runs from the wrong
            # directory and fails.
            if compose_service == "frappe":
                run_args["workdir"] = CONTAINER_BENCH_DIR

            if site:
                run_args["env"] = [f"FRAPPE_SITE={site}"]

            if extra_run_args:
                run_args["extra_args"] = extra_run_args

            try:
                result = cast("SubprocessOutput", self.docker_client.compose.run(**run_args))

                if result.stdout:
                    for line in result.stdout:
                        self.output.relay(line)
                if result.stderr:
                    for line in result.stderr:
                        self.output.relay(line, stream="stderr")

                return result.exit_code
            except DockerException as e:
                if e.output.stdout:
                    for line in e.output.stdout:
                        self.output.relay(line)
                if e.output.stderr:
                    for line in e.output.stderr:
                        self.output.relay(line, stream="stderr")
                return e.output.exit_code
        else:
            exec_args: dict[str, Any] = {
                "service": compose_service,
                "command": f"{shell_path} -c {shlex.quote(command)}",
                "stream": False,
                "capture_output": True,
                "use_shlex_split": True,
            }

            if compose_service == "frappe":
                exec_args["workdir"] = CONTAINER_BENCH_DIR

            if user:
                exec_args["user"] = user

            if site:
                exec_args["env"] = [f"FRAPPE_SITE={site}"]

            try:
                result = self.docker_client.compose.exec(**exec_args)

                if result.stdout:
                    for line in result.stdout:
                        self.output.relay(line)
                if result.stderr:
                    for line in result.stderr:
                        self.output.relay(line, stream="stderr")

                return result.exit_code
            except DockerException as e:
                if e.output.stdout:
                    for line in e.output.stdout:
                        self.output.relay(line)
                if e.output.stderr:
                    for line in e.output.stderr:
                        self.output.relay(line, stream="stderr")
                return e.output.exit_code

    def logs(self, services: list | None = None, follow: bool = False) -> None:
        """
        Display logs for services.

        Args:
            services: List of services to show logs for (None for all)
            follow: Whether to follow logs continuously
        """
        self.output.change_head("Showing logs")

        services_list = services or []
        if services_list and not self._is_service_running(services_list[0]):
            # Raise rather than print-and-return: this exited 0 after telling the user it could show
            # nothing, so a caller could not distinguish empty logs from a container that was down.
            from frappe_manager.site_manager.exceptions import BenchServiceNotRunning

            # `config.name`, not the container prefix: that prefix is a container-naming artifact
            # ("fm__ed.qa_rt_gw") and reads as noise in a sentence addressed to a person.
            bench_name = self.config.name
            raise BenchServiceNotRunning(bench_name, services_list[0])

        output = self.docker_client.compose.logs(services=services_list, follow=follow, stream=True)
        self.output.live_lines(
            cast("Iterator[tuple[str, bytes]]", output), padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE
        )

    def frappe_logs_till_start(self) -> None:
        """
        Retrieve and print the logs of the 'frappe' service until supervisor starts.

        Bounded: `compose logs --follow` otherwise waits on the stream forever if supervisord
        never prints its start line (a crashed entrypoint, a container that never reaches
        supervisord at all), unlike every other wait for this same event in the codebase.
        """
        from frappe_manager.site_manager.exceptions import BenchSupervisordStartupLogTimeout

        timeout = FRAPPE_LOGS_TILL_START_TIMEOUT_SECONDS[self.config.runtime]

        output = cast(
            "Iterable[tuple[str, bytes]]",
            self.docker_client.compose.logs(
                services=["frappe"],
                no_log_prefix=True,
                no_color=True,
                follow=True,
                stream=True,
                exec_timeout=timeout,
            ),
        )

        try:
            self.output.live_lines(
                cast("Iterator[tuple[str, bytes]]", output),
                padding=(0, 0, 0, 2),
                stop_string="INFO supervisord started with pid",
                line_filters=DOCKER_LINE_NOISE,
            )
        except DockerException as e:
            # exec_timeout above kills the CLI with SIGKILL (-9) when the stream runs past the
            # budget; anything else is a real `compose logs` failure, not a timeout, and gets
            # re-raised as-is.
            if e.output.exit_code != -9:
                raise
            bench_name = self.config.name
            raise BenchSupervisordStartupLogTimeout(bench_name, timeout) from e

    def restart_services(self, services: list, force: bool = False) -> None:
        """
        Restart specific services.

        Services suppressed via the ``disabled`` compose profile are dropped rather
        than restarted: docker compose cannot address a service outside the active
        profiles, and fm never started it anyway (a bench on an external redis).

        Args:
            services: List of service names to restart
            force: If True, use timeout=0 for immediate kill. If False, use default graceful timeout.
        """
        enabled = [s for s in services if not self.compose_file_manager.is_service_profile_disabled(s)]
        if not enabled:
            return
        timeout = 0 if force else 100
        self.output.change_head(f"Restarting services - {' '.join(enabled)}")
        self.docker_client.compose.restart(services=enabled, timeout=timeout)
        action = "Force restarted" if force else "Restarted"
        self.output.effect(f"{action} services - {' '.join(enabled)}")

    def exec_command(self, service: str, command: str, user: str | None = None, stream: bool = False):
        """
        Execute a command in a service container.

        Args:
            service: Service name
            command: Command to execute
            user: User to run as
            stream: Whether to stream output

        Returns:
            Command output
        """
        exec_args = {"service": service, "command": command, "stream": stream}

        if user:
            exec_args["user"] = user

        return self.docker_client.compose.exec(**exec_args)

    def check_required_docker_images_available(self) -> None:
        """
        Check if all required Docker images are available locally.

        This method verifies that all images needed for the bench are
        present on the system before attempting to start containers.

        Raises:
            BenchOperationRequiredDockerImagesNotAvailable: If any required images are missing

        Example:
            >>> docker_ops.check_required_docker_images_available()
        """
        from frappe_manager.site_manager.exceptions import BenchOperationRequiredDockerImagesNotAvailable
        from frappe_manager.utils.site import get_all_docker_images, stock_image_present

        self.output.change_head("Checking required docker images availability")
        fm_images = get_all_docker_images()

        # `docker images` lists a digest-pinned pull under its repository with NO tag, so a
        # repository+tag match reports every pinned image missing. Inspect the reference instead
        # -- and fall back to the paired tag `stock_image_present` checks, since `docker load`
        # drops RepoDigests while keeping RepoTags, which otherwise reads a freshly loaded image
        # as absent and sends the operator to `fmx self update-images` to re-pull what is already
        # here, over the mutable tag it just loaded.
        not_available_images = []
        for value in fm_images.values():
            if not stock_image_present(self.docker_client, value):
                not_available_images.append(value["image"])

        # `get_all_docker_images` builds its list from the TEMPLATES, i.e. what a bench created
        # today would run. A bench restored from an older install declares its own older pins
        # (measured on a 0.19.0 host: redis:6.2-alpine, adminer:4), which that list does not
        # mention, so the check passed and docker failed afterwards with a bare "No such image"
        # instead of naming the command that fetches it.
        for value in self.compose_file_manager.get_all_images().values():
            if not stock_image_present(self.docker_client, value):
                not_available_images.append(value["image"])

        not_available_images = list(dict.fromkeys(not_available_images))

        if not_available_images:
            for image in not_available_images:
                self.output.display_error(f"Docker image '{image}' is not available locally")

            bench_name = self.config.name
            raise BenchOperationRequiredDockerImagesNotAvailable(bench_name, "fmx self update-images")
