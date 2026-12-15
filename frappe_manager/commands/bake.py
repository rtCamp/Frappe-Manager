import tempfile
from pathlib import Path
from typing import Annotated, Literal, cast

import tomlkit
import typer
from typer_examples import example

from frappe_manager import (
    CLI_BENCH_CONFIG_FILE_NAME,
    CLI_BENCHES_DIRECTORY,
    STABLE_APP_BRANCH_MAPPING_LIST,
)
from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import blocks, get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import AppConfig, BenchConfig, BenchRuntime, BuildConfig
from frappe_manager.site_manager.deploy_config_overlay import (
    ConfigOverlayError,
    apply_config_overlays,
    merge_overlays,
)
from frappe_manager.site_manager.modules.bake import BakeError, BakeManager
from frappe_manager.utils.callbacks import (
    apps_list_validation_callback,
    sitename_callback,
    sites_autocompletion_callback,
)
from frappe_manager.utils.helpers import ImageRef, has_explicit_tag
from frappe_manager.utils.process_lock import bench_lock_scope


def _bake_name(image: str | None) -> str:
    """A provisioning/container name for a standalone bake, from the repository's last path
    segment (``ghcr.io/acme/mysite:v42`` -> ``mysite``).

    Through ``ImageRef`` rather than splitting by hand: the reference may carry a registry
    ``host:port`` and a digest, and a naive split lands on either.
    """
    if image:
        name = ImageRef.parse(image).name.rsplit("/", 1)[-1]
        if name:
            return name
    return "fm-bake"


def _image_bench_bake_refusal(name: str, bc: BenchConfig) -> str:
    """Why a bench-mode bake refuses an image-runtime bench, and what to run instead."""
    current = bc.deployments.current.app_image if bc.deployments and bc.deployments.current else None
    runs = f" It currently runs {current}." if current else ""
    repo = bc.image or "ghcr.io/acme/mybench"
    return (
        f"'{name}' is an image-runtime bench, so it has no editable workspace to bake from and its "
        f"apps live inside the image, not in bench_config.toml.{runs} Build a new image from your app "
        f"source with a standalone bake -- 'fmx bake --apps <app:branch> --app-image {repo}' (or a --config "
        f"carrying \\[\\[apps]]) -- then deploy it here with 'fmx switch {name} <image>'."
    )


def _mount_bench_bake_notice(name: str) -> str:
    """Why `fm switch` will refuse this bake, before the build spends the minutes."""
    return (
        f"'{name}' is a mount-runtime bench, so 'fmx switch {name}' will refuse this image: runtime "
        "is fixed at create time. The image is still usable -- seed a new bench from it with "
        "'fmx create NAME --runtime image --app-image <image>'."
    )


def _mount_bench_bake_next_step(name: str) -> str:
    """The same fact once the tag exists, so the operator has a command to run rather than a
    constraint to remember."""
    return f"'{name}' is mount runtime, so this image cannot be deployed to it."


def _bake_result(built_tag: str, bake_manager: BakeManager, *, standalone: bool) -> dict:
    """What the next command needs: the image just built, its nginx companion (bake's own choice,
    never re-derived from the app tag), whether it reached the registry, and what to run on it.

    The hint is always the create form. Bake REFUSES an image-runtime bench before building --
    an image bench mounts no editable workspace, so there is nothing on disk to bake from -- so
    every bake that gets this far came from a mount bench or a standalone build, and neither can
    deploy its own image with `fmx switch`.
    """
    result: dict = {"image": built_tag, "nginx_image": bake_manager.nginx_tag}
    if bake_manager.pushed:
        digests = bake_manager.docker_client.image_repo_digests(built_tag)
        if digests:
            result["digest"] = digests[0]
    result["pushed"] = bake_manager.pushed
    result["runtime_hint"] = f"fmx create NAME --runtime image --app-image {built_tag}"
    result["standalone"] = standalone
    return result


def _base_image_callback(value: str | None) -> str | None:
    """``--base-image`` pins a specific base, so a floating repo is almost certainly a mistake.

    A digest is accepted too: this only ever becomes the Dockerfile ``FROM``, never something
    whose companion image is derived by name, so pinning it by digest is perfectly safe.
    """
    if value and not ImageRef.parse(value).is_pinned:
        raise typer.BadParameter(
            "--base-image must be pinned to a specific version: an explicit ':tag' or an "
            "'@sha256:...' digest, e.g. 'ghcr.io/acme/frappe-custom:v15'.",
        )
    return value


