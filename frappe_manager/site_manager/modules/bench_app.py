import os
import shlex
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

from frappe_manager import BENCH_PYTHON, CONTAINER_BENCH_DIR
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerClient, DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.logger import get_logger
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.site_manager.bench_config import AppConfig, BenchConfig
from frappe_manager.site_manager.exceptions import (
    BenchOperationBenchAppInSiteFailed,
    BenchOperationBenchBuildFailed,
    BenchOperationBenchInstallAppInPythonEnvFailed,
    BenchOperationException,
)
from frappe_manager.site_manager.modules import db_tls
from frappe_manager.site_manager.modules.app_cloner import AppCloner, AppClonerError
from frappe_manager.utils.atomic_write import write_text_atomic
from frappe_manager.utils.site import host_bench_dir


def merge_app_overrides(current: list[AppConfig], overrides: list[AppConfig]) -> list[AppConfig]:
    """Merge override apps into an app list by RESOLVED module name.

    An override whose module name matches an existing app replaces it in place
    (order preserved -- frappe stays first); unknown modules are appended.
    Names must be post-clone corrected (repo ``frappe-hello-world`` -> module
    ``frappe_hello_world``) before merging.
    """
    merged = {a.name: a for a in current}
    for app in overrides:
        merged[app.name] = app
    return list(merged.values())


