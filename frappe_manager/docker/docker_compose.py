import inspect
import itertools
import os
import shlex
from collections.abc import Callable, Iterable
from functools import wraps
from pathlib import Path
from subprocess import run
from typing import Literal, TypeVar, cast, overload

from frappe_manager.docker import DOCKER_LINE_NOISE
from frappe_manager.output_manager.base import OutputHandler
from frappe_manager.utils.docker import (
    SubprocessOutput,
    parameters_to_options,
    run_command_with_exit_code,
)

T = TypeVar("T")

# How long `docker rm -f` itself gets when cleaning up a `run` container left by a SIGKILLed
# CLI. Bounded so a wedged daemon cannot turn a bounded probe's cleanup into an unbounded wait.
RUN_TIMEOUT_CLEANUP_SECONDS = 10


def _compose_run_timeout_cleanup(name: str) -> Callable[[], None]:
    """`docker compose run --rm`'s cleanup is CLIENT-side: the CLI calls the remove API itself
    after the container it started exits. SIGKILLing that CLI for a timeout kills only the CLI --
    the signal cannot reach into the container, and the removal call it was going to make never
    happens either. `docker rm -f` reaches the container directly by the name the caller gave
    it, stopping and removing it in one call with no dependency on the CLI that started it.
    """

    def cleanup() -> None:
        run_command_with_exit_code(
            ["docker", "rm", "-f", name],
            stream=False,
            expected_failure=True,
            timeout=RUN_TIMEOUT_CLEANUP_SECONDS,
        )

    return cleanup
# Every bench's compose file lives in the same project directory, so they all share ONE
# compose project: `docker compose`'s own orphan scan then trips on every OTHER bench's (or a
# just-exited `run --rm` one-off's) containers and prints "Found orphan containers (...)" on an
# otherwise clean `up`/`run`. fm deliberately never passes `--remove-orphans` here (that would
# delete those other benches' containers); this only silences compose's own noise about them.
COMPOSE_SUBPROCESS_ENV = {"COMPOSE_IGNORE_ORPHANS": "true"}


