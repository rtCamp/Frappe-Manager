from pathlib import Path

from rich.box import Box

from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.utils import helpers


class BenchException(FrappeManagerException):
    """Base exception for all bench-related errors."""

    def __init__(
        self,
        bench_name: str,
        message: str,
        prefix_bench_name: bool = True,
        suggestions: list[str] | None = None,
    ):
        self.message = message

        if prefix_bench_name:
            self.message = f"[fm.info][bold]{bench_name} :[/bold][/fm.info] {message}"

        super().__init__(self.message, suggestions=suggestions)


class BenchServiceNotRunning(BenchException):
    """Raised when a required bench service is not running."""

    def __init__(
        self,
        bench_name: str,
        service: str,
        message: str = "Service {} not running.",
    ):
        self.bench_name = bench_name
        self.service = service
        self.message = message.format(self.service)
        super().__init__(self.bench_name, self.message)


class BenchNotFoundError(FileNotFoundError, BenchException):
    """Raised when bench directory is not found at expected location."""

    def __init__(
        self,
        bench_name: str,
        path: Path,
        message: str = "Bench not found at {}.",
    ):
        self.bench_name = bench_name
        self.path = path
        self.message = message.format(self.path)
        # Chain explicitly, NOT via super(). `FileNotFoundError` precedes `BenchException` in
        # the MRO, so `super().__init__(name, message)` reaches `OSError.__init__`, which reads
        # two positional args as (errno, strerror) and renders the bench name as a bogus
        # "[Errno nope.localhost]" prefix. It also skips `FrappeManagerException.__init__`
        # entirely, leaving no `.details`, which the top-level handler in main.py reads -- so
        # every "bench not found" ended in an AttributeError traceback and logged nothing.
        BenchException.__init__(
            self,
            self.bench_name,
            self.message,
            # The harder error of the two: a name that is WRONG has no obvious next step, while a
            # name that is absent already names one. Nothing here can guess the intended bench, so
            # it points at the command that lists them.
            suggestions=["Run 'fmx list' to see the benches on this host"],
        )

    # A name that does not exist is a wrong command line, not a failure of the work: the same
    # mistake caught by Click (a value outside an allowed set) already exits 2, and answering it
    # with 1 here made the number depend on which half noticed.
    exit_code = 2


class BenchConfigNotFoundError(FileNotFoundError, BenchException):
    """Raised when a bench directory exists but carries no bench_config.toml.

    The half-created state a failed `fm create` leaves behind: containers and a compose file, no
    config. Without this the loader raised a bare `FileNotFoundError` and every command reported
    `Unexpected Error [Errno 2] No such file or directory`, naming neither the bench nor the file
    nor the way out. `fm delete` does not go through this loader, so it still cleans such a bench
    up, which is why the message names it.
    """

    def __init__(self, bench_name: str, path: Path):
        self.bench_name = bench_name
        self.path = path
        self.message = (
            f"No bench config at {path}. The bench directory exists but is not fully created, "
            f"which is what a failed 'fmx create' leaves behind. Remove it with: "
            f"fmx delete {bench_name} --yes"
        )
        # Chain explicitly, NOT via super(): see BenchNotFoundError above for why the MRO makes
        # `super().__init__` render a bogus "[Errno <bench name>]" prefix and drop `.details`.
        BenchException.__init__(self, self.bench_name, self.message)


class BenchRemoveDirectoryError(BenchException):
    """Raised when bench directory removal fails."""

    def __init__(
        self,
        bench_name: str,
        path: Path,
        message: str = "Remove dirs failed at {}.",
    ):
        self.bench_name = bench_name
        self.path = path
        self.message = message.format(self.path)
        super().__init__(self.bench_name, self.message)


class BenchWorkersSupervisorConfigurtionNotFoundError(BenchException):
    """Raised when supervisor worker configuration file is not found."""

    def __init__(
        self,
        bench_name: str,
        config_dir: str,
        message: str = "Superviosrd workers configuration not found in {}.",
    ):
        self.bench_name = bench_name
        self.config_dir = config_dir
        self.message = message.format(self.config_dir)
        super().__init__(self.bench_name, self.message)


class AdminToolsFailedToStart(BenchException):
    """Raised when admin tools (mailpit, adminer, redis-queue-dashboard) fail to start.

    ``compose_path`` and ``services`` carry the same context the old
    ``DockerComposeProjectFailedToStartError`` did, so callers keep naming what failed. That
    class lived in ``frappe_manager/compose_project/``, a directory holding nothing but its
    own exceptions file after the ``ComposeProject`` class it served was removed. Admin tools
    were its only caller, and this file already owned the concern.
    """

    def __init__(self, bench_name, compose_path=None, services=None, message="Failed to start admin tools"):
        self.bench_name = bench_name
        self.compose_path = compose_path
        self.services = list(services or [])
        named = f" ({', '.join(self.services)})" if self.services else ""
        self.message = f"{message.rstrip('.')}{named}."
        super().__init__(self.bench_name, self.message)


