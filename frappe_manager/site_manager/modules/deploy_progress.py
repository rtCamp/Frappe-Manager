"""A parked bench's unfinished-switch warning, shared by `fmx start` and `fmx restart`.

Neither command repairs or refuses a parked bench (that is `fmx switch`'s job: finish, go back,
or `--dismiss`); they print this one line and proceed. `deployments` is read with `getattr`
defaults throughout so this module works whether or not `InProgressDeploy`/`in_progress` exist on
the loaded config yet.
"""

from __future__ import annotations

from typing import Any


def unfinished_switch_warning(bench_name: str, deployments: Any) -> str | None:
    """The one-line warning for a parked bench, or None when nothing is in progress."""
    in_progress = getattr(deployments, "in_progress", None) if deployments is not None else None
    if in_progress is None:
        return None
    app_image = in_progress.app_image
    return (
        f"A switch to {app_image} did not finish. Run 'fmx switch {bench_name} {app_image}' to finish it, "
        f"or 'fmx switch {bench_name} --previous --restore-db' to go back."
    )
