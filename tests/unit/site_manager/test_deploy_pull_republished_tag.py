"""A republished tag keeps its name, so a switch onto it fetches nothing without being told to.

CI rebuilding `:prod` over itself leaves the host holding the old bytes under the exact name the
switch asks for, so the presence check passes and the deploy swaps the running image for itself
and reports success. `--pull` is the way to say "fetch it anyway". It is opt-in on purpose: a
deploy, and above all a rollback, must still work on a host with no network.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.modules.transport import TransportError, fetch_image, fetch_one

PRESENT = "ghcr.io/acme/shop:prod"
COMPANION = "ghcr.io/acme/shop-nginx:prod"


@pytest.fixture
def docker():
    client = MagicMock()
    client.image_exists.return_value = True
    return client


def test_a_tag_already_on_the_host_is_not_fetched(docker):
    fetch_one(docker, PRESENT)

    docker.pull.assert_not_called()


def test_force_fetches_a_tag_that_is_already_here(docker):
    fetch_one(docker, PRESENT, force=True)

    docker.pull.assert_called_once_with(PRESENT, stream=False)


def test_force_covers_the_companion_too(docker):
    """The nginx partner is rebuilt alongside the app image and republished under its own moving
    tag, so fetching only half would deploy a new app behind an old front."""
    fetch_image(docker, PRESENT, COMPANION, force=True)

    assert [call.args[0] for call in docker.pull.call_args_list] == [PRESENT, COMPANION]


def test_a_forced_fetch_that_fails_is_diagnosed_not_raw(docker):
    """The fetch runs before the pipeline touches anything, and its failure must carry fmx's own
    reading of the cause rather than docker's text."""
    from frappe_manager.docker import DockerException

    docker.pull.side_effect = DockerException(["docker", "pull", PRESENT], MagicMock(stderr=["denied"]))

    with pytest.raises(TransportError):
        fetch_one(docker, PRESENT, force=True)