def _frappe_first(apps: list[AppConfig]) -> list[AppConfig]:
    """Ensure frappe is present and first, mirroring ``fm create``."""
    frappe_app = None
    others: list[AppConfig] = []
    for app in apps:
        if app.name == "frappe" or app.name.endswith("/frappe"):
            frappe_app = app
        else:
            others.append(app)
    if frappe_app is None:
        frappe_app = AppConfig.from_string(f"frappe:{STABLE_APP_BRANCH_MAPPING_LIST['frappe']}")
    return [frappe_app, *others]


def _build_standalone_config(
    apps: list[AppConfig],
    image: str | None,
    python_version: str | None,
    node_version: str | None,
    github_token: str | None,
    config: list[str],
) -> BenchConfig:
    """Assemble a transient ``BenchConfig`` for a bench-less bake.

    The flags seed a minimal base config; each ``--config`` overlay deep-merges
    on top (later wins), exactly like the bench-mode overlay. No bench dir is
    touched -- bake provisions the resulting apps into a temp build context.
    """
    doc = tomlkit.document()
    doc["name"] = _bake_name(image)
    doc["developer_mode"] = False
    doc["admin_tools"] = False
    doc["environment"] = "prod"
    doc["use_uv"] = True
    if github_token:
        doc["github_token"] = github_token

    if apps:
        apps_aot = tomlkit.aot()
        for app in _frappe_first(apps):
            table = tomlkit.table()
            for key, value in app.model_dump(exclude_none=True).items():
                table[key] = value
            apps_aot.append(table)
        doc["apps"] = apps_aot

    if python_version or node_version:
        build_table = tomlkit.table()
        if python_version:
            build_table["python_version"] = python_version
        if node_version:
            build_table["node_version"] = node_version
        doc["build"] = build_table

    merged = merge_overlays(tomlkit.dumps(doc), config)

    handle = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)  # noqa: SIM115
    try:
        handle.write(merged)
        handle.close()
        return BenchConfig.import_from_toml(Path(handle.name))
    finally:
        Path(handle.name).unlink(missing_ok=True)