class BenchAppManager:
    """
    Manages Frappe app operations within a bench.

    This module is responsible for all app-related operations including:
    - App installation to Python environment
    - App installation to site
    - App removal from Python environment
    - App building (bench build)
    - App branch management
    - App listing

    The module encapsulates bench command execution and provides a clean
    interface for app management operations.

    Attributes:
        bench_name: Name of the bench
        bench_path: Path to the bench directory
        docker_client: Docker client for container operations
        bench_config: Bench configuration object
        logger: Logger instance
        frappe_bench_dir: Path to frappe-bench directory inside container
        bench_cli_cmd: Base bench command prefix

    Example:
        >>> app_manager = BenchAppManager(
        ...     bench_name="example.localhost",
        ...     bench_path=Path("/home/user/frappe/example.localhost"),
        ...     docker_client=docker_client,
        ...     bench_config=bench_config,
        ... )
        >>> app_manager.install_app_to_site("erpnext", "example.localhost")
    """

    def __init__(
        self,
        bench_name: str,
        bench_path: Path,
        docker_client: DockerClient,
        bench_config: BenchConfig,
        output_handler: OutputHandler | None = None,
        provision_image: str | None = None,
    ):
        """
        Initialize BenchAppManager.

        Args:
            bench_name: Name of the bench
            bench_path: Path to the bench directory on host
            docker_client: Docker client for container operations
            bench_config: Bench configuration object
            output_handler: Handler for output operations
            provision_image: If set, provisioning runs via plain ``docker run``
                against this image (bake/image mode) instead of ``docker compose``.
        """
        self.logger = get_logger(component="app_manager")
        self.bench_name = bench_name
        self.bench_path = bench_path
        self.docker_client = docker_client
        self.bench_config = bench_config
        self.output = output_handler or get_global_output_handler()
        self.provision_image = provision_image

        self.frappe_bench_dir: Path = host_bench_dir(bench_path)
        self.bench_cli_cmd = ["/opt/user/.bin/bench"]

    def get_current_runtime_versions(self, use_run: bool = False) -> dict[str, str | None]:
        """Get currently installed Python and Node versions from the container."""
        import re

        versions: dict[str, str | None] = {}
        versions["python"] = None
        versions["node"] = None

        try:
            result = self._container_capture(f"{BENCH_PYTHON} --version", use_run=use_run)
            if result and result.exit_code == 0:
                output = " ".join(result.combined)
                match = re.search(r"Python (\d+\.\d+\.\d+)", output)
                if match:
                    versions["python"] = match.group(1)
        except Exception:
            pass

        try:
            result = self._container_capture("node --version", use_run=use_run)
            if result and result.exit_code == 0:
                output = " ".join(result.combined)
                match = re.search(r"v(\d+\.\d+\.\d+)", output)
                if match:
                    versions["node"] = match.group(1)
        except Exception:
            pass

        return versions

    VENV_BACKUP = "env.bak"
    # `.uv/python-default` and fnm's `.fnm/aliases/default` are the symlinks every container's
    # PATH actually resolves through (see the PATH/FNM_DIR env this class builds further down) --
    # not `env/`, which only the venv itself reads. A rebuild that restores `env/` on failure but
    # leaves these pointing at the NEW interpreter strands three different answers on one bench:
    # `fmx info` reads the link, already-running processes keep whatever they loaded before the
    # kill, and the restored `env/` was built for the OLD one. They get the same backup-before-
    # mutate/restore-together treatment as `env/`, below.
    PYTHON_DEFAULT_LINK = ".uv/python-default"
    PYTHON_DEFAULT_BACKUP = ".uv/python-default.bak"
    NODE_DEFAULT_LINK = ".fnm/aliases/default"
    NODE_DEFAULT_BACKUP = ".fnm/aliases/default.bak"

    def recreate_venv(self, python_spec: str, use_run: bool) -> None:
        """Rebuild ``env/`` at ``python_spec``, keeping the previous one aside as ``env.bak``.

        The caller OWNS the outcome: it must call `commit_venv_backup` once the apps are back in
        the new venv, or `restore_venv_backup` if anything between here and there fails. A fresh
        venv with no apps installed is worse than the corrupt one the operator asked to repair, and
        this backup is the only way back to a working bench.

        The name is fixed, not timestamped: a timestamped backup cannot be found again by a restore
        path that did not create it, so the old one was unrecoverable by anything but a human who
        knew it existed -- and it accumulated a full venv per repair, none ever removed.
        """
        # Before the `rm -rf` below, which would otherwise delete the only complete venv the bench
        # has left if a previous rebuild was killed between its two renames.
        self._recover_orphaned_venv_backup(use_run=use_run)
        self._container_run(
            f"cd {CONTAINER_BENCH_DIR} && rm -rf {self.VENV_BACKUP} && "
            f"{{ [ -d env ] && mv env {self.VENV_BACKUP} || true; }} && "
            f"uv venv env --python {python_spec} --seed --link-mode=copy",
            use_run=use_run,
        )

    def _backup_runtime_link(self, link: str, backup: str, use_run: bool) -> None:
        """Snapshot ``link`` as ``backup`` right before something is about to switch it --
        the same one-shot rename `recreate_venv` uses for ``env``/``env.bak``, so
        `restore_venv_backup` can always put back exactly what was there before, including
        nothing (``backup`` stays absent when ``link`` was not yet a symlink)."""
        self._container_run(
            f"cd {CONTAINER_BENCH_DIR} && rm -f {backup} && "
            f"{{ [ -L {link} ] && cp -P {link} {backup} || true; }}",
            use_run=use_run,
        )

    def backup_python_default_link(self, use_run: bool) -> None:
        """Snapshot ``.uv/python-default`` -- call this BEFORE pointing it at a newly selected
        interpreter."""
        self._backup_runtime_link(self.PYTHON_DEFAULT_LINK, self.PYTHON_DEFAULT_BACKUP, use_run)

    def backup_node_default_link(self, use_run: bool) -> None:
        """Snapshot fnm's ``.fnm/aliases/default`` -- call this BEFORE ``fnm default`` repoints it."""
        self._backup_runtime_link(self.NODE_DEFAULT_LINK, self.NODE_DEFAULT_BACKUP, use_run)

    def commit_venv_backup(self, use_run: bool) -> None:
        """Drop the pre-repair venv, and any runtime-link snapshots taken alongside it, once the
        new environment is proven (built, and apps installed into it)."""
        self._container_run(
            f"cd {CONTAINER_BENCH_DIR} && rm -rf {self.VENV_BACKUP} {self.PYTHON_DEFAULT_BACKUP} {self.NODE_DEFAULT_BACKUP}",
            use_run=use_run,
        )

    def restore_venv_backup(self, use_run: bool) -> None:
        """Put the pre-repair venv back, discarding the half-built one -- and with it, whichever
        default-interpreter links (``.uv/python-default``, fnm's ``.fnm/aliases/default``) this
        rebuild pointed at the new runtime before failing or being interrupted, so ``env/``, the
        links and the bench config this same failure reverts (see `_setup_runtime`) all name the
        SAME python/node again."""
        self._container_run(
            f"cd {CONTAINER_BENCH_DIR} && "
            f"if [ -d {self.VENV_BACKUP} ]; then rm -rf env && mv {self.VENV_BACKUP} env; fi && "
            f"if [ -L {self.PYTHON_DEFAULT_BACKUP} ]; then rm -f {self.PYTHON_DEFAULT_LINK} && mv {self.PYTHON_DEFAULT_BACKUP} {self.PYTHON_DEFAULT_LINK}; fi && "
            f"if [ -L {self.NODE_DEFAULT_BACKUP} ]; then rm -f {self.NODE_DEFAULT_LINK} && mv {self.NODE_DEFAULT_BACKUP} {self.NODE_DEFAULT_LINK}; fi",
            use_run=use_run,
        )

    def _recover_orphaned_venv_backup(self, use_run: bool) -> None:
        """An ``env.bak`` with no ``env/`` beside it is a repair whose process was killed between
        the two renames. Building a new venv on top of that state abandons the only complete one
        the bench has, so put it back before doing anything else."""
        result = self._container_capture(
            f"cd {CONTAINER_BENCH_DIR} && [ -d {self.VENV_BACKUP} ] && [ ! -x env/bin/python ] && echo orphaned || true",
            use_run=use_run,
        )
        if result and any("orphaned" in line for line in result.combined):
            self.output.warning(
                f"Found {self.VENV_BACKUP} with no usable env/ -- a previous environment rebuild was interrupted. "
                "Restoring the environment it saved.",
            )
            self.restore_venv_backup(use_run=use_run)

    def setup_python_and_node_environments(self, use_run: bool = False, recreate_python_env: bool = False) -> bool:
        """Install the bench's required Python/Node and, when asked, rebuild ``env/`` at it.

        Returns whether the venv was rebuilt, which is the caller's signal to reinstall the apps
        into it -- and to finish the backup transaction `recreate_venv` opened.
        """
        from frappe_manager.site_manager.bench_config import (
            parse_node_version_for_runtime,
            parse_python_version_for_runtime,
        )

        venv_recreated = False
        python_version_requirement = self.bench_config.python_version
        node_version_requirement = self.bench_config.node_version

        if python_version_requirement:
            self.output.change_head("Checking Python version compatibility")

            from frappe_manager.site_manager.bench_config import extract_python_version_requirement

            frappe_app_path = self.frappe_bench_dir / "apps" / "frappe"
            frappe_python_req = None
            if frappe_app_path.exists():
                frappe_python_req = extract_python_version_requirement(frappe_app_path)

            try:
                check_current_version_cmd = f"{BENCH_PYTHON} --version"
                # 127 (env/bin/python not found yet) is the ordinary answer here: this asks
                # whether a venv already exists, before deciding whether to build one.
                result = self._container_capture(check_current_version_cmd, use_run=use_run, expected_failure=True)

                if result and result.exit_code == 0:
                    import re

                    current_version_output = " ".join(result.combined)
                    version_match = re.search(r"Python (\d+)\.(\d+)\.(\d+)", current_version_output)

                    if version_match:
                        current_major = int(version_match.group(1))
                        current_minor = int(version_match.group(2))

                        if self._python_version_satisfies_requirement(
                            current_major,
                            current_minor,
                            python_version_requirement,
                        ):
                            if frappe_python_req:
                                self.output.debug(
                                    f"✓ Python {current_major}.{current_minor} already satisfies {python_version_requirement} "
                                    f"(Frappe requires: {frappe_python_req}) - skipping installation",
                                )
                            else:
                                self.output.debug(
                                    f"✓ Python {current_major}.{current_minor} already satisfies {python_version_requirement} - skipping installation",
                                )
                            python_version_requirement = None
                        else:
                            self.output.debug(
                                f"Python {current_major}.{current_minor} does not satisfy {python_version_requirement} - will recreate venv",
                            )

            except Exception as e:
                self.logger.debug(f"Could not check current Python version: {e}")

        if python_version_requirement:
            python_version = parse_python_version_for_runtime(python_version_requirement)
            if python_version:
                self.output.change_head(f"Setting up Python environment for requirement: {python_version_requirement}")
                try:
                    scan_pythons_cmd = f"""
if [ -d {CONTAINER_BENCH_DIR}/.uv/python ]; then
    for dir in {CONTAINER_BENCH_DIR}/.uv/python/cpython-*; do
        if [ -d "$dir" ]; then
            basename "$dir"
        fi
    done 2>/dev/null | sort -u
fi
"""
                    result = self._container_capture(scan_pythons_cmd, use_run=use_run)

                    selected_python_full = None
                    selected_version = None
                    if result and result.exit_code == 0:
                        import re

                        candidates = []

                        for line in result.combined:
                            if "/usr/bin" in line or "download available" in line:
                                continue

                            match = re.search(r"cpython-(\d+)\.(\d+)\.(\d+)", line)
                            if match:
                                major = int(match.group(1))
                                minor = int(match.group(2))
                                patch = int(match.group(3))
                                if self._python_version_satisfies_requirement(major, minor, python_version_requirement):
                                    # Store the FULL directory name with platform suffix, not just cpython-X.Y.Z
                                    candidates.append((major, minor, patch, line.strip()))

                        if candidates:
                            candidates.sort(reverse=True)
                            selected_version = candidates[0]
                            selected_python_full = selected_version[3]
                            self.output.debug(
                                f"Found Python {selected_version[0]}.{selected_version[1]}.{selected_version[2]} satisfying {python_version_requirement}",
                            )

                    if not selected_python_full:
                        quoted_pkg = shlex.quote(f"cpython-{python_version}")
                        install_cmd = f"uv python install {quoted_pkg}"
                        self._container_run(install_cmd, use_run=use_run)

                        detect_installed_cmd = (
                            f"ls -1 {CONTAINER_BENCH_DIR}/.uv/python/ | grep '^{quoted_pkg}' | sort -V | tail -1"
                        )
                        result = self._container_capture(detect_installed_cmd, use_run=use_run)
                        selected_python_full = None
                        if result and result.combined:
                            import re

                            installed = []
                            for line in result.combined:
                                if "/usr/bin" in line or "download available" in line:
                                    continue
                                match = re.search(r"cpython-(\d+)\.(\d+)\.(\d+)", line)
                                if match:
                                    installed.append(
                                        (int(match.group(1)), int(match.group(2)), int(match.group(3)), line.strip()),
                                    )
                            if installed:
                                installed.sort(reverse=True)
                                selected_python_full = installed[0][3]
                        if not selected_python_full:
                            selected_python_full = f"cpython-{python_version}"

                        self.output.info(f"Installed Python {python_version} via uv")

                    if selected_python_full:
                        self.backup_python_default_link(use_run=use_run)
                        update_symlink_cmd = f"""
                        cd {CONTAINER_BENCH_DIR}/.uv
                        rm -f python-default
                        ln -sf python/{selected_python_full} python-default
                        """
                        self._container_run(update_symlink_cmd, use_run=use_run)

                    if recreate_python_env:
                        self.output.change_head(f"Creating virtual environment with {selected_python_full}")
                        self.recreate_venv(shlex.quote(selected_python_full), use_run=use_run)
                        selected_version_str = (
                            f"{selected_version[0]}.{selected_version[1]}.{selected_version[2]}"
                            if selected_version
                            else selected_python_full
                        )
                        self.output.effect(f"Created virtual environment with Python {selected_version_str}")
                        venv_recreated = True
                    else:
                        self.output.debug(f"Skipping venv recreation - Python {selected_python_full} set as default")

                except Exception as e:
                    self.output.warning(f"Failed to setup Python {python_version}: {e}")
                    self.output.warning("Continuing with default Python version")

        if recreate_python_env and not venv_recreated:
            # The block above only runs when the bench NEEDS a different interpreter: a satisfied
            # version check nulls `python_version_requirement`, which used to skip the rebuild too.
            # So the one case `--recreate-python-env` exists for -- repairing an env/ whose Python
            # is perfectly fine -- was the case it silently did nothing in. The caller asked; the
            # version check does not get a vote. Rebuild at the interpreter already selected on
            # disk rather than installing one, which is what "rebuild at the recorded Python" means.
            self.output.change_head("Recreating virtual environment")
            default_python = f"{CONTAINER_BENCH_DIR}/.uv/python-default/bin/python"
            self.recreate_venv(f"$( [ -x {default_python} ] && echo {default_python} || echo python3 )", use_run=use_run)
            self.output.effect("Recreated virtual environment")
            venv_recreated = True

        node_version_requirement = self.bench_config.node_version
        if node_version_requirement:
            self.output.change_head("Checking Node version compatibility")

            from frappe_manager.site_manager.bench_config import extract_node_version_requirement

            frappe_app_path = self.frappe_bench_dir / "apps" / "frappe"
            frappe_node_req = None
            if frappe_app_path.exists():
                frappe_node_req = extract_node_version_requirement(frappe_app_path)

            try:
                check_current_node_cmd = "node --version"
                result = self._container_capture(check_current_node_cmd, use_run=use_run)

                if result and result.exit_code == 0:
                    import re

                    current_node_output = " ".join(result.combined)
                    version_match = re.search(r"v(\d+\.\d+\.\d+)", current_node_output)

                    if version_match:
                        full_version = version_match.group(1)
                        current_major = int(full_version.split(".")[0])

                        if self._node_version_satisfies_requirement(current_major, node_version_requirement):
                            if frappe_node_req:
                                self.output.debug(
                                    f"Node {current_major} already satisfies {node_version_requirement} "
                                    f"(Frappe requires: {frappe_node_req}) - skipping installation",
                                )
                            else:
                                self.output.debug(
                                    f"Node {current_major} already satisfies {node_version_requirement} - skipping installation",
                                )
                            node_version_requirement = None
                        else:
                            self.output.debug(
                                f"Node {current_major} does not satisfy {node_version_requirement} - will install",
                            )

            except Exception as e:
                self.logger.debug(f"Could not check current Node version: {e}")

        if node_version_requirement:
            node_version = parse_node_version_for_runtime(node_version_requirement)
            if node_version:
                self.output.change_head(f"Setting up Node {node_version} environment")
                try:
                    check_cmd = f"fnm list | grep 'v{node_version}' || true"
                    result = self._container_capture(check_cmd, use_run=use_run)

                    needs_install = True
                    if result and result.combined:
                        output_text = " ".join(result.combined)
                        if f"v{node_version}" in output_text:
                            needs_install = False
                            self.output.debug(f"Node {node_version} already installed")

                    if needs_install:
                        install_cmd = f"fnm install {node_version}"
                        install_result = self._container_capture(install_cmd, use_run=use_run)
                        if install_result and install_result.exit_code == 0:
                            self.output.info(f"Installed Node {node_version} via fnm")
                        else:
                            raise Exception(
                                f"fnm install {node_version} failed with exit code {install_result.exit_code if install_result else 'unknown'}",
                            )

                    self.backup_node_default_link(use_run=use_run)
                    set_default_cmd = f"fnm default {node_version}"
                    default_result = self._container_capture(set_default_cmd, use_run=use_run)
                    if default_result and default_result.exit_code == 0:
                        self.output.info(f"Set Node {node_version} as default")
                    else:
                        self.output.warning(f"Could not set Node {node_version} as default, but continuing")

                    # Verify yarn is available (should be auto-enabled by FNM_COREPACK_ENABLED)
                    verify_yarn = "yarn --version"
                    yarn_result = self._container_capture(verify_yarn, use_run=use_run)
                    if yarn_result and yarn_result.exit_code == 0:
                        self.output.debug(f"Yarn is available for Node {node_version}")
                    else:
                        self.output.warning(
                            f"Yarn not available after Node {node_version} installation - corepack may have failed"
                        )

                except Exception as e:
                    self.output.warning(f"Failed to setup Node {node_version}: {e}")
                    self.output.warning("Continuing with default Node version")

        return venv_recreated

    def _python_version_satisfies_requirement(self, current_major: int, current_minor: int, requirement: str) -> bool:
        import re

        requirement = requirement.strip()
        current_version = f"{current_major}.{current_minor}"

        if ">=" in requirement and "<" in requirement:
            match_min = re.search(r">=(\d+)\.(\d+)", requirement)
            match_max = re.search(r"<(\d+)\.(\d+)", requirement)

            if match_min and match_max:
                min_major, min_minor = int(match_min.group(1)), int(match_min.group(2))
                max_major, max_minor = int(match_max.group(1)), int(match_max.group(2))

                if current_major > min_major or (current_major == min_major and current_minor >= min_minor):
                    if current_major < max_major or (current_major == max_major and current_minor < max_minor):
                        return True

        elif requirement.startswith("^"):
            match = re.search(r"\^(\d+)\.(\d+)", requirement)
            if match:
                req_major, req_minor = int(match.group(1)), int(match.group(2))
                return current_major == req_major and current_minor >= req_minor

        elif re.match(r"^\d+\.\d+$", requirement):
            return current_version == requirement

        return False

    def _node_version_satisfies_requirement(self, current_major: int, requirement: str) -> bool:
        import re

        requirement = requirement.strip()

        if ">=" in requirement:
            match = re.search(r">=(\d+)", requirement)
            if match:
                min_major = int(match.group(1))
                return current_major >= min_major

        elif requirement.startswith("^"):
            match = re.search(r"\^(\d+)", requirement)
            if match:
                req_major = int(match.group(1))
                return current_major == req_major

        elif re.match(r"^\d+$", requirement):
            return current_major == int(requirement)

        return False

    def install_apps(
        self,
        apps_list: list[AppConfig],
        github_token: str | None = None,
        use_uv: bool = True,
        force_reinstall: bool = False,
        clone_only: bool = False,
        skip_clone: bool = False,
        use_run: bool = False,
    ) -> list[AppConfig]:
        """
        Install apps to the bench (clone, install Python/Node deps, build).

        Returns:
            List of AppConfig objects with corrected module names after cloning
        """
        if not apps_list:
            self.output.debug("No apps to install")
            return []

        apps_config = apps_list

        if not skip_clone:
            self.output.change_head(f"Cloning {len(apps_config)} apps in parallel")
            try:
                cloner = AppCloner(
                    apps_dir=self.frappe_bench_dir / "apps",
                    github_token=github_token,
                    output_handler=self.output,
                )
                cloned_apps = cloner.clone_apps_parallel(apps_config)
                # len(cloned_apps) counts reused directories too, so this read "Cloned 5 apps
                # successfully" for a run that cloned none of them.
                reused = len(cloner.skipped_apps)
                fresh = len(cloned_apps) - reused
                summary = f"Cloned {fresh} apps successfully"
                if reused:
                    summary += f"; reused {reused} already present ({', '.join(sorted(cloner.skipped_apps))})"
                self.output.info(summary)

                self._update_apps_txt(apps_config)
                self._update_apps_list_with_corrected_names(apps_config)
            except AppClonerError as e:
                raise BenchOperationBenchInstallAppInPythonEnvFailed(
                    bench_name=self.bench_name,
                    app_name="multiple apps",
                ) from e

        if clone_only:
            return apps_config

        self.output.change_head("Installing Python dependencies")
        self._install_python_deps_with_uv(apps_config, use_uv=use_uv, use_run=use_run)
        self.output.effect("Installed Python dependencies")

        self.output.change_head("Installing Node dependencies")
        self._install_node_deps(use_run=use_run)
        self.output.effect("Installed Node dependencies")

        self.output.change_head("Building frontend assets")
        self.build(use_run=use_run)
        self.output.effect("Built frontend assets")

        return apps_config

    def graft_apps(
        self,
        overrides: list[AppConfig],
        stash: bool = False,
        use_run: bool = False,
    ) -> tuple[list[str], Path | None]:
        """Graft app overrides onto the workspace: replace existing apps or add new ones.

        Clones land in a temp dir first: the cloner skips existing paths, and an
        app's real identity (Python module name; e.g. repo ``frappe-hello-world``
        -> module ``frappe_hello_world``) is only known AFTER cloning. Each
        resolved app then replaces its current copy in place or is appended as a
        new app; ``apps.txt`` + ``bench_config.apps_list`` are merged by module
        name; deps install into the venv; assets rebuild only for grafted apps.

        ``stash=True`` (existing benches) moves replaced app code aside into a
        timestamped stash dir instead of deleting it -- it may hold uncommitted
        work. ``stash=False`` (fresh seeded creates) removes the replaced copy.

        Returns ``(added_app_names, stash_dir)`` -- apps NOT previously in the
        bench (callers install those to the site), and the stash dir when
        anything was stashed.
        """
        import shutil
        from datetime import UTC, datetime

        from frappe_manager.site_manager.modules.app_cloner import AppCloner

        apps_dir = self.frappe_bench_dir / "apps"
        tmp_dir = apps_dir / ".fm-graft-tmp"
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True)

        # apps.txt on disk is the truth for what the bench currently has --
        # bench_config.apps_list can be stale/empty (e.g. image-created benches).
        apps_txt = self.frappe_bench_dir / "sites" / "apps.txt"
        current_names = [n.strip() for n in apps_txt.read_text().splitlines() if n.strip()] if apps_txt.exists() else []
        if not current_names:
            current_names = [a.name for a in self.bench_config.apps_list]
        existing = set(current_names)
        added: list[str] = []
        stash_dir: Path | None = None

        self.output.change_head(f"Cloning {len(overrides)} override app(s)")
        try:
            cloner = AppCloner(
                apps_dir=tmp_dir,
                github_token=self.bench_config.github_token,
                output_handler=self.output,
            )
            cloner.clone_apps_parallel(overrides)  # corrects each AppConfig.name to the module name

            for app in overrides:
                src = tmp_dir / app.name
                target = apps_dir / app.name
                if app.name in existing:
                    self.output.info(f"Replacing app {app.name} ({app.repo}:{app.ref or 'default'})")
                else:
                    if app.name != "frappe":  # the framework is never "installed to site"
                        added.append(app.name)
                    self.output.info(f"Adding app {app.name} ({app.repo}:{app.ref or 'default'})")
                if target.exists():
                    if stash:
                        if stash_dir is None:
                            ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
                            stash_dir = self.frappe_bench_dir / f".fm-apps-stash-{ts}"
                            stash_dir.mkdir()
                        shutil.move(str(target), str(stash_dir / app.name))
                    else:
                        shutil.rmtree(target)
                shutil.move(str(src), str(target))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        # apps.txt and bench_config.apps_list carry the merged truth (merge base =
        # the on-disk names so a stale config can never clobber real apps).
        configs = {a.name: a for a in self.bench_config.apps_list}
        current_list = [configs.get(n, AppConfig.from_string(n)) for n in current_names]
        self.bench_config.apps_list = merge_app_overrides(current_list, overrides)
        write_text_atomic(apps_txt, "\n".join(a.name for a in self.bench_config.apps_list) + "\n")

        self.output.change_head("Installing grafted app dependencies into the venv")
        self._install_python_deps_with_uv(overrides, use_uv=self.bench_config.use_uv, use_run=use_run)
        self._install_node_deps(use_run=use_run)
        self.output.change_head("Building assets for grafted apps")
        self.build(app_list=[a.name for a in overrides], use_run=use_run)
        self.output.effect(f"Grafted app(s): {', '.join(a.name for a in overrides)}")
        return added, stash_dir

    def _install_python_deps_with_uv(self, apps: list[AppConfig], use_uv: bool = True, use_run: bool = False) -> None:
        """
        Install Python dependencies using UV (much faster than pip).

        Strategy:
        1. Try UV first (10-100x faster)
        2. Fall back to pip if UV fails

        UV targets the bench virtual environment at /workspace/frappe-bench/env
        """
        if use_uv:
            try:
                check_cmd = "which uv"
                self._container_capture(check_cmd, use_run=use_run)

                for app in apps:
                    install_cmd = [
                        "uv",
                        "pip",
                        "install",
                        "--python",
                        BENCH_PYTHON,
                        "--no-cache-dir",
                        "-e",
                        f"apps/{app.name}",
                    ]
                    install_cmd_str = " ".join(install_cmd)
                    self._container_run(install_cmd_str, use_run=use_run)

                return
            except Exception as uv_error:
                self.logger.debug(f"UV installation failed, attempting uv pip fallback: {uv_error}")

                try:
                    for app in apps:
                        fallback_cmd = " ".join(
                            [
                                "uv",
                                "pip",
                                "install",
                                "--python",
                                BENCH_PYTHON,
                                "--no-cache-dir",
                                "-e",
                                f"apps/{app.name}",
                            ]
                        )
                        self._container_run(fallback_cmd, use_run=use_run)
                    self.output.print("Installed apps via uv pip fallback (first attempt failed)")
                except Exception:
                    raise

                return

        for app in apps:
            install_cmd = " ".join(
                [
                    "uv",
                    "pip",
                    "install",
                    "--python",
                    BENCH_PYTHON,
                    "--no-cache-dir",
                    "-e",
                    f"apps/{app.name}",
                ]
            )
            self._container_run(install_cmd, use_run=use_run)

    def _install_node_deps(self, use_run: bool = False) -> None:
        """Install Node.js dependencies for all apps."""
        node_cmd = " ".join(self.bench_cli_cmd + ["setup", "requirements", "--node"])
        self._container_run(node_cmd, use_run=use_run)

    def _update_apps_txt(self, apps: list[AppConfig]) -> None:
        """
        Update apps.txt to register newly cloned apps.

        The apps.txt file lists all apps in the bench and is required
        for Frappe to recognize and install apps to sites.

        Args:
            apps: List of AppConfig objects for apps to add
        """
        apps_txt_path = self.frappe_bench_dir / "sites" / "apps.txt"

        existing_apps = []
        if apps_txt_path.exists():
            existing_apps = apps_txt_path.read_text().strip().split("\n")
            existing_apps = [app.strip() for app in existing_apps if app.strip()]

        appended = [a.name for a in apps if a.name not in existing_apps]
        existing_apps.extend(appended)

        write_text_atomic(apps_txt_path, "\n".join(existing_apps) + "\n")
        # len(apps) counted every app passed in, including ones already listed, so the logged
        # number was wrong as well as invisible. apps.txt is the file Frappe trusts.
        self.logger.debug(f"Updated apps.txt, appended {len(appended)}: {', '.join(appended)}")
        if appended:
            self.output.info(f"Added to apps.txt: {', '.join(appended)}")

    def _update_apps_list_with_corrected_names(self, apps_config: list[AppConfig]) -> None:
        for i, app_config in enumerate(apps_config):
            if i < len(self.bench_config.apps_list):
                self.bench_config.apps_list[i] = app_config

    def install_app_to_site(
        self,
        app: str,
        site_name: str | None = None,
    ) -> None:
        """
        Install an app to a Frappe site.

        This runs 'bench --site <site> install-app' to install the app
        to the specified site.

        Args:
            app: App name to install
            site_name: Site name. Defaults to bench_name.

        Raises:
            BenchOperationBenchAppInSiteFailed: If installation fails

        Example:
            >>> app_manager.install_app_to_site("erpnext", "example.localhost")
        """
        if site_name is None:
            site_name = self.bench_name

        app_install_site_command = self.bench_cli_cmd + ["--site", site_name]
        app_install_site_command += ["install-app", app]
        app_install_site_command = " ".join(app_install_site_command)

        self._container_run(
            app_install_site_command,
            on_failure=lambda: BenchOperationBenchAppInSiteFailed(bench_name=self.bench_name, app_name=app),
        )

    def install_apps_to_site(
        self,
        site_name: str | None = None,
    ) -> None:
        """
        Install all available apps to a site in the order specified in bench_config.

        Installs apps in the same order as provided by the user to respect dependencies.

        Args:
            site_name: Site to install into. Defaults to the bench's own site.

        Example:
            >>> app_manager.install_apps_to_site("example.localhost")
        """
        # The bench's SITE, not its bench name -- they're the same string only while a bench holds one
        # site named after it. Defaulting to the bench name instead would 404 every install on a bench
        # like `shop` serving `shop.localhost`.
        if site_name is None:
            site_name = self.bench_config.primary_site

        for app_config in self.bench_config.apps_list:
            app_name = app_config.name
            self.output.change_head(f"Installing app {app_name} in site")
            self.install_app_to_site(app_name, site_name)
            # `site_name` is right there: on a multi-site bench "Installed app X in site" cannot
            # answer which site got it.
            self.output.effect(f"Installed app {app_name} in {site_name}")

    def build(self, app_list: list[str] | None = None, use_run: bool = False) -> None:
        """
        Build bench assets.

        This runs 'bench build' to compile and bundle frontend assets.

        Args:
            app_list: List of specific apps to build. If None, builds all apps.
            use_run: If True, use 'docker compose run --rm' instead of 'exec'

        Raises:
            BenchOperationBenchBuildFailed: If build fails

        Example:
            >>> app_manager.build()  # Build all apps
            >>> app_manager.build(["frappe", "erpnext"])  # Build specific apps
        """
        build_cmd = self.bench_cli_cmd + ["build"]

        if app_list is not None:
            for app in app_list:
                build_cmd += ["--app"] + [app]

        self._container_run(
            " ".join(build_cmd),
            on_failure=lambda: BenchOperationBenchBuildFailed(bench_name=self.bench_name, apps=app_list),
            use_run=use_run,
        )

    def _filter_docker_warnings(self, output: SubprocessOutput) -> SubprocessOutput:
        """Filter out Docker Compose warning messages from captured output."""
        import re

        if not output.combined:
            return output

        filtered_lines = []
        docker_warning_pattern = re.compile(r'^time=".*?" level=(warning|info|error) msg=')

        for line in output.combined:
            if not docker_warning_pattern.match(line.strip()):
                filtered_lines.append(line)

        output.combined = filtered_lines
        return output

    def _site_env(self) -> dict[str, str]:
        """``MYSQL_HOME`` for this bench's site when its database is external.

        Frappe builds every ``mariadb`` / ``mariadb-dump`` shell-out from user,
        socket, host, port and password alone and never reads ``db_ssl_*``
        (``frappe/database/__init__.py``, ``get_command``), so the CLI half of
        TLS cannot come from ``site_config.json``. The client does read
        ``<dir>/my.cnf`` when ``MYSQL_HOME=<dir>``, and that option file is what
        carries ``ssl-ca`` and ``ssl-verify-server-cert``.

        Empty for a ``mariadb`` bench, and deliberately so: an option file
        naming an external CA would make the client reject ``mariadb``'s own
        certificate.
        """
        if self.bench_config.get_database_config(self.bench_name) is None:
            return {}
        return {"MYSQL_HOME": db_tls.site_mysql_home(self.bench_name)}

    def _container_capture(
        self, command: str, use_run: bool, expected_failure: bool = False
    ) -> SubprocessOutput | None:
        """Run ``command`` in the container and hand back its captured output.

        The runtime-version and inventory checks all want the same thing: the
        output itself, and no ``BenchOperation*`` translation of a docker failure
        -- each caller either inspects ``exit_code`` or sits inside its own
        ``try``.
        """
        return self._container_run(
            command, capture_output=True, use_run=use_run, expected_failure=expected_failure
        )

    def _container_run(
        self,
        command: str,
        on_failure: Callable[[], BenchOperationException] | None = None,
        capture_output: bool = False,
        user: str = "frappe",
        workdir: str = CONTAINER_BENCH_DIR,
        service: str = "frappe",
        use_run: bool = False,
        env: dict[str, str] | None = None,
        expected_failure: bool = False,
    ) -> SubprocessOutput | None:
        """
        Execute a command inside the bench container.

        This is an internal helper method that wraps docker_client.compose.exec
        or docker_client.compose.run depending on use_run parameter.

        Args:
            command: Shell command to execute
            on_failure: Builds the exception to raise if the command fails. Called only on failure
            capture_output: Whether to capture output instead of streaming
            user: User to run command as (default: frappe)
            workdir: Working directory (default: /workspace/frappe-bench)
            service: Docker service name (default: frappe)
            use_run: If True, use 'docker compose run --rm' instead of 'exec' (default: False)
            expected_failure: A non-zero exit here is a routine answer (a probe), not a fault;
                forwarded so the event stream doesn't read it as one.
            env: Extra environment for this one exec, merged over the site's own
                ``MYSQL_HOME`` (which is added automatically for an external
                database). Never pass a secret: an ``--env`` value shows up in
                the container's process listing.

        Returns:
            SubprocessOutput if capture_output=True, None otherwise

        Raises:
            BenchOperationException: If command fails and on_failure is provided
            DockerException: If command fails and no exception object provided
        """
        # The narrow, exact-CA option file for anything fm runs itself; the
        # long-running services get the bench-wide bundle from their compose env.
        exec_env = {**self._site_env(), **(env or {})}
        env_options = [f"{k}={v}" for k, v in exec_env.items()] or None

        try:
            if use_run and self.provision_image:
                return self._run_in_provision_image(
                    command,
                    capture_output=capture_output,
                    workdir=workdir,
                    env=exec_env,
                )

            # The two transports disagree about where the working directory goes:
            # ``run`` starts a fresh container at the image's own workdir, so the
            # ``cd`` has to be part of the shell string; ``exec`` joins a running
            # container and takes ``workdir``/``user`` as compose options.
            if use_run:
                transport = self.docker_client.compose.run
                call_kwargs: dict[str, Any] = {
                    "service": service,
                    "command": f"/bin/bash -c 'cd {workdir} && {command}'",
                    "rm": True,
                    "entrypoint": "/exec-entrypoint.sh",
                    "env": env_options,
                    "expected_failure": expected_failure,
                }
            else:
                transport = self.docker_client.compose.exec
                call_kwargs = {
                    "service": service,
                    "command": f"/bin/bash -c '{command}'",
                    "user": user,
                    "workdir": workdir,
                    "env": env_options,
                    "expected_failure": expected_failure,
                }

            if capture_output:
                captured = cast("SubprocessOutput", transport(**call_kwargs, stream=False))
                return self._filter_docker_warnings(captured)

            streamed = cast("Iterator[tuple[str, bytes]]", transport(**call_kwargs, stream=True))
            self.output.live_lines(streamed, line_filters=DOCKER_LINE_NOISE)

        except DockerException as e:
            if on_failure is not None:
                # A factory, not a ready-made exception: eager construction would build one on every call
                # even though this path usually succeeds, and the helper would then mutate a caller-owned
                # object.
                error = on_failure()
                error.set_output(e.output)
                raise error from e
            raise

    def _run_in_provision_image(
        self,
        command: str,
        capture_output: bool = False,
        workdir: str = CONTAINER_BENCH_DIR,
        env: dict[str, str] | None = None,
    ) -> SubprocessOutput | None:
        """Run a bench command via plain ``docker run`` against ``self.provision_image``.

        Ported from fmd's image runner: remap the frappe uid/gid to the host
        user so the bind-mounted build-context is writable, drop privileges to
        frappe, then exec the command. Used by ``fm bake`` (image mode) where no
        long-running compose service exists. Mirrors the compose ``use_run``
        branch for capture vs. stream output. ``env`` (the caller's, plus the
        site's ``MYSQL_HOME``) is merged last, over the runtime defaults.
        """
        bench_mount = CONTAINER_BENCH_DIR

        # bake owns frappe_bench_dir; ensure it exists for the bind-mount.
        self.frappe_bench_dir.mkdir(parents=True, exist_ok=True)

        host_uid = os.getuid()
        host_gid = os.getgid()

        inner_cmd = f"source /etc/bash.bashrc; cd {workdir} && {command}"
        bash_script = (
            f"usermod -u {host_uid} frappe 2>/dev/null; "
            f"groupmod -g {host_gid} frappe 2>/dev/null; "
            f"chown -R frappe:frappe {bench_mount} 2>/dev/null; "
            f"exec gosu frappe /bin/bash -c {shlex.quote(inner_cmd)}"
        )
        bash_command = ["-c", bash_script]

        run_env = {
            "HOME": bench_mount,
            "USER": "frappe",
            "GROUP": "frappe",
            "PATH": f"{bench_mount}/.uv/python-default/bin:{bench_mount}/.fnm/aliases/default/bin:/usr/local/bin:/opt/user/.bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
            "FNM_DIR": f"{bench_mount}/.fnm",
            "FNM_NODE_DIST_MIRROR": "https://nodejs.org/dist",
            "FNM_MULTISHELL_PATH": f"{bench_mount}/.fnm",
            "FNM_COREPACK_ENABLED": "true",
            "COREPACK_HOME": f"{bench_mount}/.fnm/corepack",
            "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
            "UV_PYTHON_INSTALL_DIR": f"{bench_mount}/.uv/python",
            "UV_CACHE_DIR": f"{bench_mount}/.uv/cache",
            "UV_PYTHON_DOWNLOADS": "automatic",
            "UV_PYTHON_PREFERENCE": "only-managed",
            "BENCH_USE_UV": "true",
            "PYTHONUNBUFFERED": "1",
            "LC_ALL": "en_US.UTF-8",
            "LANG": "en_US.UTF-8",
            "LANGUAGE": "en_US.UTF-8",
            **{
                k: os.environ[k]
                for k in ("DOCKER_HOST", "GITHUB_TOKEN", "GIT_TOKEN", "UV_LINK_MODE", "DOCKER_DEFAULT_PLATFORM")
                if k in os.environ
            },
            **(env or {}),
        }

        result = self.docker_client.run(
            image=self.provision_image,
            user="root",
            command=shlex.join(bash_command),
            entrypoint="/bin/bash",
            volume=[f"{self.frappe_bench_dir}:{bench_mount}"],
            env=run_env,
            workdir=workdir,
            pull="missing",
            rm=True,
            stream=not capture_output,
        )

        if capture_output:
            return self._filter_docker_warnings(cast("SubprocessOutput", result))

        self.output.live_lines(cast("Iterator[tuple[str, bytes]]", result), line_filters=DOCKER_LINE_NOISE)
        return None
