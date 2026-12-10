import os
import shlex
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path
from subprocess import TimeoutExpired, run

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.subprocess import stream_command_output

logger = get_logger(component="docker")

process_opened = []


def stream_stdout_and_stderr(
    full_cmd: list,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    input_data: bytes | None = None,
    expected_failure: bool = False,
    timeout: float | None = None,
    on_timeout: Callable[[], None] | None = None,
) -> Iterable[tuple[str, bytes]]:
    """
    Executes a Docker command and streams the stdout and stderr outputs.

    This is a Docker-specific wrapper around the generic stream_command_output()
    that adds DockerException handling for failed commands.

    Args:
        full_cmd (list): The Docker command to be executed.
        cwd (Optional[str]): Working directory for command execution.
        env (Dict[str, str], optional): Environment variables. Defaults to None.
        timeout: Forwarded to stream_command_output unchanged -- None (the default) is
            unbounded. A killed process surfaces here as a non-zero exit code, so it raises
            the same DockerException a real failure would.
        on_timeout: Forwarded to stream_command_output unchanged -- runs once, right after the
            SIGKILL, for a caller whose child can outlive its own death (a `docker compose run`
            that started a container).

    Yields:
        Tuple[str, bytes]: A tuple containing the source ("stdout" or "stderr") and the output line.

    Raises:
        DockerException: If the Docker command returns a non-zero exit code.

    Returns:
        Iterable[Tuple[str, bytes]]: An iterable of tuples containing the source and output line.
    """
    output = []

    for source, line in stream_command_output(
        full_cmd,
        env=env,
        cwd=cwd,
        input_data=input_data,
        expected_failure=expected_failure,
        timeout=timeout,
        on_timeout=on_timeout,
    ):
        output.append((source, line))

        if source == "exit_code":
            exit_code = int(line.decode())
            if exit_code != 0:
                raise DockerException(full_cmd, SubprocessOutput.from_output(output))

        yield source, line


def run_command_with_exit_code(
    full_cmd: list,
    stream: bool = True,
    capture_output: bool = True,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    input_data: bytes | None = None,
    expected_failure: bool = False,
    timeout: float | None = None,
    on_timeout: Callable[[], None] | None = None,
) -> Iterable[tuple[str, bytes]] | SubprocessOutput:
    """
    Run a command and return the exit code.

    Args:
        full_cmd (list): The command to be executed as a list of strings.
        env (Dict[str, str], optional): Environment variables to be set for the command. Defaults to None.
        stream (bool, optional): Flag indicating whether to stream the command output. Defaults to True.
        input_data (bytes, optional): Bytes fed to the command's stdin (e.g. ``docker login
            --password-stdin``). Only honored on the non-streaming, non-capturing path. Defaults to None.
        timeout: Seconds before an unfinished command is killed and treated as a failure. None
            (the default) is unbounded; opt in per call, not here, so a long build or pull is
            never cut off by a default nobody chose.
        on_timeout: Called once, right after the SIGKILL, when `timeout` fires -- see
            `stream_command_output` for why a killed child alone is not enough for some callers.
            Unused on the non-streaming, non-capturing path below: `subprocess.run`'s own
            `TimeoutExpired` already kills that child, and nothing on that path spawns anything
            which could outlive it.
    """
    if not stream:
        if not capture_output:
            import uuid

            # Local import: helpers imports this module, so a module-level one is a cycle.
            from frappe_manager.utils.helpers import redact_command_line

            cmd_tag = {"cmd": uuid.uuid4().hex[:4]}
            logger.debug(f"COMMAND: {redact_command_line(full_cmd)}", extra_fields=cmd_tag)

            # Merged, not replaced: subprocess.run() takes `env=` as the CHILD's entire
            # environment, and an interactive caller (`fmx shell`) needs its real PATH/HOME/etc
            # alongside whatever this call adds (e.g. COMPOSE_IGNORE_ORPHANS) -- the same contract
            # stream_command_output() already keeps for the streaming paths below.
            run_env = {**os.environ, **env} if env is not None else None
            try:
                run_output = run(full_cmd, cwd=cwd, env=run_env, input=input_data, timeout=timeout)
            except TimeoutExpired:
                # `run()` already killed the child; -9 lines this up with the SIGKILL exit code
                # the streaming path (stream_command_output) reports for the same situation, so
                # both paths fail the same caller-visible way.
                logger.debug(f"TIMED OUT after {timeout}s", extra_fields=cmd_tag)
                raise DockerException(full_cmd, SubprocessOutput([], [], [], -9)) from None
            exit_code = run_output.returncode

            logger.debug(f"RETURN CODE: {exit_code}", extra_fields=cmd_tag)

            if exit_code != 0:
                raise DockerException(full_cmd, SubprocessOutput([], [], [], exit_code))
            return None

        stream_output: SubprocessOutput = SubprocessOutput.from_output(
            stream_stdout_and_stderr(
                full_cmd,
                cwd=cwd,
                env=env,
                input_data=input_data,
                expected_failure=expected_failure,
                timeout=timeout,
                on_timeout=on_timeout,
            ),
        )
        return stream_output

    output: Iterable[tuple[str, bytes]] = stream_stdout_and_stderr(
        full_cmd, cwd=cwd, env=env, input_data=input_data, expected_failure=expected_failure, timeout=timeout, on_timeout=on_timeout
    )
    return output


