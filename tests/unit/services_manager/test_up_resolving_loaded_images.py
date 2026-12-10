"""`ServicesManager._up_resolving_loaded_images`: mirrors
`migrate_1_0_0._up_resolving_loaded_images` -- both substitute a digest-pinned image's paired
tag into the compose file for the duration of one `up`, but ONLY when that tag is genuinely a
`docker load` result (no RepoDigests at all). A tag that instead carries RepoDigests
disagreeing with the pin is a STALE pull the registry has since moved past, and must be pulled,
never substituted -- substituting it would start the container on older bytes with no error at
all (CI run 47773736130, case M18).
"""

from unittest import mock

import pytest

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.services_manager.services import ServicesManager

MARIADB_PIN = "mariadb:11.8@sha256:" + "a" * 64
MARIADB_TAG = "mariadb:11.8"


def _mariadb_info(image: str = MARIADB_PIN) -> dict:
    return {"name": "mariadb", "tag": "11.8", "digest": "sha256:" + "a" * 64, "image": image}


@pytest.fixture
def manager(tmp_path):
    m = ServicesManager(path=tmp_path / "services", output_handler=mock.MagicMock())
    m.compose_file_manager = mock.MagicMock()
    m.docker_client = mock.MagicMock()
    return m


def _declare(manager, images: dict[str, dict], *, disabled: set[str] = frozenset()):
    cfm = manager.compose_file_manager
    cfm.get_all_images.return_value = images
    cfm.is_service_profile_disabled.side_effect = lambda name: name in disabled
    return cfm


def test_a_loaded_image_is_pointed_at_its_paired_tag_then_restored(manager):
    """The air-gapped case this exists for: `docker load` kept the tag, not the digest, and
    dropped RepoDigests entirely."""
    info = _mariadb_info()
    cfm = _declare(manager, {"global-db": info})
    manager.docker_client.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    manager.docker_client.image_repo_digests.return_value = []

    calls: list[str] = []
    cfm.set_all_images.side_effect = lambda images: calls.append(("substitute", images))
    manager.docker_client.compose.up.side_effect = lambda **_: calls.append(("up", None))

    manager._up_resolving_loaded_images(services=["global-db"])

    manager.docker_client.compose.pull.assert_not_called()
    assert [c[0] for c in calls] == ["substitute", "up", "substitute"]
    assert calls[0][1] == {"global-db": {"name": "mariadb", "tag": "11.8"}}
    # Restored to the full pin after `up` -- the LAST `set_all_images` call, not the swap.
    restore_call = cfm.set_all_images.call_args_list[-1].args[0]
    assert restore_call == {"global-db": info}


def test_a_stale_paired_tag_is_pulled_not_substituted(manager):
    """M18: the paired tag resolves, but it is an OLDER pull the pin has since moved past, not
    a load -- its RepoDigests say so. It must be pulled, and the compose file must never be
    rewritten to point at it."""
    info = _mariadb_info()
    cfm = _declare(manager, {"global-db": info})
    manager.docker_client.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    manager.docker_client.image_repo_digests.return_value = ["sha256:" + "c" * 64]

    manager._up_resolving_loaded_images(services=["global-db"])

    manager.docker_client.compose.pull.assert_called_once_with(services=["global-db"], stream=False)
    cfm.set_all_images.assert_not_called()
    manager.docker_client.compose.up.assert_called_once_with(services=["global-db"], pull="never")


def test_a_genuinely_missing_image_is_pulled_explicitly_then_upped(manager):
    """An image resolvable by neither the pin nor its tag is truly absent and must still be
    fetched."""
    info = _mariadb_info()
    cfm = _declare(manager, {"global-db": info})
    manager.docker_client.image_exists.return_value = False

    manager._up_resolving_loaded_images(services=["global-db"])

    manager.docker_client.compose.pull.assert_called_once_with(services=["global-db"], stream=False)
    cfm.set_all_images.assert_not_called()
    manager.docker_client.compose.up.assert_called_once_with(services=["global-db"], pull="never")


def test_a_digest_present_directly_is_started_untouched(manager):
    """The ordinary (pulled, or already-resolved) case: nothing is rewritten, nothing is
    pulled."""
    cfm = _declare(manager, {"global-db": _mariadb_info()})
    manager.docker_client.image_exists.return_value = True

    manager._up_resolving_loaded_images(services=["global-db"], detach=True)

    manager.docker_client.compose.pull.assert_not_called()
    cfm.set_all_images.assert_not_called()
    manager.docker_client.compose.up.assert_called_once_with(services=["global-db"], pull="never", detach=True)


def test_the_pin_is_restored_even_when_up_raises(manager):
    """A failed `up` must not leave the compose file pointed at the mutable tag."""
    info = _mariadb_info()
    cfm = _declare(manager, {"global-db": info})
    manager.docker_client.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    manager.docker_client.image_repo_digests.return_value = []
    failure = DockerException(
        ["docker", "compose", "up"], SubprocessOutput(stdout=[], stderr=["boom"], combined=[], exit_code=1)
    )
    manager.docker_client.compose.up.side_effect = failure

    with pytest.raises(DockerException):
        manager._up_resolving_loaded_images(services=["global-db"])

    restore_call = cfm.set_all_images.call_args_list[-1].args[0]
    assert restore_call == {"global-db": info}
