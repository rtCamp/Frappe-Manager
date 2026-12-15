from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from frappe_manager import CLI_SERVICES_DIRECTORY, SiteServicesEnum
from frappe_manager.docker import ComposeFile, DockerClient, DockerException
from frappe_manager.logger import get_logger
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.site_manager.bench_config import WorkersConfig
from frappe_manager.site_manager.exceptions import (
    BenchOperationException,
    BenchWorkersSupervisorConfigurtionNotFoundError,
)
from frappe_manager.site_manager.modules.ssl_ca_trust import CONTAINER_CA_PATH, resolve_ca_trust
from frappe_manager.utils.helpers import get_container_name_prefix, get_current_fm_version
from frappe_manager.utils.network import get_proxy_ip_on_frontend
from frappe_manager.utils.site import host_bench_dir, is_default_worker

if TYPE_CHECKING:
    from frappe_manager.site_manager.site import Bench


# fmx ships inside the frappe image; used for the worker-cycle kill ladder.
FMX_BIN = "/opt/uv-tools/fmx/bin/fmx"


@dataclass(frozen=True)
class WorkerSyncDecision:
    """Which worker services a reconfigure must touch, decided once and shared by
    `BenchWorkers.generate_compose` (compose-level add/remove) and
    `BenchWorkerCoordinator.sync_workers_compose` (which `compose up` recreates) so
    the two never disagree about what changed."""

    to_remove: list[str] = field(default_factory=list)
    to_recreate: list[str] = field(default_factory=list)

    @property
    def unchanged(self) -> bool:
        return not self.to_remove and not self.to_recreate


def decide_worker_sync(
    prev_services: list[str],
    expected_services: list[str],
    changed_workers: frozenset[str] = frozenset(),
) -> WorkerSyncDecision:
    """A queue present in both sets with an unchanged name is still a candidate
    for `to_recreate` if its name is in `changed_workers` (a per-queue setting,
    e.g. a `background_workers` count, differs from before this sync began --
    see `BenchWorkers.worker_conf_signatures`). A queue only in one set is
    "added" or "removed" regardless of `changed_workers`."""
    prev_set, expected_set = set(prev_services), set(expected_services)
    added = expected_set - prev_set
    removed = prev_set - expected_set
    changed = (changed_workers & expected_set) - added
    return WorkerSyncDecision(to_remove=sorted(removed), to_recreate=sorted(added | changed))


