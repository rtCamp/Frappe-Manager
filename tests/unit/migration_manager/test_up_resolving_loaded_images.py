"""`_up_resolving_loaded_images`: the one place every services-tier `compose up` in this
migration goes through, so a digest-pinned stock image (mariadb, postgres) that was `docker
load`ed rather than pulled can still start without a registry.

`compose up --pull missing` resolves a service's image the same way `docker image inspect`
does and `--pull never` refuses the container outright ("No such image") -- neither falls back
to the paired tag `docker load` leaves behind, confirmed empirically against a real daemon.
Genuinely missing images must still be pulled; a loaded-not-pulled one is pointed at its paired
tag only for the `up` call, then back at its pin immediately after, so nothing downstream
(`_engine_already_upgraded`'s exact string compare, drift detection) ever sees the swap.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import MigrationV100

MARIADB_PIN = "mariadb:11.8@sha256:" + "a" * 64
MARIADB_TAG = "mariadb:11.8"
POSTGRES_PIN = "postgres:18@sha256:" + "b" * 64


@pytest.fixture
def step():
    migration = MigrationV100.__new__(MigrationV100)  # bypass __init__: no executor needed here
    migration.services_manager = MagicMock()
    return migration


def _declare(step, images: dict[str, dict], *, disabled: set[str] = frozenset()):
    cfm = step.services_manager.compose_file_manager
    cfm.get_all_images.return_value = images
    cfm.is_service_profile_disabled.side_effect = lambda name: name in disabled
    return cfm


def _mariadb_info(image: str = MARIADB_PIN) -> dict:
    return {"name": "mariadb", "tag": "11.8", "digest": "sha256:" + "a" * 64, "image": image}


def _postgres_info() -> dict:
    return {"name": "postgres", "tag": "18", "digest": "sha256:" + "b" * 64, "image": POSTGRES_PIN}


def test_a_digest_present_directly_is_started_untouched(step):
    """The ordinary (pulled, or already-resolved) case: nothing is rewritten, nothing is
    pulled -- `pull="never"` alone is what makes this never contact a registry it does not
    need to."""
    cfm = _declare(step, {"global-db": _mariadb_info()})
    step.services_manager.docker.image_exists.return_value = True

    step._up_resolving_loaded_images(services=["global-db"], detach=True)

    step.services_manager.compose.pull.assert_not_called()
    cfm.set_all_images.assert_not_called()
    step.services_manager.compose.up.assert_called_once_with(services=["global-db"], pull="never", detach=True)


def test_a_loaded_image_is_pointed_at_its_paired_tag_then_restored(step):
    """The air-gapped case this exists for: `docker load` kept the tag, not the digest, and
    dropped RepoDigests entirely. The service is pointed at the tag for exactly the `up`
    call, and back at the pin once it returns -- never left on disk, or
    `_engine_already_upgraded`'s exact-string compare against the pin stops matching on every
    future run."""
    info = _mariadb_info()
    cfm = _declare(step, {"global-db": info})
    step.services_manager.docker.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    step.services_manager.docker.image_repo_digests.return_value = []

    calls: list[str] = []
    cfm.set_all_images.side_effect = lambda images: calls.append(("substitute", images))
    step.services_manager.compose.up.side_effect = lambda **_: calls.append(("up", None))

    step._up_resolving_loaded_images(services=["global-db"])

    step.services_manager.compose.pull.assert_not_called()
    assert [c[0] for c in calls] == ["substitute", "up", "substitute"]
    substituted = calls[0][1]
    assert substituted == {"global-db": {"name": "mariadb", "tag": "11.8"}}
    # Restored to the full pin after `up` -- the LAST `set_all_images` call, not the swap.
    restore_call = cfm.set_all_images.call_args_list[-1].args[0]
    assert restore_call == {"global-db": info}
    assert cfm.write_to_file.call_count == 2


def test_a_stale_paired_tag_is_pulled_not_substituted(step):
    """M18: the paired tag resolves, but it is an OLDER pull the pin has since moved past, not
    a load -- its RepoDigests say so. Substituting it here would start the container on those
    older bytes with no error at all, which is strictly worse than the plain-absent case this
    whole mechanism exists to avoid: it must be pulled instead, exactly like a genuinely
    missing image."""
    info = _mariadb_info()
    cfm = _declare(step, {"global-db": info})
    step.services_manager.docker.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    step.services_manager.docker.image_repo_digests.return_value = ["sha256:" + "c" * 64]

    step._up_resolving_loaded_images(services=["global-db"])

    step.services_manager.compose.pull.assert_called_once_with(services=["global-db"], stream=False)
    cfm.set_all_images.assert_not_called()
    step.services_manager.compose.up.assert_called_once_with(services=["global-db"], pull="never")


def test_the_pin_is_restored_even_when_up_raises(step):
    """A failed `up` must not leave the compose file pointed at the mutable tag: the next run
    (or any drift check in between) reads the file as declaring the pin, always."""
    info = _mariadb_info()
    cfm = _declare(step, {"global-db": info})
    step.services_manager.docker.image_exists.side_effect = lambda ref: ref == MARIADB_TAG
    step.services_manager.docker.image_repo_digests.return_value = []
    failure = DockerException(
        ["docker", "compose", "up"], SubprocessOutput(stdout=[], stderr=["boom"], combined=[], exit_code=1)
    )
    step.services_manager.compose.up.side_effect = failure

    with pytest.raises(DockerException):
        step._up_resolving_loaded_images(services=["global-db"])

    restore_call = cfm.set_all_images.call_args_list[-1].args[0]
    assert restore_call == {"global-db": info}


def test_a_genuinely_missing_image_is_pulled_explicitly_then_upped(step):
    """Do not weaken the online path: an image resolvable by neither the pin nor its tag is
    truly absent and must still be fetched -- exactly as every other site this defect family
    already fixed does."""
    info = _mariadb_info()
    cfm = _declare(step, {"global-db": info})
    step.services_manager.docker.image_exists.return_value = False

    step._up_resolving_loaded_images(services=["global-db"])

    step.services_manager.compose.pull.assert_called_once_with(services=["global-db"], stream=False)
    cfm.set_all_images.assert_not_called()
    step.services_manager.compose.up.assert_called_once_with(services=["global-db"], pull="never")


def test_a_disabled_profile_service_is_never_resolved_when_bringing_up_everything(step):
    """`services=[]` is compose's own "bring up everything whose profile is active" -- postgres
    stays in the `disabled` profile until a postgres site exists, and `up` never starts it
    either way, so resolving (or pulling) its image here would impose a registry dependency
    this call would never have needed."""
    _declare(
        step,
        {"global-db": _mariadb_info(), "postgres": _postgres_info()},
        disabled={"postgres"},
    )
    seen: list[str] = []
    step.services_manager.docker.image_exists.side_effect = lambda ref: (seen.append(ref), True)[1]

    step._up_resolving_loaded_images(services=[])

    assert POSTGRES_PIN not in seen
    step.services_manager.compose.pull.assert_not_called()
    step.services_manager.compose.up.assert_called_once_with(services=[], pull="never")


def test_an_explicit_services_list_is_not_profile_filtered(step):
    """A caller that names its OWN target service (the engine upgrade names `global-db`
    specifically) means exactly that service, whether or not some other declared service in
    the same file happens to be profile-disabled."""
    _declare(
        step,
        {"global-db": _mariadb_info()},
        disabled={"global-db"},  # would be filtered out of the services=[] catch-all
    )
    step.services_manager.docker.image_exists.return_value = True

    step._up_resolving_loaded_images(services=["global-db"], force_recreate=True)

    step.services_manager.compose.up.assert_called_once_with(
        services=["global-db"], pull="never", force_recreate=True
    )