@example(
    "Bake an image from an existing bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Bake into a specific image repository",
    "{benchname} --app-image local/mybench",
    benchname="mybench",
)
@example(
    "Bake an exact image reference",
    "{benchname} --app-image ghcr.io/acme/mysite:v42 --push",
    benchname="mybench",
    detail="A reference that already carries a version is built verbatim; drop it to get a generated :<timestamp>-<sha> instead.",
)
@example(
    "Name the companion assets image too",
    "{benchname} --app-image ghcr.io/acme/mysite:v42 \\\n    --nginx-image ghcr.io/acme/mysite-assets:v42",
    benchname="mybench",
    detail="Omitted, the companion is <app repository>-nginx carrying the app image's tag. Either way the pair is recorded onto the app image.",
)
@example(
    "Pin the base image the build starts FROM",
    "{benchname} --base-image ghcr.io/acme/frappe-custom:v15",
    benchname="mybench",
    detail="--base-image is what the runtime Dockerfile builds FROM, while --app-image is what the bake produces.",
)
@example(
    "Bake exactly what is on disk right now",
    "{benchname} --source workspace",
    benchname="mybench",
)
@example(
    "Standalone bake, no bench involved",
    "--apps erpnext:version-16 --app-image ghcr.io/acme/mysite --push",
)
@example(
    "Standalone bake from a config file",
    "--config ci/build.toml",
    detail="The config supplies the image, [[apps]] and [build]; nothing else on disk is needed.",
)
def bake(
    ctx: typer.Context,
    benchname: Annotated[
        str | None,
        typer.Argument(
            metavar="BENCH",
            help="Bench to bake. Omit for a standalone bake driven by --apps/--config.",
            autocompletion=sites_autocompletion_callback,
        ),
    ] = None,
    app_image: Annotated[
        str | None,
        typer.Option(
            "--app-image",
            metavar="REPO[:TAG]",
            help="App image to build. A reference carrying a version (ghcr.io/acme/mysite:v42) is built as-is; a bare repository (ghcr.io/acme/mysite) gets a generated :<timestamp>-<sha> tag. Defaults to the bench's configured image.",
            show_default=False,
        ),
    ] = None,
    nginx_image: Annotated[
        str | None,
        typer.Option(
            "--nginx-image",
            metavar="REPO[:TAG]",
            help="Companion assets image to build beside the app image. Defaults to <app repository>-nginx carrying the app image's tag. Whichever is used is recorded onto the app image, so nothing downstream has to work it out from the name.",
            show_default=False,
        ),
    ] = None,
    base_image: Annotated[
        str | None,
        typer.Option(
            "--base-image",
            metavar="REPO[:TAG]",
            help="Image the runtime Dockerfile builds FROM. Defaults to \\[build].base_image, else fmx's published frappe image for this fmx version.",
            callback=_base_image_callback,
            show_default=False,
        ),
    ] = None,
    push: Annotated[
        bool | None,
        typer.Option(
            "--push/--no-push",
            help="Push the baked image to the registry after building. Defaults to \\[build].push, which is off unless set. A bake that does not push still loads the image into the local daemon.",
            show_default=False,
        ),
    ] = None,
    config: Annotated[
        list[str],
        typer.Option(
            "--config",
            metavar="PATH",
            help="TOML overlay, either a file path or inline TOML. With a bench it is merged into bench_config.toml and stays there; standalone it supplies the whole config. Repeatable; later --config wins.",
            show_default=False,
        ),
    ] = [],
    apps: Annotated[
        list[str],
        typer.Option(
            "--apps",
            "-a",
            metavar="APP:REF...",
            help="Standalone bake only: apps to bake, e.g. erpnext:version-16. Repeatable.",
            callback=apps_list_validation_callback,
            show_default=False,
        ),
    ] = [],
    python_version: Annotated[
        str | None,
        typer.Option(
            "--python",
            metavar="PYVER",
            help="Standalone bake only: Python version to bake.",
            show_default=False,
        ),
    ] = None,
    node_version: Annotated[
        str | None,
        typer.Option(
            "--node",
            metavar="NODEVER",
            help="Standalone bake only: Node version to bake.",
            show_default=False,
        ),
    ] = None,
    github_token: Annotated[
        str | None,
        typer.Option(
            "--github-token",
            "-t",
            help="Standalone bake only: GitHub token for private app repos (or use GITHUB_TOKEN env var).",
            envvar="GITHUB_TOKEN",
            show_default=False,
        ),
    ] = None,
    source: Annotated[
        Literal["provision", "workspace"] | None,
        typer.Option(
            "--source",
            help="Where app code comes from: 'provision' (default) clones and installs fresh, 'workspace' snapshots the bench's current on-disk workspace (bench mode only).",
            show_default=False,
        ),
    ] = None,
    include: Annotated[
        list[str],
        typer.Option(
            "--include",
            metavar="SRC[:DEST]",
            help="Host path to copy into the image; dest defaults to the src basename. Overwrites whatever the app source put there. Repeatable.",
            show_default=False,
        ),
    ] = [],
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Build a bench's apps (or --apps/--config) into an app image for fmx switch or fmx create --runtime image

    Baking only builds. The image is always loaded into the local daemon and pushed when asked, but an image-runtime bench keeps serving its current tag until fmx switch deploys the new one. A mount bench cannot switch to a bake at all, since runtime is fixed at create time, so its image is for seeding a new bench with fmx create --runtime image. Each bake also builds the matching <repo>-nginx:<tag> assets image, and a push sends both.

    Two modes:

    - With a bench name: bakes that bench's apps.
    - With --apps or --config and no bench name: builds with no bench, compose project or site.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    apps_config = cast("list[AppConfig]", apps)

    if benchname is None and not (apps_config or config):
        # Falling through to sitename_callback here would open the interactive bench picker and
        # bake whatever bench it lands on, instead of refusing a usage error.
        output.display_error("Standalone bake needs apps: pass --apps or a --config providing \\[\\[apps]].")
        raise typer.Exit(2)

    standalone = benchname is None
    # B125: resolved BEFORE the lock, and the lock is keyed on the resolved name -- the raw
    # argument may be a legacy short name (`shop`) that resolves to `shop.localhost`, and every
    # other bench-mutating command locks the resolved name too (sitename_callback runs in their
    # typer argument callback; bake's benchname has none, since `None` must raise a usage error
    # here instead of falling through to sitename_callback's interactive picker).
    resolved_name = None if standalone else sitename_callback(ctx, benchname)

    with bench_lock_scope(resolved_name, shared=True, operation="bake", ctx=ctx):
        if standalone:
            try:
                bench_config = _build_standalone_config(
                    apps_config, app_image, python_version, node_version, github_token, config
                )
            except ConfigOverlayError as e:
                output.display_error(str(e))
                raise typer.Exit(e.exit_code) from e
            if not bench_config.apps_list:
                output.display_error("Standalone bake needs apps: pass --apps or a --config providing \\[\\[apps]].")
                raise typer.Exit(2)
        else:
            if apps_config or python_version or node_version:
                output.display_error("--apps/--python/--node are only for standalone bake (omit the bench name).")
                raise typer.Exit(2)
            bench_config_path = CLI_BENCHES_DIRECTORY / resolved_name / CLI_BENCH_CONFIG_FILE_NAME
            if not bench_config_path.exists():
                output.display_error(f"Bench '{resolved_name}' not found ({bench_config_path} missing).")
                raise typer.Exit(2)
            # Image benches carry their apps inside the image and mount no editable workspace, so there
            # is nothing on disk to bake FROM. Refuse before any --config overlay is persisted.
            pre = BenchConfig.import_from_toml(bench_config_path)
            if pre.runtime == BenchRuntime.image:
                output.display_error(_image_bench_bake_refusal(resolved_name, pre))
                raise typer.Exit(1)
            # The mirror case, and a warning rather than a refusal: `fm switch` takes only an image
            # bench, so a mount bench can never deploy its own bake -- but the image is still a valid
            # seed for a NEW bench, which is a real workflow. Said BEFORE the build because that is
            # the only point at which the minutes can still be saved; the tag does not exist yet, so
            # the paste-able command is printed again at the end.
            if pre.runtime != BenchRuntime.image:
                output.warning(_mount_bench_bake_notice(resolved_name))
            try:
                apply_config_overlays(bench_config_path, config)
            except ConfigOverlayError as e:
                output.display_error(str(e))
                raise typer.Exit(e.exit_code) from e
            bench_config = BenchConfig.import_from_toml(bench_config_path)

        # A digest is a hash of content that does not exist until the image is built, so it can name
        # an image to RUN but never one to produce. The inverse of everywhere else, where a digest is
        # the preferred way to name an image.
        for flag, value in (("--app-image", app_image), ("--nginx-image", nginx_image)):
            if value and ImageRef.parse(value).is_digest_pinned:
                output.display_error(
                    f"{flag} {value} is a digest reference, which names content that already exists. A "
                    f"bake produces the image, so its output is named with a repository or a "
                    f"repository and a tag.",
                )
                raise typer.Exit(2)

        explicit_tag: str | None = None
        if app_image:
            if has_explicit_tag(app_image):
                explicit_tag = app_image
            else:
                bench_config.image = app_image

        if nginx_image and not has_explicit_tag(nginx_image):
            output.display_error(
                f"--nginx-image {nginx_image} is a repository, not an image reference: it names no "
                f"version. The companion is built under exactly what is passed, so name the version too "
                f"(e.g. {nginx_image}:v42), or omit the flag to take the app image's tag.",
            )
            raise typer.Exit(2)

        if base_image:
            if bench_config.build is None:
                bench_config.build = BuildConfig()
            bench_config.build.base_image = base_image

        if source is not None:
            if bench_config.build is None:
                bench_config.build = BuildConfig()
            bench_config.build.source = source

        if standalone and bench_config.build and bench_config.build.source == "workspace":
            output.display_error(
                "--source workspace requires a bench (it snapshots the bench's workspace); omit it for standalone bake.",
            )
            raise typer.Exit(2)

        if include:
            if bench_config.build is None:
                bench_config.build = BuildConfig()
            bench_config.build.include = [*bench_config.build.include, *include]

        try:
            bake_manager = BakeManager(bench_config, output_handler=output)
            # BakeManager names each stage as it goes, but no spinner was ever opened for those
            # heads to render into, so a build that runs for minutes drew nothing on a terminal.
            with spinner(output, f"Baking {benchname}" if benchname else "Baking image"):
                built_tag = bake_manager.bake(tag=explicit_tag, push=push, nginx_tag=nginx_image)
        except BakeError as e:
            output.display_error(str(e))
            raise typer.Exit(1) from e

        output.effect(f"Baked image: {built_tag}", emoji_code=":package:")

        # Repeated from the pre-build warning ON PURPOSE: that one could not name the tag, because it
        # did not exist yet, and a constraint stated four minutes ago has scrolled off the screen by
        # the time the operator needs the command.
        if not standalone and bench_config.runtime != BenchRuntime.image:
            output.print(_mount_bench_bake_next_step(resolved_name), emoji_code=":information:")
            blocks.hint(output, f"fmx create NAME --runtime image --app-image {built_tag}", because="runs it as a new bench")

        if output.wants_structured_data:
            output.print_data(_bake_result(built_tag, bake_manager, standalone=standalone))


# A bare `fmx bake` has no required argument to name, so FMCommand reads this instead of
# printing a help page with no error line in it; see commands/gating.py.
bake._fm_missing_input = (
    "fmx bake needs a bench to build, or --apps/--config for a standalone build. "
    "Try 'fmx bake mybench' or 'fmx bake --apps erpnext:version-15'."
)