def docker_command(
    subcommand: str,
    exclude_params: list[str] | None = None,
    positional_params: list[str] | None = None,
    use_original_implementation: bool = False,
) -> Callable[[T], T]:
    if exclude_params is None:
        exclude_params = []
    if positional_params is None:
        positional_params = []

    # Transport flags, never CLI options: they decide how fm RUNS the command, not what docker is
    # told. `expected_failure` says a non-zero exit is routine here (a readiness poll), which the
    # event stream carries so a watcher does not read a booting container as a fault.
    # `exec_timeout` bounds the SUBPROCESS CALL ITSELF (kills a wedged child), never passed as a
    # docker flag; distinct from a method's own `timeout` param where one exists (e.g. `down`'s,
    # which becomes `docker compose down --timeout`, the container's own SIGKILL grace period).
    for transport in ("stream", "expected_failure", "exec_timeout"):
        if transport not in exclude_params:
            exclude_params = exclude_params + [transport]

    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            sig = inspect.signature(func)
            bound = sig.bind(self, *args, **kwargs)
            bound.apply_defaults()

            parameters = dict(bound.arguments)
            stream_param = parameters.get("stream")

            should_stream = (
                stream_param
                if stream_param is not None
                else (self.output.should_stream_docker if self.output else False)
            )

            if use_original_implementation:
                full_cmd = func(self, *args, **kwargs)
            else:
                cmd: list = [subcommand]

                for param_name in positional_params:
                    if param_name in parameters:
                        param_value = parameters[param_name]
                        if isinstance(param_value, list):
                            cmd.extend(param_value)
                        elif param_value is not None:
                            cmd.append(str(param_value))

                cmd += parameters_to_options(parameters, exclude=exclude_params + positional_params)

                full_cmd = self.docker_compose_cmd + cmd

            expected_failure = bool(parameters.get("expected_failure"))
            exec_timeout = parameters.get("exec_timeout")

            # A `run` bounded by exec_timeout MUST be able to name what it started: SIGKILLing
            # the CLI on timeout leaves the container both running and unremoved (see
            # `_compose_run_timeout_cleanup`), so without a name there is nothing left to
            # `docker rm -f` it by and the leak this guards against comes right back.
            on_timeout = None
            if subcommand == "run" and exec_timeout is not None:
                run_name = parameters.get("name")
                if not run_name:
                    raise ValueError(
                        "compose run(exec_timeout=...) needs name=...: a killed run's container "
                        "can only be cleaned up by name."
                    )
                on_timeout = _compose_run_timeout_cleanup(run_name)

            if should_stream:
                stream_result = run_command_with_exit_code(
                    full_cmd, stream=True, expected_failure=expected_failure, timeout=exec_timeout, on_timeout=on_timeout, env=COMPOSE_SUBPROCESS_ENV
                )
                iterator = cast("Iterable[tuple[str, bytes]]", stream_result)
                if self.output and stream_param is None:
                    display_iter, capture_iter = itertools.tee(iterator, 2)
                    self.output.live_lines(display_iter, padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE)
                    return SubprocessOutput.from_output(capture_iter)
                return iterator
            # `capture_output` is a transport flag excluded from CLI options, so the decorator
            # must forward it explicitly: dropping it piped an interactive `exec` shell's stdio
            # into a buffer discarded on exit, leaving the operator with a blank terminal.
            if "capture_output" in parameters:
                return run_command_with_exit_code(
                    full_cmd,
                    stream=False,
                    capture_output=parameters["capture_output"],
                    expected_failure=expected_failure,
                    timeout=exec_timeout,
                    on_timeout=on_timeout,
                    env=COMPOSE_SUBPROCESS_ENV,
                )
            return run_command_with_exit_code(
                full_cmd, stream=False, expected_failure=expected_failure, timeout=exec_timeout, on_timeout=on_timeout, env=COMPOSE_SUBPROCESS_ENV
            )

        return wrapper

    return decorator


def _build_cp_cmd(
    source: str,
    destination: str,
    source_container: str | None,
    destination_container: str | None,
    archive: bool,
    follow_link: bool,
) -> list:
    """Build the `cp` subcommand argv shared by DockerComposeWrapper.cp and DockerClient.cp.

    The two wrappers differ only in the command prefix they prepend and in who executes the
    result, so only the subcommand is shared: `cp`, the option flags in signature order, then
    the two positionals with any container name folded into them.
    """
    cp_cmd: list = ["cp"]

    cp_cmd += parameters_to_options({"archive": archive, "follow_link": follow_link})

    if source_container:
        source = f"{source_container}:{source}"

    if destination_container:
        destination = f"{destination_container}:{destination}"

    cp_cmd += [f"{source}"]
    cp_cmd += [f"{destination}"]

    return cp_cmd


