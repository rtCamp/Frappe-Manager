"""BenchDevTools - Development Tools Module

This module handles development-related operations for a bench including:
- VS Code container attachment
- Dev package installation/removal
- Debugger configuration
- VS Code configuration syncing
"""

import copy
import json
import os
import shlex
import shutil
import subprocess
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from frappe_manager import BENCH_PYTHON, CONTAINER_BENCH_DIR
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, blocks, get_global_output_handler
from frappe_manager.site_manager.exceptions import (
    BenchAttachTocontainerFailed,
    BenchFailedToInstallDevPackages,
    BenchFailedToRemoveDevPackages,
    BenchNotRunning,
)
from frappe_manager.utils.helpers import capture_and_format_exception
from frappe_manager.utils.site import host_bench_dir

if TYPE_CHECKING:
    from frappe_manager.docker.compose_file import ComposeFile
    from frappe_manager.docker.docker_client import DockerClient


def _pip_failure_message(summary: str, error: DockerException) -> str:
    """pip's own output is the only thing that says WHY the packages failed, so it
    travels with the message instead of dying with the DockerException."""
    reason = "\n".join(error.output.combined).strip()
    return f"{summary}\n{reason}" if reason else summary


class CodeEditor(StrEnum):
    """Which editor `fmx code` launches once the bench is prepared."""

    vscode = "vscode"
    zed = "zed"
    none = "none"


