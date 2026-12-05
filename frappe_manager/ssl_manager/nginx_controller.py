"""
Controls nginx process operations (reload/restart).

This module separates nginx control operations from configuration reading,
following the Single Responsibility Principle and improving testability.
"""

import time

from frappe_manager.docker import ComposeFile, DockerClient, DockerException
from frappe_manager.output_manager import OutputHandler, get_global_output_handler

# A reload signals a process already running inside a healthy container (docker-gen's
# `kill -HUP`, nginx's `-s reload`): both are sub-second operations against anything actually
# alive. Nothing about a reload is legitimately slow, so unlike a pull or a recreate this stays
# tight -- only a wedged daemon or a crash-looping proxy would ever take longer.
NGINX_RELOAD_EXEC_TIMEOUT_SECONDS = 10


class NginxController:
    """
    Controls nginx process operations.

    This class is responsible only for controlling the nginx process
    (reload, restart). It does not handle configuration or path management.

    Attributes:
        service_name: Name of the nginx service in docker-compose
        compose_file_manager: The compose file manager
        docker_client: The docker client for operations
    """

    def __init__(
        self,
        service_name: str,
        compose_file_manager: ComposeFile,
        docker_client: DockerClient,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize the nginx controller.

        Args:
            service_name: Name of the nginx service (e.g., 'nginx', 'nginx-proxy')
            compose_file_manager: The compose file manager
            docker_client: The docker client for operations
            output_handler: Optional output handler for display operations
        """
        self.service_name = service_name
        self.compose_file_manager = compose_file_manager
        self.docker_client = docker_client
        self.output = output_handler or get_global_output_handler()

    def reload(self) -> bool:
        """
        Reload nginx configuration without stopping the service.

        For jwilder/nginx-proxy, PID 1 is forego, which treats SIGHUP as
        shutdown: signaling it restarts the whole container and drops every
        bench it fronts for seconds. Instead, signal docker-gen directly (it
        re-renders default.conf and notifies nginx when the render changed)
        and follow with a graceful nginx reload to also cover vhost.d
        content-only edits, which leave default.conf byte-identical.
        Regular nginx uses the standard reload signal.

        Returns True when nginx was actually reloaded, False when the service is not
        running or every reload attempt failed, so callers that report success to the
        operator can tell the difference instead of claiming a reload that never happened.
        A service that is not running also gets a warning here, once, so every caller
        gets it without printing its own.
        """
        # Named, because a bench command reloads BOTH nginxes -- the bench's own and the shared
        # proxy -- and two identical "Reloading nginx" lines read as one reload done twice.
        # Either proxy service name: a pre-v1.0.0 install (or a v1.0.0 rollback, which restores
        # the pre-rename compose) still calls it `global-nginx-proxy`, the exact same
        # docker-gen-backed image under its old name, not a different service.
        is_docker_gen_proxy = self.service_name in ("nginx-proxy", "global-nginx-proxy")
        which = "the global proxy" if is_docker_gen_proxy else "bench nginx"
        self.output.change_head(f"Reloading {which}")

        if self.docker_client.compose.is_service_running(self.service_name):
            reloaded = True
            if is_docker_gen_proxy:
                self.docker_client.compose.exec(
                    service=self.service_name,
                    command="sh -c 'kill -HUP $(pidof docker-gen)'",
                    stream=False,
                    exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
                )
                # Follow-up graceful reload for vhost.d content-only edits
                # (those leave default.conf byte-identical, so docker-gen sends
                # no notify). When default.conf DID change, docker-gen may be
                # mid-write here and the reload fails its config read; that is
                # harmless (nginx keeps the old config and docker-gen's own
                # notify reloads it), so retry briefly and then let it go.
                for attempt in range(3):
                    try:
                        # Only the retried attempts are routine (docker-gen may still be
                        # writing the config); the last attempt's failure is the real
                        # outcome reported below, so it is not marked expected.
                        self.docker_client.compose.exec(
                            service=self.service_name,
                            command="nginx -s reload",
                            stream=False,
                            expected_failure=attempt < 2,
                            exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
                        )
                        break
                    except DockerException:
                        if attempt == 2:
                            reloaded = False
                            self.output.warning(
                                "nginx reload raced the docker-gen render; docker-gen's own notify completes the reload"
                            )
                        else:
                            time.sleep(0.5)
            else:
                self.docker_client.compose.exec(
                    service=self.service_name,
                    command="nginx -s reload",
                    stream=False,
                    exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
                )
            if reloaded:
                self.output.effect(f"Reloaded {which}")
            return reloaded
        # Callers have no other way to learn the reload they just asked for never ran.
        self.output.warning(f"{which} is not running; the change is written but not applied until it starts")
        return False

    def restart(self):
        """
        Restart the nginx service.

        This completely stops and starts the nginx container, which will
        interrupt active connections but ensures a clean restart.
        """
        self.output.change_head("Restarting nginx")

        if self.docker_client.compose.is_service_running(self.service_name):
            self.docker_client.compose.restart(services=[self.service_name], stream=False)
            # Past tense, and said ONCE: this used to repeat the spinner head verbatim, after the
            # restart had already returned.
            self.output.effect("Restarted nginx")
        else:
            # Restarting a stopped service is a silent no-op, so a certificate could be reported
            # "added" having never been served.
            self.output.warning(
                f"{self.service_name} is not running, so the new configuration is not being served yet; "
                "start the bench to pick it up."
            )