class BenchWorkers:
    """
    Manages worker compose file generation and configuration.

    Responsibilities:
    - Generate worker compose files based on supervisor configuration
    - Manage worker service definitions
    - Handle custom and default workers
    - Clean up worker compose files when no longer needed
    """

    def __init__(self, bench: "Bench", verbose: bool = True, output_handler: OutputHandler | None = None):
        """
        Initialize BenchWorkers.

        Args:
            bench: The Bench instance
            verbose: Whether to show verbose output
            output_handler: Handler for output operations
        """
        self.bench = bench
        self.compose_path = self.bench.path / "docker-compose.workers.yml"
        self.config_dir = host_bench_dir(self.bench.path) / "config"
        self.supervisor_config_path = self.config_dir / "supervisor.conf"
        self.output = output_handler or get_global_output_handler()
        self.compose_file_manager = ComposeFile(self.compose_path, template_name="docker-compose.workers.tmpl")
        self.docker_client = DockerClient(compose_file_path=self.compose_path, output=self.output)

    def get_expected_workers(
        self,
        include_default_workers: bool = True,
        include_custom_workers: bool = True,
    ) -> list[str]:
        """
        Get list of expected workers from supervisor configuration.

        Args:
            include_default_workers: Whether to include default workers (short, long)
            include_custom_workers: Whether to include custom workers

        Returns:
            Sorted list of worker service names

        Raises:
            BenchWorkersSupervisorConfigurtionNotFoundError: If no worker configs found
        """
        self.output.change_head("Checking workers info")

        workers_supervisor_conf_paths = []

        for file_path in self.config_dir.iterdir():
            file_path_abs = str(file_path.absolute())
            if file_path.is_file():
                if file_path_abs.endswith(".workers.fm.supervisor.conf"):
                    workers_supervisor_conf_paths.append(file_path)

        if len(workers_supervisor_conf_paths) == 0:
            raise BenchWorkersSupervisorConfigurtionNotFoundError(self.bench.name, str(self.config_dir))

        workers_expected_service_names = []

        for worker_name in workers_supervisor_conf_paths:
            worker_name = worker_name.name
            worker_name = worker_name.replace("frappe-bench-frappe-", "")
            worker_name = worker_name.replace(".workers.fm.supervisor.conf", "")

            if is_default_worker(worker_name):
                if include_default_workers:
                    workers_expected_service_names.append(worker_name)
            elif include_custom_workers:
                workers_expected_service_names.append(worker_name)

        workers_expected_service_names.sort()

        return workers_expected_service_names

    def worker_conf_signatures(self) -> dict[str, str]:
        """Map each worker's service name to the raw content of its own
        ``<name>.workers.fm.supervisor.conf``.

        Used to catch a per-queue setting change (``background_workers`` count,
        ``timeout``, ...) that moves no worker NAME, which the set comparison in
        `is_new_workers_added` cannot see on its own. Diffing the whole file
        rather than one named field means any setting the supervisor template
        renders today, or gains later, is covered without this method knowing
        its name.

        Returns:
            ``{worker_name: file_content}``, empty before the config directory
            (and so any worker conf) exists.
        """
        signatures: dict[str, str] = {}
        if not self.config_dir.exists():
            return signatures
        for file_path in self.config_dir.iterdir():
            if not file_path.is_file():
                continue
            if not file_path.name.endswith(".workers.fm.supervisor.conf"):
                continue
            worker_name = file_path.name.replace("frappe-bench-frappe-", "")
            worker_name = worker_name.replace(".workers.fm.supervisor.conf", "")
            signatures[worker_name] = file_path.read_text()
        return signatures

    def is_new_workers_added(
        self,
        include_default_workers: bool = False,
        include_custom_workers: bool = True,
        changed_workers: frozenset[str] = frozenset(),
    ) -> bool:
        """
        Args:
            include_custom_workers: ``False`` means the caller wants custom queues GONE,
                so a running custom worker is "changed" even though nothing in
                common_site_config.json moved.
            changed_workers: worker service names whose supervisor conf content
                differs from immediately before this sync began (see
                `worker_conf_signatures`). Any of these inside the expected set
                forces a "changed" verdict even when every NAME still matches.
        """
        if not self.compose_file_manager.is_template_loaded:
            prev_workers = self.compose_file_manager.get_services_list()
            prev_workers.sort()
            expected_workers = self.get_expected_workers(
                include_default_workers=include_default_workers,
                include_custom_workers=include_custom_workers,
            )

            common_site_config_data = self.bench.get_common_bench_config()

            custom_workers = common_site_config_data.get("workers") or {}
            if not isinstance(custom_workers, dict):
                # Malformed key: treat as changed so the regen path surfaces the
                # validation error instead of silently reporting "unchanged".
                return False
            expected_custom = (
                {f"{name}-worker" for name in custom_workers} if include_custom_workers else set()
            )

            # A queue added to the config must appear in the compose...
            for worker in expected_custom:
                if worker not in prev_workers:
                    return False
            # ...and a queue removed from the config, or excluded by
            # --no-include-custom-workers, must disappear from it.
            for worker in prev_workers:
                if not is_default_worker(worker) and worker not in expected_custom:
                    return False
            if prev_workers != expected_workers:
                return False
            # Every name still matches; a per-queue setting on one of them may not.
            return not (changed_workers & set(expected_workers))

        return False

    def generate_compose(self, include_default_workers: bool = True, include_custom_workers: bool = True) -> bool:
        """
        Generate worker compose file from template.

        Returns:
            True if workers were configured and need starting, False otherwise
        """
        self.output.change_head("Generating workers compose configuration")

        prev_services: list[str] = []
        if not self.compose_path.exists():
            # Why fm chose to create rather than regenerate is REASONING: it belongs where
            # someone asking for detail looks, not on every run above a heading that already
            # says what is happening.
            self.output.debug("Workers compose not present. Generating new configuration..")
        else:
            self.output.debug("Workers configuration changed. Recreating compose..")
            try:
                prev_services = self.compose_file_manager.get_services_list()
            except Exception:
                prev_services = []

        self.compose_file_manager.yml = self.compose_file_manager.load_template()

        template_worker_config = self.compose_file_manager.yml["services"]["worker-name"]
        del self.compose_file_manager.yml["services"]["worker-name"]

        workers_expected_service_names = self.get_expected_workers(
            include_default_workers=include_default_workers,
            include_custom_workers=include_custom_workers,
        )

        # Remove dropped workers while the OLD compose file still defines them.
        # NEVER use `up/down --remove-orphans` for this: all bench compose files
        # share one directory and therefore one compose project, so orphan
        # removal on the workers file removes every main-stack container too.
        removed_services = decide_worker_sync(prev_services, workers_expected_service_names).to_remove
        if removed_services:
            self.output.change_head(f"Removing dropped worker service(s): {', '.join(removed_services)}")
            try:
                self.docker_client.compose.rm(services=removed_services, stop=True, force=True, stream=False)
                self.output.effect(f"Removed dropped worker service(s): {', '.join(removed_services)}")
            except DockerException as e:
                self.output.warning(f"Could not remove dropped worker container(s) ({e}); remove manually")

        if len(workers_expected_service_names) > 0:
            import os

            # Detect the global proxy IP live from Docker so it stays correct
            # even after the proxy is recreated.
            proxy_ip = get_proxy_ip_on_frontend()

            extra_hosts = None
            if proxy_ip:
                # One hosts override per served hostname, pointing it at the global proxy so a
                # background job can reach the site over HTTP. A single worker container serves the
                # whole bench, so this must be every domain the bench serves, not one.
                all_domains = self.bench.domains
                extra_hosts = [f"{domain}:{proxy_ip}" for domain in all_domains]

            # Outbound HTTPS trust: a dev certificate, or a --custom --ca certificate, needs its CA
            # mounted so a background job's server-side HTTPS calls to the bench's own domain trust
            # it. See ssl_ca_trust.resolve_ca_trust for how the two sources combine when both are
            # present on the same bench.
            ca_bundle_host = resolve_ca_trust(self.bench.path, self.bench.bench_config, CLI_SERVICES_DIRECTORY)

            from frappe_manager.site_manager.modules.compose_shape import (
                RenderContext,
                bind_strings,
                record_pin,
                worker_service_specs,
            )

            # Mode shape (image + binds) is projected per worker from bench_config via
            # compose_shape -- same specs deploy re-pins use, resolved through the SAME
            # `record_pin` derivation `pin_workers_to_current_deployment` uses, so every regen
            # (create/update/restart/reconfigure/ssl add) agrees with a deploy's own pin even
            # while a switch is open.
            pin_image, pin_nginx_image = record_pin(self.bench.bench_config)
            shape_specs = {
                s.name: s
                for s in worker_service_specs(
                    self.bench.bench_config,
                    workers_expected_service_names,
                    RenderContext(deploy_image=pin_image, deploy_nginx_image=pin_nginx_image),
                )
            }
            for worker in workers_expected_service_names:
                worker_config = deepcopy(template_worker_config)
                spec = shape_specs.get(worker)
                if spec:
                    if spec.image:
                        worker_config["image"] = spec.image
                    # `fm-flow` is a volume mounted INSIDE the bind-mounted workspace, at the
                    # path frappe hard-codes for the flow daemon's unix socket. It has to be a
                    # real filesystem: on macOS the workspace is a virtiofs bind mount, where
                    # the daemon's chmod of its own socket fails and it crash-loops. Shared
                    # rather than per-container because flow is reached from doctype code, which
                    # also runs here, in a background job.
                    worker_config["volumes"] = [
                        "fm-sockets:/fm-sockets",
                        "fm-flow:/workspace/frappe-bench/flow-server",
                        *bind_strings(spec),
                    ]
                    # MYSQL_HOME when the bench has an external database: a desk
                    # "Download Backup" is a background job here and reaches Frappe's
                    # TLS-blind get_command, which only finds the CA via <dir>/my.cnf.
                    worker_config["environment"].update(dict(spec.env))
                worker_config["environment"]["USERID"] = os.getuid()
                worker_config["environment"]["USERGROUP"] = os.getgid()
                worker_config["environment"]["WORKER_NAME"] = worker
                if extra_hosts:
                    worker_config["extra_hosts"] = extra_hosts
                if ca_bundle_host:
                    worker_config.setdefault("volumes", []).append(f"{ca_bundle_host}:{CONTAINER_CA_PATH}:ro")
                    worker_config["environment"]["NODE_EXTRA_CA_CERTS"] = CONTAINER_CA_PATH
                    worker_config["environment"]["REQUESTS_CA_BUNDLE"] = CONTAINER_CA_PATH

                self.compose_file_manager.yml["services"][worker] = worker_config

            # After the rename: a worker's own [logs.containers."long-worker"] entry cannot be
            # resolved while the service is still the template's placeholder.
            self.compose_file_manager.apply_log_limits()

            self.compose_file_manager.with_prefix(
                get_container_name_prefix(self.bench.name),
                "site-network",
            ).with_version(get_current_fm_version()).with_restart(self.bench.bench_config.restart_policy.value).commit()

            self.output.info(f"{' '.join(workers_expected_service_names)} configurations generated")
            return True

        if self.compose_file_manager.exists():
            self.output.effect("No workers found, cleaning up existing configuration")
            # Plain down (NO remove_orphans: shared compose project, see above). stream=False on
            # purpose: a discarded stream=True iterator is lazy and executes nothing, which would
            # skip this down entirely and unlink the compose file over still-running containers.
            self.docker_client.compose.down(volumes=False, timeout=5, stream=False)
            self.compose_file_manager.compose_path.unlink()
        else:
            self.output.print("No workers configured for the bench")

        return False