class BenchDevTools:
    """Manages development tools and VS Code integration for a bench."""

    def __init__(
        self,
        docker_client: "DockerClient",
        compose_file_manager: "ComposeFile",
        bench_path: Path,
        bench_name: str,
        is_running_fn,
        is_image_runtime_fn=None,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize BenchDevTools module.

        Args:
            docker_client: Docker client instance
            compose_file_manager: Compose file manager
            bench_path: Path to bench directory
            bench_name: Name of the bench
            is_running_fn: Function to check if bench is running
            output_handler: Handler for output operations
        """
        self.docker_client = docker_client
        self.compose_file_manager = compose_file_manager
        self.bench_path = bench_path
        self.bench_name = bench_name
        self._is_running = is_running_fn
        # Lazy: the bench config is loaded after this module is constructed. Image runtime binds
        # only the data paths (compose_shape.data_binds), so the host's workspace/.vscode is not
        # mounted anywhere and writing there is a no-op the container never sees.
        self._is_image_runtime = is_image_runtime_fn or (lambda: False)
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="devtools")

    def get_apps_dev_requirements(self) -> list[str]:
        """
        Parse dev requirements from all apps' pyproject.toml files.

        Returns:
            List of package specs with versions
        """
        apps_path = host_bench_dir(self.bench_path) / "apps"
        apps_path = apps_path.absolute()

        pattern = "**/pyproject.toml"
        pyproject_files = list(apps_path.glob(pattern))

        import tomlkit

        packages_list = []
        for pyproject_path in pyproject_files:
            pyproject = tomlkit.parse(pyproject_path.read_text())
            packages = pyproject.get("tool", {}).get("bench", {}).get("dev-dependencies", {})
            for name, version in packages.items():
                full_name = name + version
                packages_list.append(full_name)

        return packages_list

    def remove_dev_packages(self):
        """Remove dev packages from the bench environment."""
        self.output.change_head("Removing dev packages from env")
        dev_packages = self.get_apps_dev_requirements()
        remove_command = f"{BENCH_PYTHON} -m pip uninstall --yes " + " ".join(dev_packages)
        try:
            self.docker_client.compose.exec("frappe", command=remove_command, user="frappe", stream=False)
        except DockerException as e:
            # `from e` so docker's own reason survives: without it the user is told only that
            # dev packages failed, and the actual pip error is discarded.
            raise BenchFailedToRemoveDevPackages(
                self.bench_name,
                _pip_failure_message("Not able pip uninstall dev packages.", e),
            ) from e
        self.output.effect("Removed dev packages from env")

    def install_dev_packages(self):
        """Install dev packages in the bench environment."""
        self.output.change_head("Installing dev packages in env")
        dev_packages = self.get_apps_dev_requirements()
        install_command = f"{BENCH_PYTHON} -m pip install --quiet --upgrade " + " ".join(
            dev_packages,
        )
        try:
            self.docker_client.compose.exec("frappe", command=install_command, user="frappe", stream=False)
        except DockerException as e:
            # Install-specific: reporting a failed install as a failed REMOVAL sends the user looking for the wrong problem.
            raise BenchFailedToInstallDevPackages(
                self.bench_name,
                _pip_failure_message("Not able pip install dev packages.", e),
            ) from e
        self.output.effect("Installed dev packages in env")

    def attach_to_bench(
        self,
        user: str,
        extensions: list[str],
        workdir: str,
        debugger: bool = False,
        editor: "CodeEditor | None" = None,
    ) -> None:
        """Prepare the bench for both editors, then launch one of them if this machine can.

        Preparation is the durable half and always runs: the `devcontainer.metadata` label carries
        the extensions, remoteUser and settings, and VS Code reads it however you connect --
        including Remote-SSH to this host followed by "Attach to Running Container". Launching a
        local editor is a convenience for whoever is sitting at a desktop.

        So a missing `code` CLI is not a failure: the bench IS prepared, and there is a documented
        way to finish from another machine. It used to raise, after writing the debug config, so a
        server run reported failure for work that had actually succeeded.
        """
        self._verify_bench_running()

        zed_dir, zed_refusal = self._zed_project_dir(workdir)

        # The label update comes FIRST because it can RECREATE the frappe container, and a recreate
        # replaces the container filesystem. In image runtime the debug config is written inside the
        # container (nothing mounts it on the host), so writing it first meant fm created the files
        # and then destroyed them in the next step, silently. Proven on a live bench: a file written
        # into the container is GONE after a force-recreate. Mount runtime is unaffected either way,
        # since its .vscode lives on the host.
        self._update_container_config(user, sorted(extensions), zed_dir)

        if zed_dir is None:
            self.output.warning(f"{zed_refusal}; only the VS Code setup was written")
        else:
            self._write_zed_devcontainer(zed_dir, user, workdir)

        if debugger:
            self._setup_debugger_config(workdir, editor)

        self._launch_editor(editor, workdir, zed_dir, zed_refusal)

    def _launch_editor(
        self, editor: "CodeEditor | None", workdir: str, zed_dir: Path | None, zed_refusal: str
    ) -> None:
        if editor is CodeEditor.none:
            self._report_manual_attach("--editor none was given, so nothing was launched")
            return

        if editor is CodeEditor.zed:
            self._launch_zed(zed_dir, zed_refusal)
            return

        vscode_path = shutil.which("code")
        if vscode_path is None:
            self._report_manual_attach("the 'code' CLI is not on this machine, so nothing was launched")
            return

        container_name = self._get_frappe_container_name()
        self._attach_to_container(
            self._build_vscode_command(vscode_path, container_name, workdir), "Attaching to Container"
        )

    def _launch_zed(self, zed_dir: Path | None, zed_refusal: str) -> None:
        """Launch Zed against the HOST folder; Zed reopens it in the running container itself.

        `zed --dev-container` (Zed 1.31+) finds that container by the two marker labels on the
        frappe service rather than building one. Zed refuses a dev container from a project that is
        already remote, so over SSH there is nothing to launch -- the bench is prepared and the
        operator finishes from a machine whose own Docker runs it.
        """
        if zed_dir is None:
            self.output.warning(f"{zed_refusal}; nothing was launched")
            return

        if os.environ.get("SSH_CONNECTION"):
            self.output.warning(
                "This fmx is running over SSH and Zed cannot open a dev container on a remote host; "
                f"'{self.bench_name}' is prepared, nothing was launched"
            )
            return

        zed_path = shutil.which("zed")
        if zed_path is None:
            self.output.warning(f"'zed' is not on this machine; '{self.bench_name}' is prepared, nothing was launched")
            return

        container = self._frappe_container_display_name()
        self._attach_to_container(
            shlex.join([zed_path, "--dev-container", str(zed_dir)]), f"Attaching Zed to {container}"
        )

    def _zed_project_dir(self, workdir: str) -> tuple[Path | None, str]:
        """The host folder Zed opens, or None plus the reason there is not one.

        Zed runs on the host and opens a host path; an image-runtime bench binds only its data
        paths, so nothing it would open exists there, and a --work-dir outside the workspace is not
        on the host at all.
        """
        if self._is_image_runtime():
            return None, "Zed needs a folder on this host to open and an image-mode bench has none"
        if not workdir.strip("/").startswith("workspace"):
            return None, f"Zed needs a folder on this host to open and '{workdir}' is not under the workspace"
        return self.bench_path / workdir.strip("/"), ""

    def _write_zed_devcontainer(self, zed_dir: Path, user: str, workdir: str) -> None:
        """Write the config Zed reads before it looks for a container.

        `initializeCommand` runs on the HOST before Zed starts a stopped container: without it Zed
        would start the frappe container alone, leaving nginx and redis down on a bench that looks
        attached and serves nothing. It ends in `|| true` because Zed treats a non-zero hook as a
        failed attach: a broken or absent `fmx` on the GUI app's PATH then blocks attaching to a
        bench that is already running, which is the common case. Measured: an fmx whose import
        raised turned every attach into "Not a valid devcontainer config for build".

        It names NO image, Dockerfile or compose file on purpose. Zed falls back to BUILDING when
        the marker labels match nothing, and with an image named it pulls fmx's own and runs a
        second, unmanaged container the operator then edits with no bench behind it. Nameless, that
        path refuses instead, which is the truth: this config only ever attaches to a container
        fmx already runs.
        """
        config = {
            "name": self.bench_name,
            "workspaceFolder": f"/{workdir.strip('/')}",
            "remoteUser": user,
            "forwardPorts": [80],
            "initializeCommand": f"fmx start {self.bench_name} || true",
            "postAttachCommand": (
                f"test -x {CONTAINER_BENCH_DIR}/env/bin/ruff || {CONTAINER_BENCH_DIR}/env/bin/pip install ruff"
            ),
        }
        rendered = json.dumps(config, indent=4, sort_keys=True)
        config_path = zed_dir / ".devcontainer" / "devcontainer.json"
        if config_path.exists() and config_path.read_text() == rendered:
            return
        config_path.parent.mkdir(exist_ok=True, parents=True)
        config_path.write_text(rendered)
        self.output.effect("Wrote .devcontainer/devcontainer.json for Zed")

    def _zed_marker_labels(self, zed_dir: Path | None) -> dict:
        """The two labels `zed --dev-container` filters `docker ps` on. Matching both is what makes
        Zed REUSE the bench's running frappe container instead of building one of its own."""
        if zed_dir is None:
            return {}
        return {
            "devcontainer.local_folder": str(zed_dir),
            "devcontainer.config_file": str(zed_dir / ".devcontainer" / "devcontainer.json"),
        }

    def _report_manual_attach(self, reason: str) -> None:
        self.output.effect(f"Prepared '{self.bench_name}' for VS Code and Zed; {reason}", emoji_code=":information:")
        self.output.print(
            "VS Code, from anywhere: Remote-SSH to this host, then run 'Dev Containers: Attach to "
            f"Running Container' and pick {self._frappe_container_display_name()}",
            emoji_code="",
        )
        blocks.hint(
            self.output,
            f"fmx code {self.bench_name} --editor zed",
            because="opens it in Zed, on this machine only; Zed cannot reach a container over SSH",
        )

    def _frappe_container_display_name(self) -> str:
        return self.compose_file_manager.get_container_names()["frappe"]

    def _verify_bench_running(self) -> None:
        """Verify bench container is running."""
        if not self._is_running():
            raise BenchNotRunning(self.bench_name)

    def _get_frappe_container_name(self) -> str:
        """Get the frappe container name and encode it."""
        container_name = self.compose_file_manager.get_container_names()
        return container_name["frappe"].encode().hex()

    def _build_vscode_command(self, vscode_path: str, container_hex: str, workdir: str) -> str:
        """Build the VS Code remote container command. The caller resolved `code` already; looking
        it up a second time here needed an assert to convince a reader it could not be None."""
        return shlex.join([vscode_path, f"--folder-uri=vscode-remote://attached-container+{container_hex}+{workdir}"])

    def _update_container_config(self, user: str, extensions: list[str], zed_dir: Path | None = None) -> None:
        """Update container configuration with user, extensions and Zed's marker labels."""
        from frappe_manager.site_manager import get_vscode_settings_json

        base_config = [
            {
                "remoteUser": user,
                "remoteEnv": {"SHELL": "/bin/bash"},
                # The bench answers on 80 INSIDE the container. VS Code forwards it to whoever
                # attached, so a bench on a remote host is reachable at localhost on the laptop
                # that attached to it -- the case fm exists for, and previously a manual ssh -L.
                "forwardPorts": [80],
                # Runs on every attach, so the linter the settings name is present without fm
                # exec'ing a pip install on its own schedule. Guarded, so it costs nothing when
                # ruff is already there.
                "postAttachCommand": (
                    f"test -x {CONTAINER_BENCH_DIR}/env/bin/ruff || {CONTAINER_BENCH_DIR}/env/bin/pip install ruff"
                ),
                "customizations": {
                    "vscode": {
                        "settings": get_vscode_settings_json(),
                    },
                },
            },
        ]

        config_with_extensions = copy.deepcopy(base_config)
        config_with_extensions[0]["customizations"]["vscode"]["extensions"] = extensions

        zed_labels = self._zed_marker_labels(zed_dir)
        labels = {"devcontainer.metadata": json.dumps(config_with_extensions), **zed_labels}

        previous_config = self._get_previous_container_config()

        if self._config_needs_update(previous_config, extensions, user, zed_labels):
            self._apply_new_config(labels)

    def _get_previous_container_metadata(self) -> dict:
        """Parse back the devcontainer metadata this module wrote into the compose label.

        `ComposeFile.get_labels` returns the label MAPPING (or None when the service carries no
        labels), and `_apply_new_config` stores a JSON ARRAY under `devcontainer.metadata`.
        """
        labels = self.compose_file_manager.get_labels("frappe") or {}
        try:
            config = json.loads(labels["devcontainer.metadata"])
        except KeyError:
            return {}
        return config[0] if config else {}

    def _get_previous_container_config(self) -> list[str]:
        """Get previous container extension configuration."""
        vscode = self._get_previous_container_metadata().get("customizations", {}).get("vscode", {})
        return vscode.get("extensions", [])

    def _config_needs_update(
        self, previous_extensions: list[str], new_extensions: list[str], user: str, zed_labels: dict
    ) -> bool:
        """Check if container config needs updating."""
        if previous_extensions != new_extensions:
            return True
        # A bench prepared before Zed support carries the metadata label and neither marker, so the
        # markers missing IS drift: without them `zed --dev-container` builds its own container
        # beside the bench instead of finding this one.
        previous_labels = self.compose_file_manager.get_labels("frappe") or {}
        if any(previous_labels.get(key) != value for key, value in zed_labels.items()):
            return True
        # `user` becomes the remoteUser of the label; now that the extension comparison actually
        # works, an unread `user` would silently strip a changed --user from the container.
        return self._get_previous_container_metadata().get("remoteUser") != user

    def _apply_new_config(self, labels: dict) -> None:
        """Apply new container configuration."""
        self.output.change_head("Configuration changed, regenerating label in bench compose")
        self.compose_file_manager.configure_service("frappe", labels=labels)
        # A label is fixed at container creation, so the `up` below RECREATES frappe for the new
        # metadata to exist at all. Say so: this reported "Regenerated bench compose" and then
        # bounced the bench's web container without the word appearing anywhere.
        #
        # The FIRST `fm code` on any bench always lands here, because the label does not exist
        # until something writes it. Emitting it from `compose_shape.bench_service_specs` instead
        # would have the container born with it, leaving a recreate only for an operator who
        # actually asked for different --extension/--user values. Not done: it puts a dev-tooling
        # key in every bench's compose including prod, and a future change to DEFAULT_EXTENSIONS
        # would then recreate frappe on the next compose regeneration.
        self.output.effect("Regenerated bench compose; recreating the frappe container to apply it")
        self.docker_client.compose.up(
            services=["frappe"],
            detach=True,
            pull="never",
            force_recreate=False,
        )

    def _setup_debugger_config(self, workdir: str, editor: "CodeEditor | None" = None) -> None:
        """Write the debug configs for the editor that will be launched: VS Code unless --editor zed.

        Scoped on purpose: Zed reads `.vscode/launch.json` only while no `.zed/debug.json` exists,
        so writing the Zed list unasked outranks the VS Code one for every Zed user on a bench
        nobody opens in Zed. Nothing is ever removed, so asking for each editor in turn leaves a
        bench carrying both.
        """
        workdir = workdir.strip("/")
        if not workdir.startswith("workspace"):
            self.output.warning("Debugger configuration is only supported for workspace directory")
            return

        if editor is not CodeEditor.zed:
            self._sync_editor_config_files(workdir, ".vscode", self._vscode_config_files())
            self._install_ruff()
            self.output.info("Synced vscode debugger configuration")

        if editor is CodeEditor.zed:
            self._sync_editor_config_files(workdir, ".zed", self._zed_config_files())
            self.output.info("Synced zed debugger configuration")

    def _vscode_config_files(self) -> dict:
        from frappe_manager.site_manager import get_vscode_launch_json, get_vscode_settings_json, get_vscode_tasks_json

        return {
            "tasks": get_vscode_tasks_json(),
            "launch": get_vscode_launch_json(),
            "settings": get_vscode_settings_json(),
        }

    def _zed_config_files(self) -> dict:
        from frappe_manager.site_manager import get_zed_debug_json

        return {"debug": get_zed_debug_json()}

    def _sync_editor_config_files(self, workdir: str, dir_name: str, config_files: dict) -> None:
        """Write an editor's config files where the RUNTIME can actually read them.

        Mount runtime binds the whole `./workspace`, so the host copy is the container's. Image
        runtime binds only the data paths, so a host write lands in a directory nothing mounts:
        the files appeared, fm claimed success, and the container -- which is what the editor
        attaches to -- never saw them. There they go into the container instead, which is where
        they can be read, and like every other image-runtime edit they last until the next deploy.
        """
        if self._is_image_runtime():
            self._write_config_in_container(workdir, dir_name, config_files)
            return

        workdir = workdir.strip("/")
        config_dir = self.bench_path / workdir / dir_name
        config_dir.mkdir(exist_ok=True, parents=True)

        for filename, content in config_files.items():
            file_path = config_dir / f"{filename}.json"
            rendered = json.dumps(content, indent=4, sort_keys=True)
            # Compare first: this used to back up and rewrite all three files on EVERY run, and the
            # backup name is timestamped to the second, so a directory collected three more stale
            # files per invocation and nothing ever removed them. A backup now means a real change.
            if file_path.exists():
                if file_path.read_text() == rendered:
                    continue
                self._backup_config_file(file_path)
            file_path.write_text(rendered)

    def _write_config_in_container(self, workdir: str, dir_name: str, config_files: dict) -> None:
        config_dir = f"/{workdir.strip('/')}/{dir_name}"
        for filename, content in config_files.items():
            rendered = json.dumps(content, indent=4, sort_keys=True)
            target = f"{config_dir}/{filename}.json"
            # A quoted heredoc: `compose exec` takes no stdin, and the content is JSON full of
            # quotes and newlines, so it cannot ride as an argument. 'FMEOF' quoted stops the
            # shell expanding anything inside.
            script = f"mkdir -p {shlex.quote(config_dir)} && cat > {shlex.quote(target)} <<'FMEOF'\n{rendered}\nFMEOF\n"
            try:
                self.docker_client.compose.exec(
                    service="frappe",
                    command=f"bash -c {shlex.quote(script)}",
                    user="frappe",
                    stream=False,
                )
            except DockerException:
                self.logger.error(f"editor config write failed: {capture_and_format_exception()}")
                self.output.warning(f"Could not write {filename}.json into the container")

    def _backup_config_file(self, file_path: Path) -> None:
        """Backup existing config file."""
        backup_path = file_path.parent / f"{file_path.stem}.{datetime.now().strftime('%d-%b-%y--%H-%M-%S')}.json"
        shutil.copy2(file_path, backup_path)
        self.output.effect(f"Backed up previous '{file_path.name}' to {backup_path}")

    def _install_ruff(self) -> None:
        """Install ruff in the container environment."""
        try:
            # stream=False on purpose: a discarded stream=True iterator is lazy and never
            # executes, so this install silently did nothing (and the handler below was dead).
            # Guarded by a `test -x`: this ran a pip install, and so a PyPI round trip, on every
            # single --debugger invocation even when ruff was already sitting in the venv.
            probe = f"test -x {CONTAINER_BENCH_DIR}/env/bin/ruff || {CONTAINER_BENCH_DIR}/env/bin/pip install ruff"
            self.docker_client.compose.exec(
                service="frappe",
                command=f"bash -c {shlex.quote(probe)}",
                user="frappe",
                stream=False,
            )
        except DockerException as e:
            self.logger.error(f"ruff installation exception: {capture_and_format_exception()}")
            self.output.warning("Could not install ruff in the container; VS Code linting will be silently absent")

    def _attach_to_container(self, editor_cmd: str, head: str) -> None:
        self.output.change_head(head)
        output = subprocess.run(editor_cmd, shell=True)

        if output.returncode != 0:
            raise BenchAttachTocontainerFailed(self.bench_name, "frappe")
