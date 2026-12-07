"""Neighbour-bench image protection, shared by `fmx delete --delete-baked-images` and
`fmx prune --only releases` (B106): a bench's own current/previous/apps_from/base_image is
not the whole answer to "is this image still needed" -- another bench on the same host can
run it, have been seeded from it, or build on it as its pinned base, with no record of that
on the image or the bench being asked about.
"""

from pathlib import Path

import tomlkit

from frappe_manager.output_manager import get_global_output_handler


def neighbour_in_use_images(this_bench_name: str, benches_dir: Path) -> set[str] | None:
    """Images every bench OTHER than ``this_bench_name`` still needs: its deployed
    current/previous app_image + nginx_image, its apps_from seed, its pinned base_image.

    None signals a neighbour's config could not be parsed -- the caller must then protect
    EVERYTHING rather than guess which of its own candidate images was safe. An unreadable
    neighbour must never shrink what counts as in use; that is the direction that matters.

    Other benches are read raw (tomlkit on the file) rather than through BenchConfig: one
    unparseable neighbour must not take a delete or prune down, and must not look silently
    empty to the caller either. A ``benches_dir`` that does not exist at all is read as "no
    other benches", not as an error: that is the state of a fresh host, and a prune reached
    through a test double whose bench root has no siblings directory must not crash on it.
    """
    in_use: set[str] = set()
    if not benches_dir.is_dir():
        return in_use
    for other in sorted(benches_dir.iterdir()):
        config = other / "bench_config.toml"
        if other.name == this_bench_name or not config.is_file():
            continue
        try:
            parsed = tomlkit.parse(config.read_text())
        except Exception as e:
            get_global_output_handler().warning(f"Could not read {other.name}'s config, so no image is removed: {e}")
            return None
        deployed = parsed.get("deployments") or {}
        for key in ("current", "previous"):
            entry = deployed.get(key) or {}
            for image in (entry.get("app_image"), entry.get("nginx_image")):
                if image:
                    in_use.add(str(image))
        # `[deploy_state]` is `[deployments]`'s pre-1.0.0 shape (flat `current_image`/
        # `previous_image`, reshaped into records only by `fmx migrate`'s
        # `_reshape_deploy_state_to_deployments`). An unmigrated or rolled-back sibling still
        # carries only this table, so `deployed` alone sees no current/previous for it and
        # protects none of its images -- if that sibling is stopped, the image it needs to
        # start again gets removed here as "unused".
        legacy_state = parsed.get("deploy_state") or {}
        for key in ("current_image", "previous_image"):
            if legacy_state.get(key):
                in_use.add(str(legacy_state[key]))
        for key in ("apps_from", "base_image"):
            if parsed.get(key):
                in_use.add(str(parsed[key]))
    return in_use
