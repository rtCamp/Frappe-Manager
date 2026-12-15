"""Shared bench provisioning.

The single provisioning path used by both `fm create` (mount runtime, exec into
the live bench) and `fm bake` (image runtime, one-shot container). The only
difference between the two callers is the ``use_run`` seam on
``BenchAppManager._container_run`` (``False`` = ``docker compose exec`` into a
running bench, ``True`` = ``docker compose run --rm`` in a fresh container) and
the target frappe-bench directory. Extracted from
``BenchOrchestrator._phase2_initialize_bench`` so image bake reuses it verbatim.

Per-app build hooks (``[[apps.hooks]]`` / ``[[apps.hooks.host]]`` with
``{before,after}_{deps,build}``) run here when any app configures them — around
that app's dependency install and asset build, shared by create and bake (see
``frappe_manager.site_manager.hooks``). When no app has build hooks the untouched
``install_apps(skip_clone=True)`` fast path runs.
"""

import contextlib
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import typer

from frappe_manager import CONTAINER_BENCH_DIR
from frappe_manager.docker import DOCKER_LINE_NOISE, DockerException
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.output_manager import OutputHandler
from frappe_manager.output_manager import blocks
from frappe_manager.site_manager.bench_config import (
    AppConfig,
    extract_node_version_requirement,
    extract_python_version_requirement,
    parse_node_version_for_runtime,
    parse_python_version_for_runtime,
    validate_node_version_compatibility,
    validate_python_version_compatibility,
)
from frappe_manager.site_manager.hooks import app_has_build_hooks, hook_env, hook_script
from frappe_manager.site_manager.modules.bench_app import BenchAppManager
from frappe_manager.utils.docker import run_command_with_exit_code


class ProvisionHookError(FrappeManagerException):
    """Raised when a build hook fails during provisioning."""


def _refuse_incompatible_runtime(output, *, label, flag, wanted, requirement, validate, suggest) -> None:
    """Refuse a runtime version the bench's apps reject, in the shape `fm update` already uses.

    Silent when the requirement could not be read: an unreadable pin is not evidence of a
    conflict, and refusing on one would block a build that would have worked.
    """
    if not requirement:
        return
    compatible, reason = validate(wanted, requirement)
    if compatible:
        return
    blocks.fact(output, label, wanted)
    blocks.fact(output, "Frappe requires", requirement)
    output.display_error(reason, emoji_code=":cross_mark:")
    suggested = suggest(requirement)
    if suggested:
        blocks.hint(output, f"{flag} {suggested}")
    blocks.hint(output, "--skip-version-check", because="bypasses this validation (not recommended)")
    raise typer.Exit(code=2)


def provision(
    app_manager: BenchAppManager,
    apps: list[AppConfig],
    *,
    output: OutputHandler,
    use_uv: bool = True,
    github_token: str | None = None,
    use_run: bool = True,
    detect_versions: bool = True,
    skip_version_check: bool = False,
) -> list[AppConfig]:
    """Clone apps -> detect/setup Python+Node runtimes -> install deps + build.

    Mutates ``app_manager.bench_config.python_version``/``node_version`` when
    ``detect_versions`` is set and they are unset. Returns the (possibly
    module-name-corrected) app list from the final install pass. When any app
    configures build hooks they are run around that app's install/build steps;
    otherwise the untouched ``install_apps`` fast path runs.
    """
    output.change_head("Cloning apps")
    app_manager.install_apps(
        apps,
        github_token=github_token,
        use_uv=use_uv,
        clone_only=True,
        use_run=use_run,
    )

    bench_config = app_manager.bench_config
    if detect_versions:
        frappe_app_path = app_manager.frappe_bench_dir / "apps" / "frappe"
        if frappe_app_path.exists():
            if not bench_config.python_version:
                detected_python = extract_python_version_requirement(frappe_app_path)
                if detected_python:
                    bench_config.python_version = detected_python
                    output.info(f"Detected Python version requirement: {detected_python}")
            elif not skip_version_check:
                # The same check `fm update` runs, at the first moment a create can run it: the
                # requirement lives in frappe's own metadata, so it is unknowable until the clone
                # above. Unchecked, an incompatible --python was discovered by `uv pip install`
                # minutes later, on "your requirements are unsatisfiable", leaving a half-built
                # bench behind.
                _refuse_incompatible_runtime(
                    output,
                    label="Python",
                    flag="--python",
                    wanted=bench_config.python_version,
                    requirement=extract_python_version_requirement(frappe_app_path),
                    validate=validate_python_version_compatibility,
                    suggest=parse_python_version_for_runtime,
                )

            if not bench_config.node_version:
                detected_node = extract_node_version_requirement(frappe_app_path)
                if detected_node:
                    bench_config.node_version = detected_node
                    output.info(f"Detected Node version requirement: {detected_node}")
            elif not skip_version_check:
                _refuse_incompatible_runtime(
                    output,
                    label="Node",
                    flag="--node",
                    wanted=bench_config.node_version,
                    requirement=extract_node_version_requirement(frappe_app_path),
                    validate=validate_node_version_compatibility,
                    suggest=parse_node_version_for_runtime,
                )

    if bench_config.python_version or bench_config.node_version:
        app_manager.setup_python_and_node_environments(use_run=use_run, recreate_python_env=True)

    if any(app.hooks and app_has_build_hooks(app.hooks) for app in apps):
        return _install_with_app_hooks(app_manager, apps, use_uv=use_uv, use_run=use_run, output=output)

    output.change_head("Installing dependencies for all apps")
    return app_manager.install_apps(
        apps,
        github_token=github_token,
        use_uv=use_uv,
        skip_clone=True,
        use_run=use_run,
    )