def parameters_to_options(param: dict, exclude: list = []) -> list:
    """
    Convert a dictionary of parameters to a list of options for a command.

    Args:
        param (dict): The dictionary of parameters.
        exclude (list, optional): A list of keys to exclude from the options. Defaults to [].

    Returns:
        list: The list of options for the command.
    """
    temp_param: dict = dict(param)

    temp_param.pop("self", None)

    for key in exclude:
        temp_param.pop(key, None)

    params: list = []

    for key in temp_param:
        value = temp_param[key]
        key = "--" + key.replace("_", "-")

        if type(value) == bool:
            if value:
                params.append(key)

        elif type(value) == int:
            params.append(key)
            params.append(value)

        elif type(value) == str:
            if value:
                params.append(key)
                params.append(value)

        elif type(value) == list:
            if value:
                for item in value:
                    params.append(key)
                    params.append(item)

    return params


def is_current_user_in_group(group_name) -> bool:
    """Whether THIS SESSION can act with the given group, with the fix printed when not.

    The kernel checks the session's supplementary groups on the docker socket, not
    /etc/group: after `usermod -aG` the file lists the user while every session opened
    before it still lacks the group until a fresh login. The two failures get different
    instructions, because the usermod-again advice is exactly wrong for the second one.
    """

    import platform

    if platform.system() != "Linux":
        return True

    import grp
    import os
    import pwd

    # Root reaches the socket regardless of groups (it is root:docker 0660).
    if os.getuid() == 0:
        return True

    current_user = pwd.getpwuid(os.getuid()).pw_name
    try:
        group = grp.getgrnam(group_name)
    except KeyError:
        output = get_global_output_handler()
        output.display_error(
            f"The group '{group_name}' does not exist. Please create it and add your current user [blue][b]{current_user}[/b][/blue] to it.",
        )
        return False

    if group.gr_gid in os.getgroups() or group.gr_gid == os.getgid():
        return True

    output = get_global_output_handler()
    if current_user in group.gr_mem or pwd.getpwnam(current_user).pw_gid == group.gr_gid:
        output.display_error(
            f"Your user [blue][b]{current_user}[/b][/blue] was added to the '{group_name}' group, but this session started before that. Log out and back in, then retry.",
        )
    else:
        output.display_error(
            f"Your user [blue][b]{current_user}[/b][/blue] is not in the '{group_name}' group, so fmx cannot reach docker. Run [b]sudo usermod -aG {group_name} {current_user}[/b], then log out and back in.",
        )
    return False