class AdminToolsProbeUnavailable(BenchException):
    """Raised when the bench nginx is down, so whether the admin tools work cannot be determined.

    Admin tools are only reachable through the bench nginx, so a dead nginx means they are
    genuinely unserved AND unprobeable. This is deliberately not `AdminToolsFailedToStart`: fm
    used to report a dead nginx as an admin-tools failure while `docker ps` showed the tools
    healthy, which sent debugging at the wrong component (rtCamp/Frappe-Manager#481).
    """

    def __init__(self, bench_name):
        self.bench_name = bench_name
        self.message = (
            "Bench nginx is not running, so the admin tools cannot be served or checked. "
            "Start it with 'fmx restart <bench> --nginx --recreate' and check its logs "
            "with 'fmx logs <bench> --service nginx'."
        )
        super().__init__(self.bench_name, self.message)


class AdminToolsFailedToStop(BenchException):
    """Raised when admin tools containers fail to stop."""

    def __init__(self, bench_name, compose_path=None, services=None, message="Failed to stop admin tools"):
        self.bench_name = bench_name
        self.compose_path = compose_path
        self.services = list(services or [])
        named = f" ({', '.join(self.services)})" if self.services else ""
        self.message = f"{message.rstrip('.')}{named}."
        super().__init__(self.bench_name, self.message)


class BenchSSLCertificateAlreadyIssued(BenchException):
    """Raised when attempting to issue an SSL certificate that already exists."""

    def __init__(self, bench_name, message="SSL Certificate already issued."):
        self.bench_name = bench_name
        self.message = message
        super().__init__(self.bench_name, self.message)


class BenchSSLCertificateNotIssued(BenchException):
    """Raised when SSL certificate operation requires an issued certificate but none exists."""

    def __init__(self, bench_name, message="No SSL Certificate issued."):
        self.bench_name = bench_name
        self.message = message
        super().__init__(self.bench_name, self.message)


class BenchAttachTocontainerFailed(BenchException):
    """Raised when attaching to a container fails."""

    def __init__(self, bench_name, service_name, message="Attach to {} service container failed."):
        self.bench_name = bench_name
        self.service_name = service_name
        self.message = message.format(self.service_name)
        super().__init__(self.bench_name, self.message)


class BenchNotRunning(BenchException):
    """Raised when bench services are required to be running but are not."""

    def __init__(self, bench_name, message="Bench services not running."):
        self.bench_name = bench_name
        self.message = message
        super().__init__(self.bench_name, self.message)


class BenchFailedToRemoveDevPackages(BenchException):
    """Raised when pip uninstall of development packages fails."""

    def __init__(self, bench_name, message="Not able pip uninstall dev packages."):
        self.bench_name = bench_name
        self.message = message
        super().__init__(self.bench_name, self.message)


class BenchFailedToInstallDevPackages(BenchException):
    """Raised when pip install of development packages fails."""

    def __init__(self, bench_name, message="Not able pip install dev packages."):
        self.bench_name = bench_name
        self.message = message
        super().__init__(self.bench_name, self.message)


class BenchOperationException(BenchException):
    """Base exception for bench operations that may include subprocess output."""

    def __init__(
        self,
        bench_name,
        message: str,
        print_combined: bool = True,
        print_stdout: bool = False,
        print_stderr: bool = False,
        *,
        suggestions: list[str] | None = None,
    ):
        self.bench_name = bench_name
        self.message = message
        self.print_stdout = print_stdout
        self.print_stderr = print_stderr
        self.print_combined = print_combined
        self.output = None
        super().__init__(self.bench_name, self.message, suggestions=suggestions)

    def set_output(self, output: SubprocessOutput):
        self.output = output
        from rich.panel import Panel

        to_print = []

        box: Box = Box("╭   \n    \n ── \n│   \n    \n    \n |  \n    \n", ascii=True)

        if self.print_stdout:
            panel = Panel.fit(
                "\n".join(self.output.stdout),
                box=box,
                padding=(0, 1),
                border_style="fm.muted",
                title="Error command stdout",
                title_align="left",
            )
            to_print.append(helpers.rich_object_to_string(panel))

        if self.print_combined:
            panel = Panel.fit(
                "\n".join(self.output.combined),
                box=box,
                padding=(0, 1),
                border_style="fm.muted",
                title="Error command output",
                title_align="left",
            )
            to_print.append(helpers.rich_object_to_string(panel))

        if self.print_stderr:
            panel = Panel.fit(
                "\n".join(self.output.stderr),
                box=box,
                padding=(0, 1),
                border_style="fm.muted",
                title="Error command stderr",
                title_align="left",
            )
            to_print.append(helpers.rich_object_to_string(panel))

        self.message = self.message + "\n" + "\n".join(to_print)

        # `self.suggestions` not the `suggestions` param: this re-init only reformats `message`
        # with the captured subprocess output, and must not drop what the first call recorded.
        super().__init__(self.bench_name, self.message, prefix_bench_name=False, suggestions=self.suggestions)


