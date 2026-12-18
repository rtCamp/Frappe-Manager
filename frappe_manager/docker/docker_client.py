import json
import shlex
import subprocess
from pathlib import Path
from typing import Literal

from frappe_manager.docker.docker_compose import DockerComposeWrapper, _build_cp_cmd
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.output_manager.base import OutputHandler
from frappe_manager.utils.docker import (
    SubprocessOutput,
    parameters_to_options,
    run_command_with_exit_code,
)


class DockerClient:
    """
    This class provide one to one mapping to the docker command.

    Only this args have are different use case.
        stream (bool, optional): A boolean flag indicating whether to stream the output of the command as it runs.
            If set to True, the output will be displayed in real-time. If set to False, the output will be
            displayed after the command completes. Defaults to False.
        stream_only_exit_code (bool, optional): A boolean flag indicating whether to only stream the exit code of the
            command. Defaults to False.
    """

    def __init__(self, compose_file_path: Path | None = None, output: OutputHandler | None = None):
        """
        Initializes a DockerClient object.
        Args:
            compose_file_path (Optional[Path]): The path to the Docker Compose file. Defaults to None.
            output (Optional[OutputHandler]): Output handler for docker operations. Defaults to None.
        """
        self.docker_cmd = ["docker"]
        self.output = output
        self.compose: DockerComposeWrapper | None = None
        if compose_file_path:
            self.compose = DockerComposeWrapper(compose_file_path, output=output)

    def version(self) -> dict:
        """
        Retrieves the version information of the Docker client.

        Returns:
            A dictionary containing the version information.
        """
        parameters: dict = locals()

        parameters["format"] = "json"

        ver_cmd: list = ["version"]

        ver_cmd += parameters_to_options(parameters)

        try:
            output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + ver_cmd, stream=False)
            version: dict = json.loads(" ".join(output.stdout))
            return version
        except DockerException as e:
            version: dict = json.loads(" ".join(e.output.stdout))
            return version

    def server_running(self) -> bool:
        """Whether a docker daemon answered.

        False covers two different worlds: a dead daemon, and a socket this user may not
        open -- permission denied prints {"Server": null} with exit 0 (measured on docker
        29), indistinguishable here. The caller owns telling them apart (app_callback asks
        is_current_user_in_group), so this stays a pure probe with no output of its own.
        """
        return bool(self.version().get("Server"))

    def cp(
        self,
        source: str,
        destination: str,
        source_container: str | None = None,
        destination_container: str | None = None,
        archive: bool = False,
        follow_link: bool = False,
        stream: bool = False,
    ):
        cp_cmd: list = _build_cp_cmd(source, destination, source_container, destination_container, archive, follow_link)

        iterator = run_command_with_exit_code(self.docker_cmd + cp_cmd, stream=stream)
        return iterator

    def container_names(self, name_prefix: str) -> list[str]:
        """Names of every container, running or not, whose name starts with ``name_prefix``.

        Docker's own record of what exists, which is what makes this usable when the compose file
        that created the containers is gone. ``docker ps`` matches ``--filter name=`` as a substring,
        so the prefix is re-checked here.
        """
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "ps", "-a", "--filter", f"name={name_prefix}", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return []
        return [line for line in (n.strip() for n in result.stdout.splitlines()) if line.startswith(name_prefix)]

    def containers_by_compose_working_dir(self, working_dirs: list[str]) -> list[str]:
        """Names of every container, running or not, whose compose project's working directory
        is one of ``working_dirs``.

        Reads compose's OWN bookkeeping label (``com.docker.compose.project.working_dir``, the
        absolute directory ``-f`` pointed it at) rather than the container's name. A ``docker
        compose run`` container is named by compose itself (``<project>-<service>-run-<id>``),
        never by fm, so matching by name means either re-deriving compose's naming scheme or
        matching a prefix loose enough to also catch an operator's own unrelated container that
        happens to look the same. Nothing outside fm has any reason to set this label to one of
        fm's own directories, so the match cannot land on a stranger's container.
        """
        if not working_dirs:
            return []
        result = subprocess.run(  # noqa: S603
            [
                *self.docker_cmd,
                "ps",
                "-a",
                "--format",
                '{{.Names}}\t{{.Label "com.docker.compose.project.working_dir"}}',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return []
        wanted = set(working_dirs)
        names = []
        for line in result.stdout.splitlines():
            name, _, working_dir = line.partition("\t")
            if working_dir.strip() in wanted:
                names.append(name.strip())
        return sorted(names)

    def container_images(self) -> dict[str, str]:
        """``{container name: image reference}`` for every container, running or not."""
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "ps", "-a", "--format", "{{.Names}}\t{{.Image}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return {}
        pairs = (line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line)
        return {name.strip(): image.strip() for name, image in pairs}

    def container_labels(self, containers: list[str]) -> dict[str, dict]:
        """``{container name: labels}`` for every name in ``containers`` that exists, one
        ``docker inspect`` call rather than one per container. A missing name makes the whole
        call exit nonzero, but the other names' lines are already on stdout by then, so the exit
        code is ignored rather than used to discard everything.
        """
        if not containers:
            return {}
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "inspect", *containers, "--format", "{{.Name}} {{json .Config.Labels}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        labels: dict[str, dict] = {}
        for line in result.stdout.splitlines():
            name, _, raw = line.partition(" ")
            if not name:
                continue
            try:
                parsed = json.loads(raw) or {}
            except (ValueError, TypeError):
                parsed = {}
            labels[name.lstrip("/")] = parsed
        return labels

    def container_states(self, name_prefix: str) -> dict[str, str]:
        """``{container name: state}`` for every container, running or not, whose name starts
        with ``name_prefix`` -- one ``docker ps`` call for every fm container on the host, not
        one per bench: a caller counting how many of N benches are up must stay O(1) in docker
        calls, not O(N), or the first command of a session becomes the slowest."""
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "ps", "-a", "--filter", f"name={name_prefix}", "--format", "{{.Names}}\t{{.State}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return {}
        pairs = (line.split("\t", 1) for line in result.stdout.splitlines() if "\t" in line)
        return {name.strip(): state.strip() for name, state in pairs if name.strip().startswith(name_prefix)}

    def container_image_digest(self, container: str) -> tuple[str | None, str | None]:
        """``(image reference, registry digest)`` of what ``container`` is actually running.

        Read from the container, never from a compose file: a tag is rewritten upstream (fm's own
        release tag is rebuilt nightly), so the reference alone cannot say which bytes are here.
        The digest is empty for an image built locally and never pushed -- there is no registry
        record of that content, and claiming one would be a lie.
        """
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "inspect", container, "--format", "{{.Config.Image}}\t{{.Image}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or "\t" not in result.stdout:
            return None, None
        reference, image_id = (part.strip() for part in result.stdout.strip().split("\t", 1))

        digests = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "image", "inspect", image_id, "--format", "{{join .RepoDigests \" \"}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if digests.returncode != 0:
            return reference or None, None
        repo = reference.split(":", 1)[0].split("@", 1)[0]
        for entry in digests.stdout.split():
            name, _, digest = entry.partition("@")
            if digest and (name == repo or not repo):
                return reference or None, digest
        return reference or None, None

    def registry_digest(self, image: str, timeout: int = 8) -> str | None:
        """Digest the registry's copy of ``image`` points at RIGHT NOW, without pulling it.

        Reads the manifest only (a few hundred bytes), so this is the cheap way to learn that a
        tag has moved -- fm's own release tags are rebuilt nightly and pushed over themselves.
        None on any failure (offline, private registry, no credentials): a report that cannot be
        made is not an error worth taking a command down for.
        """
        try:
            result = subprocess.run(  # noqa: S603
                [*self.docker_cmd, "buildx", "imagetools", "inspect", image, "--format", "{{.Manifest.Digest}}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        digest = result.stdout.strip()
        return digest if result.returncode == 0 and digest.startswith("sha256:") else None

    def image_repo_digests(self, image: str, with_repository: bool = False) -> list[str]:
        """Registry digests the local copy of ``image`` carries, empty for a never-pushed build.

        Bare digests by default. ``with_repository`` keeps each entry whole (``repo@sha256:...``),
        which a caller needs to tell one registry's digest from another's: the same image pushed
        to two registries carries one entry per registry, and their manifests can digest
        differently.
        """
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "image", "inspect", image, "--format", "{{join .RepoDigests \" \"}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return []
        entries = [entry for entry in result.stdout.split() if "@" in entry]
        return entries if with_repository else [entry.partition("@")[2] for entry in entries]

    def kill(
        self,
        container: str,
        signal: str | None = None,
        stream: bool = False,
    ):
        parameters: dict = locals()
        kill_cmd: list = ["kill"]

        remove_parameters = ["stream", "container"]

        kill_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        kill_cmd += [f"{container}"]

        iterator = run_command_with_exit_code(self.docker_cmd + kill_cmd, stream=stream)
        return iterator

    def rm(
        self,
        container: str,
        force: bool = False,
        link: bool = False,
        volumes: bool = False,
        stream: bool = False,
    ):
        parameters: dict = locals()
        rm_cmd: list = ["rm"]

        remove_parameters = ["stream", "container"]

        rm_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        rm_cmd += [f"{container}"]

        iterator = run_command_with_exit_code(self.docker_cmd + rm_cmd, stream=stream)
        return iterator

    def run(
        self,
        image: str,
        command: str | None = None,
        env: dict[str, str] | None = None,
        name: str | None = None,
        user: str | None = None,
        volume: list[str] | None = None,
        detach: bool = False,
        entrypoint: str | None = None,
        workdir: str | None = None,
        platform: str | None = None,
        # "never", like `compose up` and `compose run`: every caller here runs an image fmx has
        # already put on the host (the frappe image, a provision image, an image `switch` just
        # pulled), so a fetch at this point is the loaded-not-pulled trap, not a real need.
        pull: Literal["missing", "never", "always"] = "never",
        use_shlex_split: bool = True,
        stream: bool = False,
        rm: bool = False,
    ):
        parameters: dict = locals()
        run_cmd: list = ["run"]

        remove_parameters = ["stream", "command", "image", "use_shlex_split", "env"]

        run_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if isinstance(env, dict):
            for i, v in env.items():
                run_cmd += ["--env", f"{i}={v}"]

        run_cmd += [f"{image}"]

        if command:
            if use_shlex_split:
                run_cmd += shlex.split(command, posix=True)
            else:
                run_cmd += [command]

        iterator = run_command_with_exit_code(self.docker_cmd + run_cmd, stream=stream)
        return iterator

    def pull(
        self,
        container_name: str,
        all_tags: bool = False,
        platform: str | None = None,
        stream: bool = False,
    ):
        parameters: dict = locals()

        pull_cmd: list[str] = ["pull"]

        remove_parameters = ["stream", "container_name"]

        pull_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        pull_cmd += [container_name]

        iterator = run_command_with_exit_code(
            self.docker_cmd + pull_cmd,
            stream=stream,
        )
        return iterator

    def push(
        self,
        image: str,
        stream: bool = True,
    ):
        """Push an image (or repo:tag) to its registry (``docker push <image>``).

        Mirrors :meth:`pull`. Registry authentication is the daemon's own, from
        ``docker login`` or a credential helper; fm never handles it.
        """
        parameters: dict = locals()

        push_cmd: list[str] = ["push"]
        remove_parameters = ["stream", "image"]

        push_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        push_cmd += [image]

        iterator = run_command_with_exit_code(
            self.docker_cmd + push_cmd,
            stream=stream,
        )
        return iterator

    def network_ls(
        self,
        format: str = "{{.Name}}",
        stream: bool = False,
    ) -> list[str]:
        """List Docker networks and return their names."""
        parameters: dict = locals()
        cmd: list[str] = ["network", "ls"]
        remove_parameters = ["stream"]
        cmd += parameters_to_options(parameters, exclude=remove_parameters)
        output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=stream)
        names = [line.strip() for line in output.stdout if line.strip()]
        return names

    def network_rm(self, network_name: str) -> bool:
        """Remove a network. False when docker refused, which is normal while a container is
        still attached -- the caller reports it rather than the network vanishing silently."""
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "network", "rm", network_name],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0

    def network_create(self, network_name: str, subnet: str | None = None, labels: dict[str, str] | None = None) -> bool:
        """Create a bridge network. False when docker refused, including the benign race where
        something else created it between the caller's check and this call.

        `labels` is not cosmetic: a network compose declares (rather than marks `external`) must
        carry `com.docker.compose.network=<its key in the compose file>`, or `docker compose up`
        refuses with "was found but has incorrect label" and the whole stack fails to start.
        """
        cmd = [*self.docker_cmd, "network", "create"]
        if subnet:
            cmd += ["--subnet", subnet]
        for key, value in (labels or {}).items():
            cmd += ["--label", f"{key}={value}"]
        cmd.append(network_name)
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
        return result.returncode == 0

    def network_inspect(
        self,
        network_name: str,
        format: str = "{{json .IPAM.Config}}",
        stream: bool = False,
    ) -> list:
        """Inspect a Docker network and return parsed JSON output."""
        parameters: dict = locals()
        cmd: list[str] = ["network", "inspect", network_name]
        remove_parameters = ["stream", "network_name"]
        cmd += parameters_to_options(parameters, exclude=remove_parameters)
        try:
            output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=stream)
            if output.stdout:
                return json.loads(" ".join(output.stdout))
        except DockerException:
            return []
        return []

    def volume_ls(self, format: str = "{{.Name}}", stream: bool = False) -> list[str]:
        """List Docker volume names."""
        parameters: dict = locals()
        cmd: list[str] = ["volume", "ls"]
        remove_parameters = ["stream"]
        cmd += parameters_to_options(parameters, exclude=remove_parameters)
        output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=stream)
        return [line.strip() for line in output.stdout if line.strip()]

    def volume_rm(self, volume_name: str) -> bool:
        """Remove a volume. False when docker refused, which is normal while a container still
        references it -- `docker rm -v` deletes only ANONYMOUS volumes, so every named volume fm
        creates (fm__<bench>__*, fm-mariadb-data) has to be removed here or it outlives fm."""
        result = subprocess.run(  # noqa: S603
            [*self.docker_cmd, "volume", "rm", volume_name],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0

    def container_inspect(
        self,
        container_name: str,
        format: str = "{{json .NetworkSettings.Networks}}",
        stream: bool = False,
    ) -> dict:
        """Inspect a container and return parsed JSON of its network settings."""
        parameters: dict = locals()
        cmd: list[str] = ["inspect", container_name]
        remove_parameters = ["stream", "container_name"]
        cmd += parameters_to_options(parameters, exclude=remove_parameters)
        try:
            output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=stream)
            if output.stdout:
                data = json.loads(" ".join(output.stdout))
                if isinstance(data, list) and len(data) > 0:
                    return data[0]
                return data
        except DockerException:
            return {}
        return {}

    def image_labels(self, image: str) -> dict:
        """Return the image's config labels as a dict (``{}`` if unavailable)."""
        cmd: list[str] = ["inspect", image, "--format", "{{json .Config.Labels}}"]
        try:
            output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=False)
            if output.stdout:
                data = json.loads(" ".join(output.stdout))
                return data or {}
        except DockerException:
            return {}
        return {}

    def container_user(self, container_name: str) -> str | None:
        """The ``Config.User`` ("uid:gid") baked into ``container_name`` when it was CREATED.

        A compose-file edit never reaches an already-running container -- only the next
        ``compose up --force-recreate`` re-reads ``user:`` off disk -- so this is the one way
        to ask what gid a proxy is ACTUALLY running with, as opposed to what the compose file
        currently says. ``None`` when the container is gone or carries no explicit user (an
        image default, or Darwin, where fm never sets one).
        """
        cmd: list[str] = ["inspect", container_name, "--format", "{{json .Config.User}}"]
        try:
            output: SubprocessOutput = run_command_with_exit_code(self.docker_cmd + cmd, stream=False)
            if output.stdout:
                return json.loads(" ".join(output.stdout)) or None
        except DockerException:
            return None
        return None

    def image_exists(self, image: str) -> bool:
        """True when the daemon can resolve ``image``, by tag reference or by digest.

        Asks the daemon to resolve the reference instead of matching ``docker images``'
        ``Repository``/``Tag`` columns, which cannot represent a digest at all. ``inspect``
        applies docker's own resolution rules, so ``repo@sha256:...`` succeeds exactly when
        that content is present under that repository and fails otherwise -- including for
        an image built locally and never pushed, which genuinely is not that digest as far
        as the daemon is concerned.
        """
        cmd: list[str] = ["image", "inspect", image, "--format", "{{.Id}}"]
        try:
            # Every caller uses this purely as a presence check: a miss here is docker answering
            # "not pulled yet", not a fault, so the exit is expected rather than left for a watcher
            # to flag.
            output: SubprocessOutput = run_command_with_exit_code(
                self.docker_cmd + cmd, stream=False, expected_failure=True
            )
        except DockerException:
            return False
        return bool(output.stdout)

    def images(
        self,
        format: Literal["json"] = "json",
        label: str | None = None,
    ):
        """Images on this host, optionally narrowed to those carrying ``label``.

        `label` is docker's own `--filter label=...`, so ownership is asked of the daemon rather
        than inferred from a repository name. That matters for anything `fm bake` produced: its
        name is whatever the operator chose, so there is nothing in the reference to recognise.
        """
        parameters: dict = locals()

        images_cmd: list[str] = ["images"]
        remove_parameters = ["label"]

        images_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        if label:
            images_cmd += ["--filter", f"label={label}"]

        output: SubprocessOutput = run_command_with_exit_code(
            self.docker_cmd + images_cmd,
            stream=False,
        )

        images = []

        if output.stdout:
            for image in output.stdout:
                images.append(json.loads(image))

        return images

    def tag(
        self,
        source_image: str,
        target_image: str,
        stream: bool = False,
    ):
        """
        Tag a source image with a new target name/tag.

        Args:
            source_image: Source image (e.g., "alpine:3.18" or image ID)
            target_image: Target image tag (e.g., "myrepo/alpine:latest")
            stream: Whether to stream output (default: False)

        Returns:
            SubprocessOutput or iterator if streaming

        Example:
            docker.tag("alpine:3.18", "myrepo/alpine:prod")
        """
        parameters: dict = locals()

        tag_cmd: list[str] = ["tag"]
        remove_parameters = ["stream", "source_image", "target_image"]

        tag_cmd += parameters_to_options(parameters, exclude=remove_parameters)
        tag_cmd += [source_image, target_image]

        iterator = run_command_with_exit_code(
            self.docker_cmd + tag_cmd,
            stream=stream,
        )
        return iterator

    def rmi(
        self,
        image: str | list[str],
        force: bool = False,
        no_prune: bool = False,
        stream: bool = False,
    ):
        """
        Remove one or more images.

        Args:
            image: Image name/ID or list of images to remove
            force: Force removal of the image (default: False)
            no_prune: Do not delete untagged parents (default: False)
            stream: Whether to stream output (default: False)

        Returns:
            SubprocessOutput or iterator if streaming

        Example:
            docker.rmi("myrepo/alpine:old")
            docker.rmi(["img1", "img2"], force=True)
        """
        parameters: dict = locals()

        rmi_cmd: list[str] = ["rmi"]
        remove_parameters = ["stream", "image"]

        rmi_cmd += parameters_to_options(parameters, exclude=remove_parameters)

        if isinstance(image, str):
            rmi_cmd += [image]
        else:
            rmi_cmd += image

        iterator = run_command_with_exit_code(
            self.docker_cmd + rmi_cmd,
            stream=stream,
        )
        return iterator

    def create_temp_container(self, image: str, name: str | None = None, **run_kwargs) -> "TempContainer":
        """
        Create a temporary container (context manager).

        Args:
            image: Image to use
            name: Container name (random if not provided)
            **run_kwargs: Additional run arguments

        Returns:
            TempContainer context manager

        Example:
            with docker.create_temp_container("alpine") as container:
                docker.cp(source="/etc/hosts", destination="./",
                         source_container=container.name)
        """
        if name is None:
            from frappe_manager.utils.docker import generate_random_text

            # `fm-` is what `fmx self uninstall`'s sweep and an operator's own `docker ps` trace
            # back to fmx; the bare `temp_<random>` this replaces could belong to anything on the
            # host and a kill mid-copy (no signal handler catches it, see worker_drain.py) strands
            # it unattributable.
            name = f"fm-temp-{generate_random_text(10)}"

        return TempContainer(self, image, name, run_kwargs)

    def is_running(self) -> bool:
        """Alias for server_running() for better readability"""
        return self.server_running()


