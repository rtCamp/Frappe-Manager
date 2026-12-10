import json
import multiprocessing
import re
import time

from jinja2 import Template
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from frappe_manager import CLI_SERVICES_DIRECTORY, COMMON_SITE_CONFIG_FILE, CONTAINER_BENCH_DIR
from frappe_manager.docker import DockerClient, DockerException
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.site_manager.bench_config import BenchConfig, BenchRuntime
from frappe_manager.site_manager.exceptions import BenchOperationException
from frappe_manager.site_manager.modules.realip import trusted_ranges
from frappe_manager.utils.helpers import get_template_path
from frappe_manager.utils.site import host_bench_dir

# Custom worker queue names become supervisor program names
# (<bench>-frappe-<name>-worker) and compose services (<name>-worker); these
# would collide with the built-in programs.
_RESERVED_QUEUE_NAMES = {"default", "short", "long", "schedule"}
_QUEUE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


# A `supervisorctl status` answers in well under a second against a live daemon; this bounds
# the docker exec carrying it so a wedged supervisord (or docker daemon) fails ONE attempt
# of `is_supervisord_running`'s retry loop instead of hanging it forever -- the loop's own
# `timeout` iteration count is what governs how long the overall wait is allowed to take.
SUPERVISORCTL_STATUS_EXEC_TIMEOUT_SECONDS = 10


class CustomWorkerSpec(BaseModel):
    """Shape of one ``workers.<queue>`` entry in common_site_config.json."""

    model_config = ConfigDict(extra="forbid")

    timeout: int = Field(
        300, ge=1, description="RQ queue timeout; also the worker's supervisor stop grace (stopwaitsecs)."
    )
    background_workers: int | None = Field(None, ge=1, description="Process count override for this queue.")