class BenchOperationRequiredDockerImagesNotAvailable(BenchException):
    """Raised when required Docker images are not available locally."""

    def __init__(
        self,
        bench_name,
        pull_command,
        message: str = "Required docker images not available. Pull all required images using command '{}'.",
    ):
        self.bench_name = bench_name
        self.message = message.format(pull_command)
        super().__init__(self.bench_name, self.message)


class BenchOperationAppCloneFailed(BenchException):
    """Raised when cloning app(s) fails, before any Python-env install work starts.

    `detail` is the AppClonerError message as-is: it already names the app, the repository
    URL, and the real clone error (HTTPS, not whichever auth method was tried last).
    """

    def __init__(
        self,
        bench_name,
        detail: str,
        message: str = "{}",
    ):
        self.bench_name = bench_name
        self.detail = detail
        self.message = message.format(detail)
        super().__init__(self.bench_name, self.message)


class BenchOperationWaitForRequiredServiceFailed(BenchOperationException):
    """Raised when waiting for a required service to become available times out."""

    def __init__(
        self,
        bench_name,
        host: str,
        port: str,
        timeout: int,
        message: str = "Waiting for service {}:{} timed out. {}",
        print_combined: bool = True,
        print_stdout: bool = False,
        print_stderr: bool = False,
    ):
        self.bench_name = bench_name
        self.host = host
        self.port = port
        self.timeout = timeout
        self.print_stdout = print_stdout
        self.print_stderr = print_stderr
        self.print_combined = print_combined
        self.message = message.format(host, port, timeout)

        super().__init__(self.bench_name, self.message, self.print_combined, self.print_stdout, self.print_stderr)


class BenchSupervisordStartupLogTimeout(BenchException):
    """Raised when the frappe container's logs never show supervisord starting within the wait budget.

    Mirrors the budget `BenchOrchestrator.verify_bench_server_responding` gives
    `is_supervisord_running` for the same event, on the same bench: an image runtime's
    entrypoint chowns the whole baked workspace before supervisord starts (minutes, on a large
    image), while a mount runtime's workspace is a bind mount with nothing to copy (seconds).
    """

    def __init__(
        self,
        bench_name: str,
        timeout: int,
        message: str = "Gave up waiting for supervisord to start: no 'INFO supervisord started with pid' line appeared in the frappe service logs within {}s.",
    ):
        self.bench_name = bench_name
        self.timeout = timeout
        self.message = message.format(self.timeout)
        super().__init__(
            self.bench_name,
            self.message,
            suggestions=[
                f"Run 'fmx logs {bench_name} --service frappe -f' to see where the frappe container stopped",
                f"Run 'fmx shell {bench_name} frappe' to inspect the container directly",
            ],
        )


class BenchOperationBenchSiteCreateFailed(BenchOperationException):
    """Raised when bench site creation fails."""

    def __init__(
        self,
        bench_name,
        print_combined: bool = True,
        print_stdout: bool = False,
        print_stderr: bool = False,
        message: str = "Failed to create site {}.",
    ):
        self.bench_name = bench_name
        self.message = message.format(bench_name)
        self.print_stdout = print_stdout
        self.print_stderr = print_stderr
        self.print_combined = print_combined
        super().__init__(self.bench_name, self.message, self.print_combined, self.print_stdout, self.print_stderr)


class BenchOperationBenchAppInSiteFailed(BenchOperationException):
    """Raised when installing an app in a site fails."""

    def __init__(
        self,
        bench_name,
        app_name: str,
        message: str = "Failed to install app {} in site {}.",
        print_combined: bool = True,
        print_stdout: bool = False,
        print_stderr: bool = False,
    ):
        self.bench_name = bench_name
        self.app_name = app_name
        self.message = message.format(app_name, self.bench_name)
        self.print_stdout = print_stdout
        self.print_stderr = print_stderr
        self.print_combined = print_combined
        super().__init__(self.bench_name, self.message, self.print_combined, self.print_stdout, self.print_stderr)


class BenchOperationBenchBuildFailed(BenchOperationException):
    """Raised when bench build operation fails."""

    def __init__(
        self,
        bench_name,
        apps: list[str] | None = None,
        message: str = "Failed to build",
        print_combined: bool = True,
        print_stdout: bool = False,
        print_stderr: bool = False,
    ):
        self.bench_name = bench_name
        self.apps = apps
        if apps:
            message = message + " app"
            if len(apps) > 1:
                message = message + " apps"
            for app in apps:
                message += f" {app}"
        self.message = message
        self.print_stdout = print_stdout
        self.print_stderr = print_stderr
        self.print_combined = print_combined
        super().__init__(self.bench_name, self.message, self.print_combined, self.print_stdout, self.print_stderr)
