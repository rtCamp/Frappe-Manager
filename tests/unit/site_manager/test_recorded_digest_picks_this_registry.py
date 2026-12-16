"""The digest a deploy records must belong to the repository it deployed.

An image pushed to two registries carries one RepoDigests entry per registry, and their manifests
can digest differently. Taking the first entry and stapling it onto the deployed repository's name
produces a reference that resolves nowhere, so `fmx switch --previous` refuses mid-incident while
the right bytes are sitting on the host. It fails safe, never onto wrong bytes, but it breaks the
ladder exactly when it is needed.
"""

from unittest.mock import MagicMock

from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator

DEPLOYED = "ghcr.io/acme/shop:prod"
OURS = "sha256:" + "ab" * 32
THEIRS = "sha256:" + "cd" * 32


def _orchestrator(entries: list[str]) -> DeployOrchestrator:
    orchestrator = DeployOrchestrator.__new__(DeployOrchestrator)
    orchestrator.docker = MagicMock()
    orchestrator.docker.image_repo_digests.return_value = entries
    return orchestrator


def test_the_other_registrys_digest_is_not_recorded_as_ours():
    orchestrator = _orchestrator([f"registry.internal/acme/shop@{THEIRS}", f"ghcr.io/acme/shop@{OURS}"])

    assert orchestrator._image_digest(DEPLOYED) == f"ghcr.io/acme/shop@{OURS}"


def test_an_image_with_no_entry_for_this_repository_records_nothing():
    """Better than pinning a digest for bytes this repository never attested: no digest means the
    rollback uses the tag, exactly as it did before digests were recorded."""
    orchestrator = _orchestrator([f"registry.internal/acme/shop@{THEIRS}"])

    assert orchestrator._image_digest(DEPLOYED) is None


def test_a_never_pushed_build_records_nothing():
    orchestrator = _orchestrator([])

    assert orchestrator._image_digest(DEPLOYED) is None