def validate_custom_workers(raw) -> dict[str, dict]:
    """Validate common_site_config.json's ``workers`` key before it reaches the
    supervisor template, which subscripts entries blindly (a malformed entry
    otherwise crashes the render with a template traceback, or worse, renders a
    broken conf that only fails inside the container).

    Returns a normalized ``{queue: {"timeout": int, "background_workers": int | None}}``
    mapping. Raises ``ValueError`` naming the offending queue and key.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"common_site_config.json 'workers' must be an object of queue -> settings, got {type(raw).__name__}"
        )
    normalized: dict[str, dict] = {}
    for name, entry in raw.items():
        if not isinstance(name, str) or not _QUEUE_NAME_RE.match(name):
            raise ValueError(
                f"invalid custom worker queue name {name!r} in common_site_config.json 'workers' "
                "(allowed: letters, digits, '-' and '_', starting with a letter or digit)"
            )
        if name in _RESERVED_QUEUE_NAMES:
            raise ValueError(
                f"custom worker queue name {name!r} is reserved: it collides with the built-in "
                f"{name} worker/scheduler programs"
            )
        if not isinstance(entry, dict):
            raise ValueError(
                f'common_site_config.json workers.{name} must be an object like {{"timeout": 300}}, '
                f"got {type(entry).__name__}"
            )
        try:
            spec = CustomWorkerSpec(**entry)
        except ValidationError as e:
            first = e.errors()[0]
            loc = ".".join(str(p) for p in first.get("loc", ())) or "?"
            raise ValueError(
                f"common_site_config.json workers.{name}.{loc}: {first.get('msg', 'invalid value')}"
            ) from e
        normalized[name] = {"timeout": spec.timeout, "background_workers": spec.background_workers}
    return normalized


class BenchSupervisor:
    """Manages Supervisor process and worker configuration."""

    def __init__(
        self,
        docker_client: DockerClient,
        config: BenchConfig,
        bench_name: str,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize BenchSupervisor.

        Args:
            docker_client: Docker client for operations
            config: Bench configuration
            bench_name: Name of the bench
            output_handler: Optional output handler for displaying information
        """
        self.logger = get_logger(component="supervisor")
        self.docker_client = docker_client
        self.config = config
        self.bench_name = bench_name
        self.output = output_handler or get_global_output_handler()

    def is_supervisord_running(
        self,
        interval: int = 2,
        timeout: int = 30,
        service: str = "frappe",
        docker_client_obj: DockerClient | None = None,
    ) -> bool:
        """Whether ``service``'s own supervisord is accepting ``supervisorctl`` commands.

        Each bench code service (frappe, socketio, schedule) runs its own supervisord in its
        own container, so ``service`` and ``docker_client_obj`` must match the container being
        probed -- checking "frappe" while a worker container is still booting would read ready
        early. ``timeout`` is an iteration count, not a second count: elapsed time is
        ``timeout * interval`` seconds, because every loop short of the first sleeps once.
        """
        docker_client_obj = docker_client_obj or self.docker_client
        for i in range(timeout):
            try:
                status_command = "supervisorctl -c /opt/user/supervisord.conf status all"
                docker_client_obj.compose.exec(
                    service,
                    status_command,
                    user="frappe",
                    stream=False,
                    expected_failure=True,
                    exec_timeout=SUPERVISORCTL_STATUS_EXEC_TIMEOUT_SECONDS,
                )
                return True
            except DockerException as e:
                if any("frappe-bench" in s for s in e.output.combined):
                    return True
                time.sleep(interval)
                continue
        return False

    def restart_supervisor_service(
        self,
        service: str,
        docker_client_obj: DockerClient | None = None,
        timeout: int = 30,
        interval: int = 1,
        force: bool = False,
    ) -> bool:
        """
        Restart a supervisor service.

        Args:
            service: Service name to restart
            docker_client_obj: Optional Docker client (uses self.docker_client if None)
            timeout: Timeout in seconds for the socket check after restart; also the
                pre-restart supervisord-ready wait below, scaled to 600s on image runtime.
            interval: Check interval in seconds
            force: If True, stop then start processes (hard restart). If False, use restart command (graceful).

        Returns:
            True if restarted successfully, False otherwise

        Raises:
            BenchOperationException: If service not running or restart fails
        """
        if not docker_client_obj:
            docker_client_obj = self.docker_client

        try:
            all_statuses = docker_client_obj.compose.get_all_services_status()
            service_running = any(
                status["Service"] == service and status["State"] == "running" for status in all_statuses
            )
        except DockerException:
            service_running = False

        if not service_running:
            self.output.display_error(text=f"Service [fm.info]{service}[/fm.info] not running.")
            return False

        # Image runtime's entrypoint chowns the whole baked workspace before supervisord starts
        # listening (`BenchOrchestrator.verify_bench_server_responding` waits up to 600s for the
        # same reason on create); `fm start` returns as soon as the container is up, without that
        # wait, so a restart landing in the gap hits a socket nobody is listening on yet --
        # "refused connection", not "not running" -- and `supervisorctl` answers that with exit 4.
        wait_timeout = 600 if self.config.runtime == BenchRuntime.image else timeout
        if not self.is_supervisord_running(
            interval=interval, timeout=wait_timeout, service=service, docker_client_obj=docker_client_obj
        ):
            raise BenchOperationException(
                self.bench_name,
                message=(
                    f"Supervisord for {service} did not start accepting commands within "
                    f"{wait_timeout * interval}s; the container is up but its entrypoint has not "
                    f"finished. Check 'fmx logs {self.bench_name}' for where it stopped."
                ),
            )

        if force:
            stop_command = "supervisorctl -c /opt/user/supervisord.conf stop all"
            start_command = "supervisorctl -c /opt/user/supervisord.conf start all"
            try:
                docker_client_obj.compose.exec(service=service, user="frappe", command=stop_command, stream=False)
                docker_client_obj.compose.exec(service=service, user="frappe", command=start_command, stream=False)
            except DockerException as e:
                raise BenchOperationException(
                    self.bench_name,
                    message=f"Failed to force restart supervisor for {service} service: {e!s}",
                )
        else:
            restart_supervisor_command = "supervisorctl -c /opt/user/supervisord.conf restart all"
            try:
                docker_client_obj.compose.exec(
                    service=service,
                    user="frappe",
                    command=restart_supervisor_command,
                    stream=False,
                )
            except DockerException as e:
                raise BenchOperationException(
                    self.bench_name,
                    message=f"Failed to restart supervisor for {service} service: {e!s}",
                )

        socket_path = f"/fm-sockets/{service}.sock"
        for _ in range(timeout):
            try:
                docker_client_obj.compose.exec(
                    service=service,
                    user="frappe",
                    command=f"test -e {socket_path}",
                    stream=False,
                    expected_failure=True,
                )
                return True
            except DockerException:
                time.sleep(interval)

        # The socket alone can go missing for reasons that say nothing about health (a dev
        # bench's web program never creates one). Re-run the same liveness check the top of
        # this method trusts, and only warn when THAT also says the service is not up.
        try:
            statuses = docker_client_obj.compose.get_all_services_status()
            still_running = any(
                status["Service"] == service and status["State"] == "running" for status in statuses
            )
        except DockerException:
            still_running = False

        if not still_running:
            self.output.warning(
                f"Supervisor socket {socket_path} not found after restart, and {service} is not reported running",
            )
        return True

    def _get_gunicorn_workers(self) -> int:
        import psutil

        cpus = multiprocessing.cpu_count()
        ram_gb = psutil.virtual_memory().total / (1024**3)
        ram_based = max(1, int(ram_gb * 1024 / 256))
        return min(cpus, ram_based)

    def _get_gunicorn_threads(self) -> int:
        cpus = multiprocessing.cpu_count()
        return max(2, min(cpus, 4))

    def _get_default_max_requests(self, workers: int) -> int:
        return 1000

    def _compute_max_requests_jitter(self, max_requests: int) -> int:
        return int(max_requests * 0.1)

    def _can_enable_multi_queue_consumption(self, bench_path) -> bool:
        return True

    def generate_supervisor_config(self, bench_path, user="frappe", skip_redis=True) -> tuple[str, dict]:
        from pathlib import Path

        bench_dir = host_bench_dir(Path(bench_path).resolve())
        common_site_config_path = bench_dir / "sites" / COMMON_SITE_CONFIG_FILE

        config = {}
        if common_site_config_path.exists():
            try:
                config = json.loads(common_site_config_path.read_text())
            except Exception as e:
                # Silently rendering from pure defaults drops every custom queue and gunicorn
                # override the operator put in this file, and the first sign of it is a worker
                # that stopped existing after a restart.
                self.output.warning(
                    f"Could not read {COMMON_SITE_CONFIG_FILE} ({e}); supervisor is being rendered from "
                    "defaults, so custom workers and gunicorn settings in that file are not applied."
                )

        web_worker_count = config.get("gunicorn_workers", self._get_gunicorn_workers())
        max_requests = config.get("gunicorn_max_requests", self._get_default_max_requests(web_worker_count))
        # gthread worker class: each worker handles multiple concurrent requests via threads.
        # Frappe is IO-bound (DB/Redis heavy) and its concurrency_limiter reads --threads from
        # the gunicorn master cmdline, so gthread is the intended worker type.
        gunicorn_threads = config.get("gunicorn_threads", self._get_gunicorn_threads())
        # Chosen for the operator from host CPU count unless their config overrides it, written
        # into the rendered conf, and never stated anywhere.
        self.output.info(
            f"Gunicorn: {web_worker_count} worker(s), {gunicorn_threads} thread(s), "
            f"max_requests {max_requests}"
        )

        context = {
            "bench_dir": CONTAINER_BENCH_DIR,
            "sites_dir": f"{CONTAINER_BENCH_DIR}/sites",
            "user": user,
            "use_rq": True,
            "http_timeout": config.get("http_timeout", 120),
            "node": f"{CONTAINER_BENCH_DIR}/.fnm/aliases/default/bin/node",
            "webserver_port": config.get("webserver_port", 80),
            "gunicorn_workers": web_worker_count,
            "gunicorn_max_requests": max_requests,
            "gunicorn_max_requests_jitter": self._compute_max_requests_jitter(max_requests),
            "gunicorn_threads": gunicorn_threads,
            "bench_name": "frappe-bench",
            "background_workers": config.get("background_workers") or 1,
            "bench_cmd": "/opt/user/.bin/bench",
            "workers": validate_custom_workers(config.get("workers")),
            "multi_queue_consumption": self._can_enable_multi_queue_consumption(bench_path),
            # Frappe forks `bench flow-server` itself (flow_server_manager = "local") detached
            # from after_install/after_migrate, with nothing to restart it, so it dies whenever
            # the container is recreated; this program runs it under supervisor instead, and
            # `get_commmon_site_config_data` points flow_server_manager at "supervisor" so frappe
            # stops forking its own copy. Three things the rendered command cannot be read
            # without, all measured on a host: it runs `bench flow-server serve`, never the
            # `flow` binary directly, because frappe builds the daemon's whole environment
            # (tenant map, policy, redis url) first and the bare binary refuses with "the
            # 'deployed' profile requires auth"; it goes through a LOGIN shell, because `bench`
            # lives at /opt/user/.bin and is not on supervisor's own PATH; and `startsecs=0`
            # pairs with `autorestart=unexpected` so the clean exit-0 a pre-v16 bench takes
            # (no `flow` binary) settles as EXITED instead of BACKOFF -- supervisor calls any
            # exit inside its start window "too quick" whatever the exit code is.
            "flow_server": self.config.flow_server,
            "supervisor_startretries": 10,
        }

        template_path = get_template_path("supervisor.conf.tmpl")
        return Template(template_path.read_text()).render(**context), context

    def setup_supervisor(self, bench_path, force: bool = False, use_run: bool = False) -> None:
        import configparser
        from pathlib import Path

        bench_dir = host_bench_dir(Path(bench_path).resolve())
        config_dir = bench_dir / "config"

        self.output.change_head("Checking supervisor configuration")

        fm_confs_exist = any(config_dir.glob("*.fm.supervisor.conf")) if config_dir.exists() else False
        if fm_confs_exist and not force:
            return

        self.output.change_head("Configuring supervisor configs")
        try:
            rendered, context = self.generate_supervisor_config(bench_path)
        except Exception as e:
            raise BenchOperationException(self.bench_name, f"Failed to configure supervisor: {e}")

        config_dir.mkdir(parents=True, exist_ok=True)
        parsed = configparser.ConfigParser(allow_no_value=True, strict=False, interpolation=None)
        parsed.read_string(rendered)
        self._write_split_configs(parsed, config_dir)
        self._write_gunicorn_wrapper(config_dir, context)
        newrelic = self.config.get_telemetry_config("newrelic")
        if newrelic and newrelic.enabled and newrelic.license_key:
            self._write_newrelic_config(config_dir)

    def setup_newrelic(self, bench_path, force: bool = False) -> None:
        """Refresh the gunicorn wrapper and, when the agent is on, seed its config.

        ``force`` reaches `newrelic.ini` alone: see `_write_newrelic_config`, which owns the
        never-clobber rule. The wrapper itself is fm's and is always rewritten -- it carries the
        gunicorn sizing and the proxy-trust decision, not user tuning.
        """
        from pathlib import Path

        bench_dir = host_bench_dir(Path(bench_path).resolve())
        config_dir = bench_dir / "config"
        config_dir.mkdir(parents=True, exist_ok=True)

        self.output.change_head("Refreshing the gunicorn wrapper")

        try:
            _, context = self.generate_supervisor_config(bench_path)
        except Exception as e:
            raise BenchOperationException(self.bench_name, f"Failed to read bench config for NewRelic setup: {e}")

        self._write_gunicorn_wrapper(config_dir, context)

        newrelic = self.config.get_telemetry_config("newrelic")
        # `_write_newrelic_config` leaves an existing file alone unless forced -- that is its
        # whole point -- so the agent being enabled is not evidence the file was written.
        wrote_newrelic = bool(newrelic and newrelic.enabled and newrelic.license_key) and self._write_newrelic_config(
            config_dir, force=force
        )

        # This method writes the gunicorn wrapper and, when the agent is on and the file is not
        # already the operator's, newrelic.ini. It never touches the split supervisor configs,
        # which is what the old wording claimed.
        if wrote_newrelic:
            self.output.print("Refreshed the gunicorn wrapper and seeded newrelic.ini")
        else:
            self.output.print("Refreshed the gunicorn wrapper")

    def _write_split_configs(self, config, config_dir) -> None:
        import configparser
        import io
        from pathlib import Path

        # One file per program, named for the compose service that must run it: a container starts
        # supervisord against its own `<SERVICE_NAME>.fm.supervisor.conf` (the frappe container
        # against `web.*`). The flow-server daemon keeps a file of its own instead, because a DEV
        # bench's frappe container links the IMAGE's dev config and never reads `web.*` at all --
        # the image links the flow file in both environments (Docker/frappe/user-script.sh).
        grouped: dict[str, list[str]] = {}
        for section_name in config.sections():
            if section_name.startswith("group:"):
                continue

            delimiter = "-node-" if "-node-" in section_name else "-frappe-"
            file_name_prefix = section_name.split(delimiter)[-1]
            file_name = (
                file_name_prefix + ".workers.fm.supervisor.conf"
                if "worker" in section_name
                else file_name_prefix + ".fm.supervisor.conf"
            )
            grouped.setdefault(file_name, []).append(section_name)

        written_files: set[str] = set()
        for file_name, section_names in grouped.items():
            file_config = configparser.ConfigParser(allow_no_value=True, strict=False, interpolation=None)
            for section_name in section_names:
                file_config.add_section(section_name)
                for key, value in config.items(section_name):
                    file_config.set(section_name, key, value)

            buf = io.StringIO()
            file_config.write(buf)
            Path(config_dir / file_name).write_text(buf.getvalue())
            written_files.add(file_name)
            self.logger.info(f"Split supervisor conf {', '.join(section_names)} => {file_name}")

        # Reconcile removals: a queue deleted from common_site_config.json must not leave its old
        # conf behind -- the workers compose (and thus the running containers) is generated from
        # these files. `flow-server.fm.supervisor.conf` is swept for a different reason: benches
        # built before the program moved into the frappe service's file carry one no container
        # ever loaded, and leaving it would have supervisord in TWO containers claim the daemon
        # the day that file is loaded by anything.
        for pattern in ("*.workers.fm.supervisor.conf", "flow-server.fm.supervisor.conf"):
            for stale in Path(config_dir).glob(pattern):
                if stale.name not in written_files:
                    stale.unlink()
                    self.logger.info(f"Removed stale supervisor conf {stale.name}")
                    # This delete is why a worker container disappears on the next sync, and it
                    # was file-only -- so the container vanished with no visible cause.
                    self.output.info(f"Dropped supervisor conf {stale.name}; its worker will not be recreated")

    def _write_newrelic_config(self, config_dir, force: bool = False) -> bool:
        """Seed `config/newrelic.ini`, ONCE.

        The file is the user's, not fm's: agent tuning (sampling, tracer thresholds, ignored
        status codes) is exactly the kind of thing an operator edits per bench, and a rewrite
        on every enable would silently discard it. So an existing file is LEFT ALONE and
        `force` is the only way to restore the template. Disabling never deletes it either --
        an off/on cycle keeps your edits, and a genuinely orphaned file is `fm prune`'s job.

        It deliberately carries no `license_key`. The credential lives in exactly one place,
        the container environment (NEWRELIC_LICENSE_KEY -> NEW_RELIC_LICENSE_KEY, exported by
        fm-web-server.sh), because two homes means a changed key updates one and the file wins:
        the agent reads NEW_RELIC_CONFIG_FILE, so a stale key in here would quietly outrank the
        one the user just passed.
        """
        import configparser
        import io
        from pathlib import Path

        target = Path(config_dir) / "newrelic.ini"
        if target.exists() and not force:
            # The reason enabling New Relic appeared to change nothing, file-only until now.
            self.logger.info("Kept existing newrelic.ini (user-owned; pass force to regenerate)")
            self.output.info("Kept your existing newrelic.ini; pass --force-config to regenerate it")
            return False

        cfg = configparser.RawConfigParser()

        cfg.add_section("newrelic")
        cfg.set("newrelic", "app_name", f"Frappe - {self.bench_name}")
        cfg.set("newrelic", "monitor_mode", "true")
        cfg.set("newrelic", "high_security", "false")
        cfg.set("newrelic", "log_file", f"{CONTAINER_BENCH_DIR}/logs/newrelic-agent.log")
        cfg.set("newrelic", "log_level", "info")
        cfg.set("newrelic", "startup_timeout", "0.0")
        cfg.set("newrelic", "shutdown_timeout", "2.5")
        cfg.set("newrelic", "distributed_tracing.enabled", "true")
        cfg.set("newrelic", "span_events.max_samples_stored", "2000")
        cfg.set("newrelic", "datastore_tracer.instance_reporting.enabled", "true")
        cfg.set("newrelic", "datastore_tracer.database_name_reporting.enabled", "true")

        cfg.add_section("transaction_tracer")
        cfg.set("transaction_tracer", "enabled", "true")
        cfg.set("transaction_tracer", "transaction_threshold", "apdex_f")
        cfg.set("transaction_tracer", "record_sql", "obfuscated")
        cfg.set("transaction_tracer", "stack_trace_threshold", "0.5")
        cfg.set("transaction_tracer", "explain_enabled", "true")
        cfg.set("transaction_tracer", "explain_threshold", "0.5")
        cfg.set("transaction_tracer", "attributes.enabled", "true")
        cfg.set(
            "transaction_tracer",
            "attributes.include",
            "request.headers.x-frappe-request-id request.uri request.method",
        )
        cfg.set(
            "transaction_tracer",
            "attributes.exclude",
            "request.headers.authorization request.headers.cookie",
        )

        cfg.add_section("error_collector")
        cfg.set("error_collector", "enabled", "true")
        cfg.set("error_collector", "ignore_status_codes", "100-102 200-208 226 300-308 404")
        cfg.set(
            "error_collector",
            "expected_classes",
            ("frappe.exceptions.ValidationError frappe.exceptions.PermissionError frappe.exceptions.DoesNotExistError"),
        )
        cfg.set("error_collector", "attributes.enabled", "true")
        cfg.set("error_collector", "max_event_samples_stored", "100")

        buf = io.StringIO()
        cfg.write(buf)
        target.write_text(buf.getvalue())
        self.logger.info("Generated newrelic.ini")
        return True

    def _write_gunicorn_wrapper(self, config_dir, context: dict) -> bool:
        from pathlib import Path

        gunicorn_args = (
            f"-b 0.0.0.0:{context['webserver_port']}"
            f" -w {context['gunicorn_workers']}"
            f" --worker-class=gthread"
            f" --threads {context['gunicorn_threads']}"
            f" --max-requests {context['gunicorn_max_requests']}"
            f" --max-requests-jitter {context['gunicorn_max_requests_jitter']}"
            f" -t {context['http_timeout']}"
            f" --graceful-timeout 30"
            # Two jobs. Lifts gunicorn's 2s default, which forced nginx to rebuild the upstream
            # conn after every >2s idle gap on a quiet bench, and stays LONGER than bench nginx's
            # upstream keepalive_timeout (4s now, 60s in nginx images before 1.0.0): nginx must always
            # be the side that closes an idle kept-alive conn, or it can reuse one gunicorn just closed.
            f" --keep-alive 65"
            # Heartbeat file on tmpfs, not the container's overlay fs: gthread/sync workers touch
            # it every second, and on a busy overlay mount that write can stall long enough for
            # the arbiter to kill a healthy worker with a spurious WORKER TIMEOUT.
            f" --worker-tmp-dir /dev/shm"
            # --preload loads the WSGI app in gunicorn's master before forking, and the New
            # Relic harvest thread doesn't survive fork(): the templated post_fork hook
            # re-registers per worker, and is seeded once since it's a file an operator may extend.
            f" frappe.app:application --preload"
        )

        # gunicorn trusts X-Forwarded-Proto from the bench's own nginx (a peer container, not
        # 127.0.0.1, gunicorn's default trust) whenever the HOST has a trusted front configured --
        # otherwise the post-login redirect, session cookie Secure flag, and OAuth's advertised
        # endpoints stay on http. Bench-wide, not per-certificate: one gunicorn serves every domain
        # the bench has, and the global proxy only forwards a real (non-forged) scheme once a
        # trusted peer is configured (fm-forwarded-trust.conf, see realip.py), so the host fact is
        # the right scope -- not a per-certificate flag. Resolved inside the container at
        # gunicorn-start time (see fm-web-server.sh.tmpl), not here: nginx's `site-network` address
        # is dynamic and Docker only guarantees it current from inside a running container.
        # The script targets `nginx-site`, not bare `nginx` (which also answers on the shared
        # fm-frontend-network and would round-robin trust across every bench), and omits
        # --forwarded-allow-ips rather than falling back to gunicorn's trust-everyone wildcard.
        trust_forwarded_proto = bool(trusted_ranges(CLI_SERVICES_DIRECTORY / "nginx-proxy" / "confd"))

        template_path = get_template_path("fm-web-server.sh.tmpl")
        script = Template(template_path.read_text()).render(
            bench_dir=context["bench_dir"],
            gunicorn_args=gunicorn_args,
            bench_name=self.bench_name,
            trust_forwarded_proto=trust_forwarded_proto,
        )

        wrapper_path = Path(config_dir) / "fm-web-server.sh"
        if wrapper_path.exists() and wrapper_path.read_text() == script:
            return False

        wrapper_path.write_text(script)
        wrapper_path.chmod(0o755)
        self.logger.info("Generated gunicorn.sh wrapper")
        return True

    def refresh_gunicorn_wrapper(self, bench_path) -> bool:
        """Rewrite `fm-web-server.sh` alone from the host's current trusted-proxy set. True on change.

        The wrapper carries gunicorn's forwarded-proto trust, which is a HOST fact, so the command
        that changes that fact has to rewrite this file -- nothing else does, and `fm restart` only
        re-execs whatever the file already says. Deliberately narrower than `setup_supervisor`:
        that one re-renders every split conf from fm's bundled templates, which would silently
        push an upgrade's template changes onto a bench nobody asked to reconfigure.
        """
        from pathlib import Path

        config_dir = host_bench_dir(Path(bench_path).resolve()) / "config"
        if not config_dir.is_dir():
            return False

        _, context = self.generate_supervisor_config(bench_path)
        return self._write_gunicorn_wrapper(config_dir, context)
