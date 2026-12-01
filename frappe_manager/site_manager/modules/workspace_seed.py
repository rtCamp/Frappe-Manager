"""Materialize an editable (mount) workspace from a baked app image.

The baked image carries the complete provisioned ``/workspace/frappe-bench``
(``apps/`` with .git, ``env/``, ``.uv/``, ``.fnm/``, built ``assets/``) installed
against the same container path a mount bench binds its workspace to, so
extracting those paths onto the host yields a working editable tree with no
clone / dependency install / asset build. This is ``fm bake`` in reverse; it
powers apps-from mount creates (``fm create NAME --apps-from REPO:TAG``).

Site data (``sites/<site>``, ``common_site_config.json``, ``apps.txt``,
``logs/``, ``config/``) is NEVER written: it is seeded by the normal create
flow.
"""

from pathlib import Path

from frappe_manager import CONTAINER_BENCH_DIR
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.utils.docker import fix_host_path_ownership

# (image source path, host destination path) pairs; usually identical. `assets` is the one
# exception: the image keeps built assets OUTSIDE `sites/` (so a mount bench's whole-`sites/`
# bind never masks them), but a mount bench still serves `sites/assets` from the host like it
# always has -- the seeded destination stays there even though the image source moved.
SEED_PATHS: tuple[tuple[str, str], ...] = (
    ("apps", "apps"),
    ("env", "env"),
    (".uv", ".uv"),
    (".fnm", ".fnm"),
    ("assets", "sites/assets"),
)


class WorkspaceSeedError(FrappeManagerException):
    """Workspace materialization from an image cannot proceed."""


def _image_arch(docker_client, image: str) -> str | None:
    """Architecture of a local image, or None when it cannot be determined."""
    from frappe_manager.utils.docker import run_command_with_exit_code

    try:
        out = run_command_with_exit_code(
            [*docker_client.docker_cmd, "image", "inspect", "--format", "{{.Architecture}}", image],
            stream=False,
        )
        return " ".join(out.stdout).strip() or None
    except Exception:
        return None


def _daemon_arch(docker_client) -> str | None:
    try:
        return ((docker_client.version() or {}).get("Server") or {}).get("Arch")
    except Exception:
        return None


def materialize_workspace_from_image(docker_client, image: str, frappe_bench_dir: Path, output=None) -> list[str]:
    """Extract every :data:`SEED_PATHS` image path into its host destination under
    ``frappe_bench_dir``.

    Existing non-empty destinations are left untouched (idempotent, and never
    clobbers a real workspace); an existing EMPTY directory counts as absent
    (mount create pre-makes skeleton dirs like ``apps/``) and is removed first
    so ``docker cp`` recreates it instead of nesting into it. Returns the list
    of host destination paths actually extracted. Ownership is normalized
    afterwards (``docker cp`` preserves in-image uids).
    """
    daemon_arch = _daemon_arch(docker_client)
    image_arch = _image_arch(docker_client, image)
    if daemon_arch and image_arch and daemon_arch != image_arch:
        raise WorkspaceSeedError(
            f"Image {image} is {image_arch} but the Docker daemon is {daemon_arch}: the extracted "
            "binaries (Python venv, Node) would not run. Use an image baked for this architecture.",
        )

    frappe_bench_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with docker_client.create_temp_container(image) as container:
        for source_rel, dest_rel in SEED_PATHS:
            dest = frappe_bench_dir / dest_rel
            if dest.exists():
                if not (dest.is_dir() and not any(dest.iterdir())):
                    continue
                dest.rmdir()  # empty skeleton dir -- cp must create it, not nest into it
            if output:
                output.change_head(f"Extracting {source_rel} from image")
            dest.parent.mkdir(parents=True, exist_ok=True)
            docker_client.cp(
                source=f"{CONTAINER_BENCH_DIR}/{source_rel}",
                destination=str(dest),
                source_container=container.name,
                stream=False,
            )
            extracted.append(dest_rel)
    if "apps" in extracted and output:
        app_dirs = [d for d in (frappe_bench_dir / "apps").iterdir() if d.is_dir()]
        if app_dirs and not any((d / ".git").exists() for d in app_dirs):
            output.warning(
                "Extracted apps carry no .git metadata (slim-baked image?): the bench works, "
                "but 'fmx bake' from this workspace cannot derive app specs.",
            )
    if extracted:
        fix_host_path_ownership(paths=[frappe_bench_dir / r for r in extracted], image=image, output=output)
    return extracted