def generate_random_text(length=50):
    """
    Generate a random text of specified length.

    Parameters:
    length (int): The length of the random text to be generated. Default is 50.

    Returns:
    str: The randomly generated text.
    """
    import random
    import string

    alphanumeric_chars = string.ascii_letters + string.digits
    return "".join(random.choice(alphanumeric_chars) for _ in range(length))


def _remove_host_path(path: Path) -> None:
    """Delete a path whatever its type. `shutil.rmtree` raises NotADirectoryError on a file."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def host_run_cp(image: str, source: str, destination: str, docker):
    """Copy files from source to destination using Docker.

    Args:
        image (str): The Docker image to run.
        source (str): The source file or directory path.
        destination (str): The destination file or directory path.
        docker: The Docker client object.
    """

    dest_path = Path(destination)
    output = get_global_output_handler()
    output.change_head(f"Populating {dest_path.name} directory")

    # `src/.` copies CONTENTS into an existing destination directory. Every other form makes
    # docker CREATE the destination entry, and an existing one makes it NEST instead: a file
    # copied onto `sites/apps.txt` lands at `sites/apps.txt/apps.txt` and the caller's
    # read_text() then fails on a directory, far from the cause.
    if not source.endswith("/.") and dest_path.exists():
        _remove_host_path(dest_path)

    try:
        with docker.create_temp_container(image) as container:
            docker.cp(
                source=source,
                destination=destination,
                source_container=container.name,
                stream=False,
            )

        if not dest_path.exists():
            raise Exception(f"{destination} not found.")

        output.change_head(f"Populated {dest_path.name} directory")

    except DockerException as e:
        if dest_path.exists():
            _remove_host_path(dest_path)
        raise Exception(f"Failed to copy files from {source} to {destination}.") from e


def fix_host_path_ownership(
    paths: list[Path],
    uid: int | None = None,
    gid: int | None = None,
    image: str | None = None,
    output=None,
) -> bool:
    """Fix ownership of host paths that Docker created as root.

    When Docker mounts a volume and the host path doesn't exist, it creates
    the directory as root. This function runs a one-off container as root
    to chown the paths to the correct user.

    Idempotent — skips paths already owned by the target uid/gid.

    Args:
        paths: List of host paths to fix ownership for.
        uid: Target user ID. Defaults to current user's UID.
        gid: Target group ID. Defaults to current user's GID.
        image: Docker image to use for the chown container.
            Defaults to the current frappe-manager frappe image.
        output: Optional output handler for logging.

    Returns:
        True if any paths were fixed, False if all were already correct.
    """
    if uid is None:
        uid = os.getuid()
    if gid is None:
        gid = os.getgid()
    if image is None:
        from frappe_manager.utils.helpers import fm_image

        image = fm_image("frappe")

    needs_fix = []
    for path in paths:
        if path.exists() and (path.stat().st_uid == 0 or path.stat().st_gid == 0):
            needs_fix.append(path)

    if not needs_fix:
        return False

    if output:
        dirs_str = ", ".join(str(p.name) for p in needs_fix)
        output.info(f"Found {dirs_str} owned by root; fixing ownership")

    # Mount each path at its identical absolute path so the chown command runs unmodified inside
    # the container.
    cmd = ["docker", "run", "--rm", "--user", "root", "--entrypoint", ""]
    for path in needs_fix:
        abs_path = str(path.resolve())
        cmd.extend(["-v", f"{abs_path}:{abs_path}"])

    chown_cmd = f"chown -R {uid}:{gid} {' '.join(shlex.quote(str(p.resolve())) for p in needs_fix)}"
    cmd.extend([image, "bash", "-c", chown_cmd])

    try:
        result = run_command_with_exit_code(cmd, stream=False)
        if isinstance(result, SubprocessOutput) and result.exit_code == 0:
            if output:
                output.effect("Ownership fixed")
            return True
        if output:
            output.warning(f"Could not fix ownership of {dirs_str}: files stay root-owned in the container")
        return False
    except Exception as e:
        if output:
            output.warning(f"Could not fix ownership of {dirs_str}: files stay root-owned in the container ({e})")
        return False
