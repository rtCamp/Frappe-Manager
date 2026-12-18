import json
import platform
from pathlib import Path

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_SERVICES_DIRECTORY
from frappe_manager.docker import ComposeFile, DockerClient
from frappe_manager.migration_manager.migration_constants import MIGRATION_BENCH_STOP_TIMEOUT_SECONDS
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.output_manager.base import OutputHandler


class MigrationBench:
    def __init__(self, name: str, path: Path, output: OutputHandler | None = None) -> None:
        self.name = name
        self.path = path
        self.output = output
        self.compose_file_manager = ComposeFile(
            self.path / "docker-compose.yml",
            "docker-compose.tmpl",
        )
        self.docker = DockerClient(compose_file_path=self.compose_file_manager.compose_path, output=output)

        self.workers_compose_file_manager = ComposeFile(
            self.path / "docker-compose.workers.yml",
            "docker-compose.workers.tmpl",
        )
        self.workers_docker = DockerClient(
            compose_file_path=self.workers_compose_file_manager.compose_path,
            output=output,
        )

    @property
    def managed_compose_paths(self) -> list[Path]:
        """Compose files fm generates for a bench, filtered to those on disk.

        Not a ``docker-compose*.yml`` glob: that would also claim files fm never
        created, such as a user's own docker-compose.override.yml.
        """
        declared = [
            self.compose_file_manager.compose_path,
            self.workers_compose_file_manager.compose_path,
            self.path / "docker-compose.admin-tools.yml",
        ]
        return [path for path in declared if path.is_file()]

    @property
    def compose(self):
        assert self.docker.compose is not None
        return self.docker.compose

    @property
    def site_names(self) -> list[str]:
        """The sites this bench serves, read straight out of `bench_config.toml`.

        Raw TOML on purpose: a migration runs against whatever shape is on disk, which is by
        definition a shape the current model may refuse, so `BenchConfig` is not usable here.

        Falls back to the bench's own name when no `[sites]` table is recorded. That is the
        pre-decoupling shape every migration up to 1.0.0 was written against, where the bench name
        IS the site name, so the fallback keeps those benches behaving exactly as before. A bench
        that HAS the table may hold several sites, and may hold one whose name is not the bench's,
        which is the case that used to send every caller here looking for `sites/<bench>/` and
        finding nothing.
        """
        config_path = self.path / CLI_BENCH_CONFIG_FILE_NAME
        if not config_path.exists():
            return [self.name]

        try:
            import tomlkit

            sites = tomlkit.parse(config_path.read_text()).get("sites") or {}
        except Exception as e:
            if self.output:
                self.output.warning(f"Failed to read \\[sites] from bench_config.toml: {e}")
            return [self.name]

        return [str(site) for site in sites] or [self.name]

    @property
    def running(self) -> bool:
        services = self.compose_file_manager.get_services_list()
        running_status = self.get_services_running_status()

        if not running_status:
            return False

        for service in services:
            try:
                if not running_status[service] == "running":
                    return False
            except KeyError:
                return False
        return True

    @property
    def workers_running(self) -> bool:
        from frappe_manager.docker import DockerException

        services = self.workers_compose_file_manager.get_services_list()

        try:
            all_statuses = self.workers_docker.compose.get_all_services_status()
            containers = self.workers_compose_file_manager.get_container_names().values()
            running_status = {
                status["Service"]: status["State"] for status in all_statuses if status.get("Name") in containers
            }

            for service in services:
                if running_status.get(service) != "running":
                    return False
            return True
        except (DockerException, KeyError):
            return False

    def get_services_running_status(self) -> dict:
        from frappe_manager.docker import DockerException

        services = self.compose_file_manager.get_services_list()
        containers = self.compose_file_manager.get_container_names().values()

        try:
            all_statuses = self.compose.get_all_services_status()
            return {status["Service"]: status["State"] for status in all_statuses if status.get("Name") in containers}
        except DockerException:
            return {}

    def get_db_connection_info(self):
        from frappe_manager.utils.site import get_bench_db_connection_info

        return get_bench_db_connection_info(self.name, self.path)


