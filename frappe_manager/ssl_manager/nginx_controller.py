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

# Nginx's own docs (nginx.org/en/docs/control.html) describe HUP as: the master checks the new
# config, starts new worker processes against it, and only THEN tells the old ones to shut down
# gracefully -- so by the time a new worker exists, the master has already stopped handing the
# old ones anything new. `nginx -s reload` itself only sends that signal and returns immediately;
# the reread/fork/signal happens in the master's own event loop afterward, asynchronously to the
# command that sent it. A new worker's PID is therefore the earliest point nginx itself
# guarantees new connections reach the new config, which is what reload() polls for below.
# Bounded like the exec calls above -- a daemon that still has not spawned a replacement worker
# after this long is wedged, not slow.
NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS = 10

# How often the worker-PID probe below repeats within NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS. New
# workers normally appear within milliseconds of the signal, so this only controls how fast a
# healthy reload is noticed, not how long a stuck one is tolerated.
NGINX_RELOAD_CONFIRM_POLL_SECONDS = 0.2

# A worker process overwrites its own argv in place with its title (the title itself is
# documented at nginx.org/en/docs/control.html), so /proc/<pid>/cmdline carries that exact text
# for either generation: "nginx: worker process" for one still taking connections, "nginx:
# worker process is shutting down" for one the master has told to drain. Read straight from
# /proc instead of `ps`: neither the bench nginx image nor jwilder/nginx-proxy is guaranteed to
# ship one, and /proc needs nothing beyond a shell and `tr`, which both (Debian-based) images
# have.
NGINX_WORKER_PROBE_COMMAND = (
    "sh -c 'for f in /proc/[0-9]*/cmdline; do "
    "c=$(tr \"\\0\" \" \" < \"$f\" 2>/dev/null); "
    "case \"$c\" in \"nginx: worker process\"*) p=${f#/proc/}; echo \"${p%/cmdline}\";; esac; "
    "done'"
)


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

    def _reload_failure_reason(self) -> str:
        """Why the reload failed, asked of nginx itself rather than assumed.

        Every failure here used to be reported as the docker-gen race, which is benign. A config
        nginx refuses outright is not: it means no reload can EVER succeed until the file is
        fixed, while the running config survives and hides it -- measured on a real host as a
        duplicated include that only surfaced, as 503 for every site, when something finally
        forced a reload hours later.
        """
        try:
            output = self.docker_client.compose.exec(
                service=self.service_name,
                command="nginx -t",
                stream=False,
                expected_failure=True,
                exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
            )
        except DockerException:
            return "nginx reload raced the docker-gen render; docker-gen's own notify completes the reload"
        lines = [
            line.strip()
            for line in (list(getattr(output, "stdout", None) or []) + list(getattr(output, "stderr", None) or []))
            if line.strip()
        ]
        problem = next((line for line in lines if "emerg" in line), "")
        if any("syntax is ok" in line for line in lines) and any("test is successful" in line for line in lines):
            return "nginx reload raced the docker-gen render; docker-gen's own notify completes the reload"
        return (
            "the proxy is running a config nginx will not load, so no reload can take effect until it is "
            f"fixed: {problem or 'nginx -t failed'}"
        )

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

        `nginx -s reload` only sends SIGHUP and returns immediately -- the master's reread,
        fork of new workers, and graceful shutdown of old ones all happen afterward, in its own
        event loop (nginx.org/en/docs/control.html). So the signal returning is not "reloaded";
        this polls for a new worker PID (NGINX_WORKER_PROBE_COMMAND) for up to
        NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS, which is the earliest point nginx itself
        guarantees new connections reach the new config -- the docs have the master starting new
        workers BEFORE it tells old ones to stop accepting connections. This deliberately does
        NOT wait for old workers to fully exit: they drain gracefully and may hold a long
        keep-alive or websocket connection open for minutes, which would make an ordinary reload
        look hung.

        Returns True when nginx was actually reloaded AND a new worker generation was confirmed
        serving; False when the service is not running, every reload attempt failed, or no new
        worker ever showed up within the bound -- so callers that report success to the operator
        are never telling them the new config is live before it actually is. A service that is
        not running also gets a warning here, once, so every caller gets it without printing its
        own.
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
            before_workers = self._worker_pids() or set()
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
                            self.output.warning(self._reload_failure_reason())
                        else:
                            time.sleep(0.5)
            else:
                self.docker_client.compose.exec(
                    service=self.service_name,
                    command="nginx -s reload",
                    stream=False,
                    exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
                )
            if reloaded and not self._new_worker_generation_confirmed(before_workers):
                reloaded = False
                self.output.warning(
                    f"{which} accepted the reload but no new nginx worker process appeared within "
                    f"{NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS}s; treating it as not reloaded"
                )
            if reloaded:
                self.output.effect(f"Reloaded {which}")
            return reloaded
        # Callers have no other way to learn the reload they just asked for never ran.
        self.output.warning(f"{which} is not running; the change is written but not applied until it starts")
        return False

    def _worker_pids(self) -> set[str] | None:
        """PIDs of nginx worker processes (either generation) in the container right now.

        None means the probe itself could not run -- e.g. the exec raced a container that just
        stopped -- which is NOT "no workers" and must not be read as one by a caller.
        """
        try:
            result = self.docker_client.compose.exec(
                service=self.service_name,
                command=NGINX_WORKER_PROBE_COMMAND,
                stream=False,
                exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
            )
        except DockerException:
            return None
        return {pid for pid in (line.strip() for line in result.stdout) if pid}

    def _new_worker_generation_confirmed(self, before: set[str]) -> bool:
        """Poll until a worker PID shows up that was not in `before`, bounded by
        NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS. See reload() for why that -- not old workers
        exiting -- is what "reloaded" means.
        """
        deadline = time.monotonic() + NGINX_RELOAD_CONFIRM_TIMEOUT_SECONDS
        while True:
            after = self._worker_pids()
            if after and after - before:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(NGINX_RELOAD_CONFIRM_POLL_SECONDS)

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
