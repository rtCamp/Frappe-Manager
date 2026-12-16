from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.output_manager import blocks, get_global_output_handler, spinner
from frappe_manager.utils.site import check_docker_images, pull_docker_images


@example(
    "Pull the images fmx's stack runs on",
    "",
    detail="Pulls the tags this installed fmx version pins. A running container keeps the image it started with, so nothing in flight changes until it is recreated: 'fmx restart mybench --recreate'.",
)
@example(
    "Ask whether this host is behind, and pull nothing",
    "--check",
    detail="fmx republishes a release's tags when their base picks up fixes, and a pull is skipped while the tag is already on disk, so this is how a host learns an image moved under it.",
)
def update_images(
    ctx: typer.Context,
    check: Annotated[bool, typer.Option("--check", help="Report which images have moved in the registry and pull nothing.")] = False,
):
    """Pull the docker images fmx's stack runs on

    Replaces your local fmx images with the published ones, including any you built or loaded yourself.

    Running containers keep the image they started with until they are recreated.

    Which tags get pulled is fixed by the installed fmx version, so a newer stack starts with fmx self upgrade.

    fmx republishes a release's image tags when their base picks up fixes, and a pull is skipped while the tag is already on disk, so --check is how a host learns it is behind.
    """
    output = get_global_output_handler()
    if check:
        from time import monotonic

        from frappe_manager.output_manager import railcard
        from frappe_manager.utils.site import describe_docker_images

        started = monotonic()
        with spinner(output, "Checking published images"):
            rows = describe_docker_images()
        took = monotonic() - started

        behind = [row for row in rows if row[1] in ("moved", "pinned", "absent")]
        unreachable = [row for row in rows if row[1] == "unreachable"]
        pinned = sum(1 for row in rows if row[3].startswith("pinned"))

        summary = f"{len(rows)} checked · {pinned} pinned · {len(behind)} behind"
        if unreachable:
            summary += f" · {len(unreachable)} unreachable"
        card = railcard.Card("images", f"{summary}  {took:.1f}s", not behind)
        for reference, kind, digest, detail in rows:
            # The digest is what makes a line checkable: "behind" without one cannot be told from
            # a stale local copy the operator already knows about. The reference drops its own
            # `@sha256:...`, which is that same digest again and wraps the card twice over.
            short = digest[7:14] if digest.startswith("sha256:") else digest[:7]
            label = {"ok": "ok", "moved": "behind", "pinned": "missing", "absent": "missing", "unreachable": "no answer"}[kind]
            name = reference.split("@")[0]
            card.fact(label, f"{name}  {short}" if short else name)
            output.info(f"{reference}: {detail}")
        output.print_data(card)

        if behind:
            blocks.hint(output, "fmx self update-images", because="pulls them")
        return
    with spinner(output, "Pulling latest Docker images"):
        pull_docker_images()