class MigrationBenches:
    def __init__(self, benches_path: Path) -> None:
        self.benches_path = benches_path

    def get_all_benches(self, exclude: list[str] | None = None):
        exclude = exclude or []
        benches: dict[str, Path] = {}
        for dir in self.benches_path.iterdir():
            if dir.is_dir() and dir.parts[-1] not in exclude:
                name = dir.parts[-1]
                dir = dir / "docker-compose.yml"
                if dir.exists():
                    benches[name] = dir
        return benches

    def stop_benches(self, timeout: int = MIGRATION_BENCH_STOP_TIMEOUT_SECONDS, *, drain: bool = True) -> None:
        compose_list = self.get_all_benches()
        output = get_global_output_handler()
        services = None
        for name, compose_path in compose_list.items():
            bench = MigrationBench(name, compose_path.parent)
            if drain and bench.running:
                # Built lazily, only once a bench actually needs it: a host with nothing running
                # never pays for a ServicesManager/Bench/DeployOrchestrator it has no use for.
                if services is None:
                    from frappe_manager.services_manager.services import ServicesManager

                    services = ServicesManager(output_handler=output)
                    services.init()
                from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
                from frappe_manager.site_manager.modules.worker_drain import rq_suspended
                from frappe_manager.site_manager.site import Bench

                site_bench = Bench.get_object(
                    name, services, benches_path=self.benches_path, output_handler=output
                )
                orchestrator = DeployOrchestrator(site_bench, output_handler=output)
                # Resumed BEFORE the stop below, exactly like `fmx stop`: `rq:suspended` is a
                # redis key the bench's own RDB-persisted queue keeps, so clearing it after the
                # container is gone leaves it set for whatever starts the bench back up.
                with rq_suspended(orchestrator, output, action="migrate"):
                    pass
            bench.docker.compose.stop(timeout=timeout, stream=False)


class MigrationServicesManager:
    def __init__(self, services_path: Path = CLI_SERVICES_DIRECTORY):
        self.services_path = services_path

        template_name = "docker-compose.services.tmpl"

        if platform.system() == "Darwin":
            template_name = "docker-compose.services.osx.tmpl"

        self.compose_file_manager = ComposeFile(
            self.services_path / "docker-compose.yml",
            template_name,
        )
        self.docker = DockerClient(compose_file_path=self.compose_file_manager.compose_path)

    @property
    def compose(self):
        assert self.docker.compose is not None
        return self.docker.compose


# Lives in the bench's own directory, next to its compose files, not in bench_config.toml: this
# is a migration-retry concern, never something an operator reads or edits, and the config model's
# own persistence (tomlkit round-trip, schema validation) would be the wrong tool for a value that
# is written once and deleted on the very next success.
_WAS_RUNNING_MARKER_NAME = ".fm-migrate-was-running"


def record_bench_was_running(bench_path: Path, running: bool) -> None:
    """Capture whether `bench_path` was running the FIRST time a migration attempt reaches it.

    Only written once per pending migration: a failed attempt's own cleanup takes the bench down
    (migration_base.migrate_benches), and `fmx migrate` is then re-run as a brand-new process, so
    without a marker that SURVIVES the process the retry has no way to tell "stopped because it
    was always stopped" from "stopped because the last attempt stopped it". Overwriting an
    existing marker on a retry would record the latter as if it were the former.
    """
    marker = bench_path / _WAS_RUNNING_MARKER_NAME
    if marker.exists():
        return
    marker.write_text(json.dumps({"running": running}))


def consume_bench_was_running(bench_path: Path) -> bool:
    """Read-and-delete the marker `record_bench_was_running` left: the bench's migration just
    succeeded, so the fact only existed to survive a retry that is no longer needed. A missing or
    unreadable marker answers False -- nothing to restore, not "restore to stopped".
    """
    marker = bench_path / _WAS_RUNNING_MARKER_NAME
    if not marker.exists():
        return False
    try:
        was_running = bool(json.loads(marker.read_text()).get("running"))
    except (OSError, ValueError):
        was_running = False
    marker.unlink(missing_ok=True)
    return was_running


def bench_was_running_marker(bench_path: Path) -> bool | None:
    """Read-only peek at the marker `record_bench_was_running` left, WITHOUT consuming it --
    unlike `consume_bench_was_running`, a caller that only wants to know "did an earlier,
    unfinished migration attempt touch this bench" must not delete the fact a still-pending
    retry needs to restore the bench afterward. Returns the recorded ``running`` value, or
    None when there is no marker: "no migration left this behind", not "it was stopped".
    Its PRESENCE before `record_bench_was_running` runs again is itself the retry signal --
    a marker written fresh in the current attempt is not a leftover, one found already on
    disk is (`migration_base.migrate_benches`, `leftovers._maintenance_abandoned`).
    """
    marker = bench_path / _WAS_RUNNING_MARKER_NAME
    if not marker.exists():
        return None
    try:
        return bool(json.loads(marker.read_text()).get("running"))
    except (OSError, ValueError):
        return None