class TempContainer:
    """Context manager for temporary Docker containers"""

    def __init__(self, docker: DockerClient, image: str, name: str, run_kwargs: dict):
        self.docker = docker
        self.image = image
        self.name = name
        self.run_kwargs = run_kwargs
        self._started = False

    def __enter__(self) -> "TempContainer":
        """Start the temporary container"""
        from frappe_manager.docker import DockerException

        try:
            self.docker.run(
                image=self.image,
                name=self.name,
                detach=True,
                entrypoint="bash",
                # No `rm=True` here: AutoRemove only fires when the container EXITS, and this
                # one never does on its own -- `tail -f /dev/null` has to keep running so the
                # caller's `docker cp` calls inside the `with` block have a live target. A
                # killed fmx (no signal handler catches SIGTERM/SIGKILL) leaves this running
                # exactly the same with or without `--rm`, so it would be a no-op, not a fix.
                command="tail -f /dev/null",
                stream=False,
                **self.run_kwargs,
            )
            self._started = True
        except DockerException as e:
            raise RuntimeError(f"Failed to create temp container: {e}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Remove the temporary container"""
        from frappe_manager.docker import DockerException

        if self._started:
            try:
                self.docker.rm(container=self.name, force=True, stream=False)
            except DockerException:
                pass  # Best effort cleanup
        return False