class BenchWorkerCoordinator:
    """
    Coordinates worker processes for a bench.

    Responsibilities:
    - Sync worker compose files
    - Backup and restore worker supervisor configs
    - Ensure workers are running
    - Restart worker services
    """

    def __init__(
        self,
        bench_name: str,
        workers: "BenchWorkers",
        supervisor,
        bench_path,
        restart_supervisor_service_fn,
        is_running_fn,
        docker_ops=None,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize BenchWorkerCoordinator module.

        Args:
            bench_name: Name of the bench
            workers: BenchWorkers instance (from workers_manager)
            supervisor: BenchSupervisor instance for supervisor setup
            bench_path: Path to bench directory
            restart_supervisor_service_fn: Callable to restart supervisor service
            is_running_fn: Callable to check if bench is running
            docker_ops: BenchDockerOps instance for docker operations
            output_handler: Handler for output operations
        """
        self.bench_name = bench_name
        self.workers = workers
        self.supervisor = supervisor
        self.bench_path = bench_path
        self.restart_supervisor_service = restart_supervisor_service_fn
        self.is_running = is_running_fn
        self.docker_ops = docker_ops
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="bench_workers")

    def sync_workers_compose(
        self,
        force_recreate: bool = False,
        setup_supervisor: bool = True,
        include_default_workers: bool = True,
        include_custom_workers: bool = True,
        start: bool = True,
    ):
        """
        Synchronize workers compose file and optionally setup supervisor.

        Args:
            setup_supervisor: Whether to regenerate the supervisor confs this call reads
                `worker_conf_signatures` against, to notice a per-queue setting change.
                ``False`` skips that regen, so no such change can be detected this call.
        """
        prev_conf_signatures = self.workers.worker_conf_signatures() if setup_supervisor else {}

        if setup_supervisor:
            workers_backup_manager = self.backup_workers_supervisor_conf()
            try:
                self.supervisor.setup_supervisor(self.bench_path, force=True)
            except BenchOperationException:
                self.backup_restore_workers_supervisor(workers_backup_manager)
                # A failed regen (e.g. invalid common_site_config workers entry)
                # must fail the sync loudly, not fall through as "unchanged".
                raise

        new_conf_signatures = self.workers.worker_conf_signatures() if setup_supervisor else {}
        # A worker name present on both sides with different content: its count, timeout, or
        # any other per-queue field the template renders, moved without its NAME moving --
        # the one change `is_new_workers_added`'s set comparison cannot see on its own.
        changed_workers = frozenset(
            name
            for name in prev_conf_signatures.keys() & new_conf_signatures.keys()
            if prev_conf_signatures[name] != new_conf_signatures[name]
        )

        # Only ever gates the ANNOUNCEMENT below. An fmx upgrade can change what the
        # template itself renders (a pinned image, a new volume, a version label, ...)
        # without moving a worker NAME or a queue setting -- that is invisible to this
        # check, so it must never also gate `generate_compose()` below: the compose file
        # is regenerated from the current template on every call, unconditionally.
        are_workers_not_changed = self.workers.is_new_workers_added(
            include_default_workers=include_default_workers,
            include_custom_workers=include_custom_workers,
            changed_workers=changed_workers,
        )

        # Captured before generate_compose() replaces both the service list AND every
        # surviving service's own rendered body with a fresh template render -- the only
        # way to notice a template-only change that moves no worker NAME and no
        # supervisor conf content (see `rendered_changed` below).
        prev_services = self.workers.compose_file_manager.get_services_list()
        prev_rendered = dict((self.workers.compose_file_manager.yml or {}).get("services") or {})

        start_required = self.workers.generate_compose(
            include_default_workers=include_default_workers,
            include_custom_workers=include_custom_workers,
        )

        if are_workers_not_changed:
            # Nothing a human asked for moved. The always-on channel is for effects;
            # announcing their absence on every restart is how 655 print calls accumulate.
            self.output.info("Workers configuration remains unchanged")

        if not start_required or not start:
            return

        expected_services = self.workers.get_expected_workers(
            include_default_workers=include_default_workers,
            include_custom_workers=include_custom_workers,
        )
        new_rendered = dict((self.workers.compose_file_manager.yml or {}).get("services") or {})
        # A service present (by name) on both sides of the regen whose rendered body
        # moved anyway -- the template itself changed, not any queue setting.
        rendered_changed = frozenset(
            name
            for name in prev_rendered.keys() & new_rendered.keys()
            if prev_rendered[name] != new_rendered[name]
        )

        # Scoped to added + changed services only: an unaffected worker already running
        # must not be force-recreated just because a SIBLING queue's count changed, or
        # because the template render of an unrelated service moved.
        to_recreate = decide_worker_sync(
            prev_services, expected_services, changed_workers | rendered_changed
        ).to_recreate
        if to_recreate:
            self.workers.docker_client.compose.up(
                services=to_recreate,
                detach=True,
                pull="never",
                force_recreate=force_recreate,
            )

    def backup_restore_workers_supervisor(self, backup_manager: BackupManager):
        """
        Restore workers supervisor configuration from backup.

        Args:
            backup_manager: BackupManager instance containing backups
        """
        for backup in backup_manager.backups:
            backup_manager.restore(backup, force=True)
        # After the loop: announced up front, this line stood even when a restore raised and
        # the previous configuration was never put back.
        self.output.effect(f"Rolled back {len(backup_manager.backups)} workers configuration file(s)")

    def backup_workers_supervisor_conf(self) -> BackupManager:
        """
        Backup workers supervisor configuration files.

        Returns:
            BackupManager: Manager containing backed up files
        """
        backup_workers_manager = BackupManager(name="workers", backup_group_name="workers")
        backup_workers_manager.backup(self.workers.supervisor_config_path, bench_name=self.bench_name)

        if self.workers.supervisor_config_path.exists():
            for file_path in self.workers.config_dir.iterdir():
                file_path_abs = str(file_path.absolute())
                if not file_path.is_file():
                    continue
                if file_path_abs.endswith(".fm.supervisor.conf"):
                    from_path = file_path
                    backup_workers_manager.backup(from_path, bench_name=self.bench_name)
                    file_path.unlink()
        return backup_workers_manager

    def regenerate_workers_supervisor_conf(self):
        """Regenerate workers supervisor configuration by backing up existing config."""
        self.backup_workers_supervisor_conf()

    def ensure_workers_running_if_available(self):
        """Ensure workers are running if compose file exists and bench is running."""
        if self.workers.compose_file_manager.exists():
            services = self.workers.compose_file_manager.get_services_list()
            containers = self.workers.compose_file_manager.get_container_names().values()
            try:
                all_statuses = self.workers.docker_client.compose.get_all_services_status()
                running_statuses = {
                    status["Service"]: status["State"] for status in all_statuses if status.get("Name") in containers
                }
                workers_running = all(running_statuses.get(s) == "running" for s in services)
            except DockerException:
                workers_running = False

            if not workers_running:
                if self.is_running():
                    # Re-pin BEFORE compose up: a stopped worker, brought back up on the FILE's
                    # pin, is exactly how a bench ends up with the web tier on one image and the
                    # workers on another with no error and no log line.
                    from frappe_manager.site_manager.modules.deploy_orchestrator import (
                        pin_workers_to_current_deployment,
                    )

                    pin_workers_to_current_deployment(self.workers)
                    self.workers.docker_client.compose.up(
                        services=[],
                        detach=True,
                        pull="never",
                        force_recreate=False,
                    )

    def _fmx_cycle(self, service: str, docker_client_obj) -> None:
        """Restart this container's supervisor programs via fmx's kill ladder
        (SIGINT, then stopProcess after [workers].kill_timeout). Drain/
        suspend is handled globally by the caller, so fmx's own drain is
        disabled to avoid a second wait."""
        wc = self.workers.bench.bench_config.workers or WorkersConfig()
        # The service MUST be named. Every container mounts the same `/fm-sockets` volume, so a
        # bare `fmx restart` discovers every socket in it and restarts the web and socketio
        # processes too -- measured as three 2.5s bursts of 502s per worker cycle.
        cmd = (
            f"{FMX_BIN} restart --no-drain-workers --wait"
            f" --worker-kill-timeout {wc.kill_timeout}"
            f" --worker-kill-poll {wc.kill_poll}"
            f" {service}"
        )
        docker_client_obj.compose.exec(service=service, user="frappe", command=cmd, stream=False)

    def _cycle_supervisor_programs(self, service: str, docker_client_obj=None) -> None:
        """Non-force worker cycle: fmx's SIGINT ladder, falling back to
        supervisorctl on images that predate fmx."""
        try:
            self._fmx_cycle(service, docker_client_obj or self.docker_ops.docker_client)
            self.output.effect(f"Restarted supervisor processes - {service}")
        except Exception as e:
            # The exception was discarded entirely, so a genuine fmx failure -- supervisord down,
            # a kill-ladder error -- is reported as "old image?" and rerouted. The guess belongs
            # on the terminal; the actual cause belongs in the file.
            self.logger.debug(f"{service}: fmx cycle failed, falling back to supervisorctl: {e}")
            self.output.info(f"Fell back to supervisorctl for {service}: fmx restart unavailable (old image?)")
            is_restarted = self.restart_supervisor_service(service, docker_client_obj=docker_client_obj, force=False)
            if is_restarted:
                self.output.effect(f"Restarted supervisor processes - {service}")

    def restart_workers_containers_services(
        self, use_container_restart: bool = False, force: bool = False, recreate: bool = False
    ):
        """
        Restart workers and schedule containers.

        Args:
            use_container_restart: If True, restart the existing containers in place. If False,
                restart supervisor processes.
            force: If True, use aggressive restart (timeout=0 for container, stop+start for supervisor).
            recreate: If True, REPLACE the containers (`compose up --force-recreate`) instead of
                restarting them in place; takes priority over `use_container_restart`.
        """
        scheduler_service = [SiteServicesEnum.schedule.value]

        if recreate:
            self.docker_ops.docker_client.compose.up(
                services=scheduler_service, detach=True, pull="never", force_recreate=True
            )
        elif use_container_restart:
            self.docker_ops.restart_services(scheduler_service, force=force)
        else:
            for service in scheduler_service:
                self.output.change_head(f"Restarting worker service - {service}")
                if force:
                    is_restarted = self.restart_supervisor_service(service, force=force)
                    if is_restarted:
                        self.output.effect(f"Stopped and started supervisor processes - {service}")
                else:
                    self._cycle_supervisor_programs(service)

        # No workers compose file => no worker services. Without the exists() check ComposeFile
        # falls back to the template and hands back its placeholder service ("worker-name").
        if self.workers.compose_file_manager.exists():
            worker_services = self.workers.compose_file_manager.get_services_list()
        else:
            worker_services = []

        if recreate and worker_services:
            # Re-pin BEFORE compose up: `compose up --force-recreate` recreates onto whatever
            # the FILE says, not onto the bench's record, so a stale workers pin (a failed
            # rolling swap, a pin-only `fm ssl add`) would otherwise survive a
            # `restart --recreate` untouched -- the one guard `start`/`update` already apply to
            # every other bring-up of an existing workers compose, missing here until now.
            from frappe_manager.site_manager.modules.deploy_orchestrator import (
                pin_workers_to_current_deployment,
            )

            pin_workers_to_current_deployment(self.workers)

        for service in worker_services:
            self.output.change_head(f"Restarting worker service - {service}")

            if recreate:
                self.workers.docker_client.compose.up(
                    services=[service], detach=True, pull="never", force_recreate=True
                )
                self.output.effect(f"Recreated container - {service}")
            elif use_container_restart:
                timeout = 0 if force else 100
                self.workers.docker_client.compose.restart(services=[service], timeout=timeout)
                action = "Force restarted" if force else "Restarted"
                self.output.effect(f"{action} container - {service}")
            elif force:
                is_restarted = self.restart_supervisor_service(
                    service,
                    docker_client_obj=self.workers.docker_client,
                    force=force,
                )
                if is_restarted:
                    self.output.effect(f"Stopped and started supervisor processes - {service}")
            else:
                self._cycle_supervisor_programs(service, docker_client_obj=self.workers.docker_client)