class DockerComposeWrapper:
    """
    This class provides one to one mapping between docker compose cli each function.
    Only this args have are different use case.

    Args:
        stream (bool, optional): A boolean flag indicating whether to stream the output of the command as it runs.
            If set to True, the output will be displayed in real-time. If set to False, the output will be
            displayed after the command completes. Defaults to False.
    """

    def __init__(self, path: Path, timeout: int = 100, output: OutputHandler | None = None):
        self.compose_file_path = path.absolute()
        self.output = output

        self.docker_compose_cmd = [
            "docker",
            "compose",
            "-f",
            self.compose_file_path.as_posix(),
        ]

        # User-owned override: an adjacent `<name>.override.yml` (fm never writes it) is
        # deep-merged by Docker after the base, so hand-authored customizations survive every
        # fm regeneration of the base compose. Appended after the base so the override wins,
        # and inherited by every subcommand via this shared command prefix.
        override_path = self.compose_file_path.with_name(
            f"{self.compose_file_path.stem}.override{self.compose_file_path.suffix}"
        )
        if override_path.exists():
            self.docker_compose_cmd += ["-f", override_path.as_posix()]

    @overload
    def up(
        self,
        services: list[str] = [],
        detach: bool = True,
        build: bool = False,
        remove_orphans: bool = False,
        no_recreate: bool = False,
        force_recreate: bool = False,
        always_recreate_deps: bool = False,
        quiet_pull: bool = False,
        # Default to "never": a call site that forgets `pull=` must stay offline rather than
        # silently contact the registry. Explicit "missing"/"always" still works for a caller
        # that genuinely needs a pull.
        pull: Literal["missing", "never", "always"] = "never",
        wait: bool = False,
        *,
        stream: Literal[True],
    ) -> Iterable[tuple[str, bytes]]: ...

    @overload
    def up(
        self,
        services: list[str] = [],
        detach: bool = True,
        build: bool = False,
        remove_orphans: bool = False,
        no_recreate: bool = False,
        force_recreate: bool = False,
        always_recreate_deps: bool = False,
        quiet_pull: bool = False,
        pull: Literal["missing", "never", "always"] = "never",
        wait: bool = False,
        *,
        stream: Literal[False] = False,
    ) -> SubprocessOutput: ...

    @docker_command("up", positional_params=["services"])
    def up(
        self,
        services: list[str] = [],
        detach: bool = True,
        build: bool = False,
        remove_orphans: bool = False,
        no_recreate: bool = False,
        force_recreate: bool = False,
        always_recreate_deps: bool = False,
        quiet_pull: bool = False,
        pull: Literal["missing", "never", "always"] = "never",
        wait: bool = False,
        stream: bool | None = None,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        """Start services defined in the compose file.

        The implementation is handled by the @docker_command decorator which:
        - Adds 'services' as positional arguments
        - Converts remaining parameters to CLI options
        - Executes the docker compose up command
        """

    @overload
    def down(
        self,
        timeout: int = 100,
        remove_orphans: bool = False,
        rmi: bool | Literal["all", "local"] = False,
        volumes: bool = False,
        dry_run: bool = False,
        *,
        stream: Literal[True],
    ) -> Iterable[tuple[str, bytes]]: ...

    @overload
    def down(
        self,
        timeout: int = 100,
        remove_orphans: bool = False,
        rmi: bool | Literal["all", "local"] = False,
        volumes: bool = False,
        dry_run: bool = False,
        *,
        stream: Literal[False] = False,
    ) -> SubprocessOutput: ...

    @docker_command(subcommand="down", use_original_implementation=True)
    def down(
        self,
        timeout: int = 100,
        remove_orphans: bool = False,
        rmi: bool | Literal["all", "local"] = False,
        volumes: bool = False,
        dry_run: bool = False,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()
        parameters["timeout"] = str(timeout)

        down_cmd: list[str] = ["down"]
        remove_parameters = ["stream", "self"]

        if not rmi:
            remove_parameters.append("rmi")
        else:
            parameters["rmi"] = "all"

        down_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        return self.docker_compose_cmd + down_cmd

    @overload
    def start(
        self,
        services: None | list[str] = None,
        dry_run: bool = False,
        *,
        stream: Literal[True],
    ) -> Iterable[tuple[str, bytes]]: ...

    @overload
    def start(
        self,
        services: None | list[str] = None,
        dry_run: bool = False,
        *,
        stream: Literal[False] = False,
    ) -> SubprocessOutput: ...

    @docker_command(subcommand="start", positional_params=["services"])
    def start(
        self,
        services: None | list[str] = None,
        dry_run: bool = False,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        pass

    @docker_command(subcommand="restart", use_original_implementation=True)
    def restart(
        self,
        services: None | list[str] = None,
        dry_run: bool = False,
        timeout: int = 100,
        no_deps: bool = False,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()
        parameters["timeout"] = str(timeout)

        restart_cmd: list[str] = ["restart"]
        remove_parameters = ["services", "stream", "self"]

        restart_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if type(services) == list:
            restart_cmd += services

        return self.docker_compose_cmd + restart_cmd

    @docker_command(subcommand="stop", use_original_implementation=True)
    def stop(
        self,
        services: None | list[str] = None,
        timeout: int = 100,
        stream: bool | None = None,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()
        parameters["timeout"] = str(timeout)

        stop_cmd: list[str] = ["stop"]
        # `timeout` is compose's own container-stop grace and belongs on the command line;
        # `exec_timeout` bounds the docker CLI call itself and must never reach it.
        remove_parameters = ["services", "stream", "self", "exec_timeout"]

        stop_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if type(services) == list:
            stop_cmd.extend(services)

        return self.docker_compose_cmd + stop_cmd

    @docker_command(subcommand="rm", use_original_implementation=True)
    def rm(
        self,
        services: None | list[str] = None,
        force: bool = False,
        stop: bool = False,
        volumes: bool = False,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        """Remove stopped (or, with ``stop=True``, running) service containers.

        Unlike ``down --remove-orphans`` this touches ONLY the named services,
        which matters because fm's bench compose files share one directory and
        therefore one compose project: orphan removal on any of them removes
        every other file's containers.
        """
        parameters: dict = locals()

        rm_cmd: list[str] = ["rm"]
        remove_parameters = ["services", "stream", "self"]

        rm_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if type(services) == list:
            rm_cmd.extend(services)

        return self.docker_compose_cmd + rm_cmd

    @overload
    def exec(
        self,
        service: str,
        command: str,
        detach: bool = False,
        env: None | list[str] = None,
        no_tty: bool = False,
        privileged: bool = False,
        user: None | str = None,
        workdir: None | str = None,
        stream: Literal[True] = ...,
        capture_output: bool = True,
        use_shlex_split: bool = True,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]]: ...

    @overload
    def exec(
        self,
        service: str,
        command: str,
        detach: bool = False,
        env: None | list[str] = None,
        no_tty: bool = False,
        privileged: bool = False,
        user: None | str = None,
        workdir: None | str = None,
        stream: Literal[False] = False,
        capture_output: bool = True,
        use_shlex_split: bool = True,
        exec_timeout: float | None = None,
    ) -> SubprocessOutput: ...

    @docker_command(subcommand="exec", use_original_implementation=True)
    def exec(
        self,
        service: str,
        command: str,
        detach: bool = False,
        env: None | list[str] = None,
        no_tty: bool = False,
        privileged: bool = False,
        user: None | str = None,
        workdir: None | str = None,
        stream: bool | None = None,
        capture_output: bool = True,
        use_shlex_split: bool = True,
        expected_failure: bool = False,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()

        exec_cmd: list[str] = ["exec"]

        remove_parameters = [
            "self",
            "service",
            "stream",
            "expected_failure",
            "exec_timeout",
            "command",
            "env",
            "use_shlex_split",
            "capture_output",
            "no_tty",
        ]

        exec_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if type(env) == list:
            for i in env:
                exec_cmd += ["--env", i]

        exec_cmd += [service]

        if use_shlex_split:
            exec_cmd += shlex.split(command, posix=True)
        else:
            exec_cmd += [command]

        return self.docker_compose_cmd + exec_cmd

    @docker_command(subcommand="ps", use_original_implementation=True)
    def ps(
        self,
        service: None | list[str] = None,
        dry_run: bool = False,
        all: bool = False,
        services: bool = False,
        filter: None | Literal["paused", "restarting", "removing", "running", "dead", "created", "exited"] = None,
        format: None | Literal["table", "json"] = None,
        status: None | list[Literal["paused", "restarting", "removing", "running", "dead", "created", "exited"]] = None,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()

        ps_cmd: list[str] = ["ps"]

        remove_parameters = [
            "self",
            "service",
            "stream",
            "filter",
            "status",
        ]

        if filter:
            parameters["filter"] = f"status={filter}"

        ps_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if type(status) == list:
            for i in status:
                ps_cmd += ["--status", i]

        if service:
            ps_cmd += service

        return self.docker_compose_cmd + ps_cmd

    @docker_command(subcommand="logs", use_original_implementation=True)
    def logs(
        self,
        services: None | list[str] = None,
        dry_run: bool = False,
        follow: bool = False,
        no_color: bool = False,
        no_log_prefix: bool = False,
        since: None | str = None,
        tail: None | int = None,
        until: None | int = None,
        timestamps: bool = False,
        stream: bool | None = None,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()

        logs_cmd: list[str] = ["logs"]

        remove_parameters = ["self", "services", "stream", "exec_timeout"]

        logs_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if services:
            logs_cmd += services

        return self.docker_compose_cmd + logs_cmd

    def ls(
        self,
        all: bool = False,
        dry_run: bool = False,
        format: Literal["table", "json"] = "table",
    ):
        parameters: dict = locals()

        ls_cmd: list[str] = ["ls"]

        ls_cmd += parameters_to_options(parameters)

        try:
            result = run(
                self.docker_compose_cmd + ls_cmd, capture_output=True, env={**os.environ, **COMPOSE_SUBPROCESS_ENV}
            )
        except Exception:
            return False

        if result.returncode != 0:
            # A failed `compose ls` returned its empty stdout, which reads exactly like "no
            # projects exist". The exit code was in hand and dropped.
            from frappe_manager.logger import get_logger

            get_logger(component="docker").warning(
                f"compose ls exited {result.returncode}: {result.stderr.decode(errors='replace').strip()}"
            )
            return False

        return result.stdout.decode()

    def config_hash(self, services: list[str] | None = None) -> dict[str, str]:
        """``{service: hash}`` docker compose would assign right now -- the same hash it writes
        into a container's ``com.docker.compose.config-hash`` label at creation time (image, env,
        volumes, labels, whatever the file says), so comparing the two spots a drifted container
        without creating, recreating, or otherwise touching a single one. Empty on any failure,
        never raises: a drift probe must degrade to "nothing to compare" rather than break a caller.
        """
        hash_arg = ",".join(services) if services else "*"
        try:
            result = run(  # noqa: S603
                [*self.docker_compose_cmd, "config", "--hash", hash_arg],
                capture_output=True,
                check=False,
                env={**os.environ, **COMPOSE_SUBPROCESS_ENV},
            )
        except Exception:
            return {}
        if result.returncode != 0:
            return {}
        hashes: dict[str, str] = {}
        for line in result.stdout.decode(errors="replace").splitlines():
            name, _, value = line.strip().partition(" ")
            if name and value:
                hashes[name] = value
        return hashes

    def declared_services(self) -> list[str]:
        """Service names THIS file declares, via `config --services` -- scoped to the `-f <file>`
        this wrapper was built with. `get_all_services_status` (`ps`) is scoped by PROJECT (the
        bench directory) instead, so every compose file sharing a project sees the SAME answer:
        the union of services across all of them. Intersecting that union with this method's
        result is what keeps a per-file `up` from being handed a service the file never declared
        (`no such service: <name>`). Empty on any failure, never raises, matching `config_hash`.
        """
        try:
            result = run([*self.docker_compose_cmd, "config", "--services"], capture_output=True, check=False)  # noqa: S603
        except Exception:
            return []
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.decode(errors="replace").splitlines() if line.strip()]

    @overload
    def pull(
        self,
        services: list[str] | None = None,
        dry_run: bool = False,
        ignore_buildable: bool = False,
        ignore_pull_failures: bool = False,
        include_deps: bool = False,
        *,
        stream: Literal[True],
    ) -> Iterable[tuple[str, bytes]]: ...

    @overload
    def pull(
        self,
        services: list[str] | None = None,
        dry_run: bool = False,
        ignore_buildable: bool = False,
        ignore_pull_failures: bool = False,
        include_deps: bool = False,
        *,
        stream: Literal[False] = False,
    ) -> SubprocessOutput: ...

    @docker_command("pull", positional_params=["services"])
    def pull(
        self,
        services: list[str] | None = None,
        dry_run: bool = False,
        ignore_buildable: bool = False,
        ignore_pull_failures: bool = False,
        include_deps: bool = False,
        stream: bool | None = None,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        """Pull service images defined in the compose file, or only ``services`` when given.

        Implementation handled by @docker_command decorator.
        """

    @docker_command(subcommand="run", use_original_implementation=True)
    def run(
        self,
        service: str,
        command: str | None = None,
        name: str | None = None,
        user: str | None = None,
        detach: bool = False,
        rm: bool = False,
        entrypoint: str | None = None,
        env: None | list[str] = None,
        use_shlex_split: bool = True,
        stream: bool | None = None,
        # Appended last so no positional caller shifts; `docker compose run` takes --workdir
        # exactly like `exec` does.
        workdir: str | None = None,
        # Same policy as `up`: a one-shot run must not reach the registry by omission either.
        # Without this, every `compose run` inherited docker's own "missing", which re-fetches a
        # digest-pinned image that was loaded rather than pulled.
        pull: Literal["missing", "never", "always"] = "never",
        extra_args: list[str] | None = None,
        expected_failure: bool = False,
        exec_timeout: float | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        parameters: dict = locals()
        run_cmd: list = ["run"]

        remove_parameters = [
            "stream",
            "expected_failure",
            "exec_timeout",
            "command",
            "service",
            "use_shlex_split",
            "self",
            "env",
            "extra_args",
        ]

        run_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if extra_args:
            run_cmd += extra_args

        # One --env per KEY=VALUE, before the service name, exactly as exec does. Visible in the
        # container's process listing, so nothing secret travels this way: fm sends MYSQL_HOME,
        # which is a path.
        if type(env) == list:
            for i in env:
                run_cmd += ["--env", i]

        run_cmd += [service]

        if command:
            if use_shlex_split:
                run_cmd += shlex.split(command, posix=True)
            else:
                run_cmd += [command]

        return self.docker_compose_cmd + run_cmd

    @docker_command(subcommand="cp", use_original_implementation=True)
    def cp(
        self,
        source: str,
        destination: str,
        source_container: str | None = None,
        destination_container: str | None = None,
        archive: bool = False,
        follow_link: bool = False,
        stream: bool | None = None,
    ) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
        return self.docker_compose_cmd + _build_cp_cmd(
            source, destination, source_container, destination_container, archive, follow_link
        )


    def is_service_running(self, service: str) -> bool:
        """
        Check if a service is running.

        Args:
            service: Service name to check

        Returns:
            True if service is running, False otherwise
        """
        try:
            output = self.ps(service=[service], format="json", stream=False)
            if not output.stdout:
                return False

            import json

            for line in output.stdout:
                status = json.loads(line)
                if status.get("State") == "running":
                    return True
            return False
        except Exception:
            return False

    def get_all_services_status(self) -> list[dict]:
        """
        Get status for all services in compose file.

        Returns:
            List of status dicts
        """
        statuses = []
        try:
            output = self.ps(format="json", all=True, stream=False)
            import json

            for line in output.stdout:
                statuses.append(json.loads(line))
        except Exception as e:
            # The partial list is DISCARDED rather than returned: a caller counting running
            # services off a truncated answer reports a healthy bench with services missing. It
            # still returns a list because `fm list` must degrade rather than raise, but the
            # reason now reaches the file instead of vanishing.
            from frappe_manager.logger import get_logger

            get_logger(component="docker").warning(f"compose ps failed for {self.compose_file_path}: {e}")
            return []
        return statuses