def _run_build_hook(
    app_manager: BenchAppManager,
    value: str | None,
    phase: str,
    env: dict[str, str],
    *,
    on_host: bool,
    use_run: bool,
    output: OutputHandler,
) -> None:
    """Run one build hook on the host (bash subprocess in the bench dir) or in the
    provisioning container (temp script on the logs mount via ``_container_run``).
    ``None``/empty values are skipped. A non-zero exit raises ``ProvisionHookError``,
    failing the provision/bake."""
    if not value:
        return
    script = hook_script(value, env)
    output.change_head(f"Running {phase} hook ({'host' if on_host else 'container'})")
    if on_host:
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
            fh.write(script)
            script_path = fh.name
        try:
            # Streamed, not captured: a hook can run for minutes, and its output arriving only
            # after it ends is the difference between watching a provision and waiting blind.
            # Both pipes go through fm, so stderr reaches the file too -- it used to be read only
            # when the hook failed, and discarded when it did not.
            try:
                output.live_lines(
                    cast(
                        "Iterator[tuple[str, bytes]]",
                        run_command_with_exit_code(["bash", script_path], stream=True, cwd=str(app_manager.frappe_bench_dir)),
                    ),
                    line_filters=DOCKER_LINE_NOISE,
                )
            except DockerException as e:
                raise ProvisionHookError(f"{phase} hook (host) failed (exit {e.output.exit_code})") from e
        finally:
            with contextlib.suppress(OSError):
                Path(script_path).unlink()
        return

    logs_dir = app_manager.frappe_bench_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    safe_phase = phase.replace(" ", "_").replace("/", "_")
    name = f".fm_build_hook_{safe_phase}_{int(time.time())}.sh"
    host_script = logs_dir / name
    container_script = f"{CONTAINER_BENCH_DIR}/logs/{name}"
    host_script.write_text(script)
    try:
        result = app_manager._container_run(f"bash {container_script}", capture_output=True, use_run=use_run)  # noqa: SLF001
        for line in getattr(result, "combined", None) or []:
            if line.strip():
                # The operator's own hook script: another program's output, so it rides `relay`
                # and not `print`. As a print it reached the terminal and nothing else -- no
                # file log, no --events stream, and no cmd id to join its lines to the command.
                output.relay(line.strip())
    except Exception as e:
        raise ProvisionHookError(f"{phase} hook (container) failed: {e}") from e
    finally:
        with contextlib.suppress(OSError):
            host_script.unlink()


def _install_with_app_hooks(
    app_manager: BenchAppManager,
    apps: list[AppConfig],
    *,
    use_uv: bool,
    use_run: bool,
    output: OutputHandler,
) -> list[AppConfig]:
    """Per-app install with build hooks: for each app run its deps hooks (host then
    container) around ``uv`` python-deps install, then one global node-deps install,
    then for each app run its build hooks around ``bench build --app <name>``."""
    app_names = ",".join(app.name for app in apps)

    def app_env(app: AppConfig) -> dict[str, str]:
        return hook_env(
            {
                "BENCH_PATH": str(app_manager.frappe_bench_dir),
                "APPS": app_names,
                "APP": app.name,
            }
        )

    def run(app: AppConfig, value: str | None, phase: str, *, on_host: bool) -> None:
        _run_build_hook(
            app_manager,
            value,
            phase,
            app_env(app),
            on_host=on_host,
            use_run=use_run,
            output=output,
        )

    # One summary per loop, not one line per app: the per-item detail is at -v, which is the
    # same rule that collapsed the per-app clone lines.
    installed: list[str] = []
    for app in apps:
        hooks = app.hooks
        host = hooks.host if hooks else None
        run(app, host.before_deps if host else None, f"{app.name} before_deps", on_host=True)
        run(app, hooks.before_deps if hooks else None, f"{app.name} before_deps", on_host=False)
        output.change_head(f"Installing Python dependencies for {app.name}")
        app_manager._install_python_deps_with_uv([app], use_uv=use_uv, use_run=use_run)  # noqa: SLF001
        output.info(f"Installed Python dependencies for {app.name}")
        installed.append(app.name)
        run(app, hooks.after_deps if hooks else None, f"{app.name} after_deps", on_host=False)
        run(app, host.after_deps if host else None, f"{app.name} after_deps", on_host=True)

    if installed:
        output.print(f"Installed Python dependencies for {len(installed)} app(s): {', '.join(installed)}")

    output.change_head("Installing Node dependencies")
    app_manager._install_node_deps(use_run=use_run)  # noqa: SLF001
    output.print("Installed Node dependencies")

    built: list[str] = []
    for app in apps:
        hooks = app.hooks
        host = hooks.host if hooks else None
        run(app, host.before_build if host else None, f"{app.name} before_build", on_host=True)
        run(app, hooks.before_build if hooks else None, f"{app.name} before_build", on_host=False)
        output.change_head(f"Building frontend assets for {app.name}")
        app_manager.build(app_list=[app.name], use_run=use_run)
        output.info(f"Built frontend assets for {app.name}")
        built.append(app.name)
        run(app, hooks.after_build if hooks else None, f"{app.name} after_build", on_host=False)
        run(app, host.after_build if host else None, f"{app.name} after_build", on_host=True)

    if built:
        output.print(f"Built frontend assets for {len(built)} app(s): {', '.join(built)}")

    return apps
