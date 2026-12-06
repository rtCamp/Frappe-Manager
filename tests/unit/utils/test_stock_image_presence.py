"""Regression contracts for the first-install prefetch's two defects (CI run 47676267818, case
M18): the gate (`stock_images_missing`/`missing_stock_images`) read a digest-pinned stock image
as absent right after a `docker load` -- which drops `RepoDigests` but keeps `RepoTags` -- and
the pull it then triggered (`pull_docker_images`) re-fetched EVERY stock image unconditionally,
including fm's own mutable-tag frappe/nginx pair, silently replacing a build that was already
correct with whatever the registry served at that moment.

No docker daemon, no network: `DockerClient` is mocked at its `frappe_manager.docker` import.
"""

from unittest.mock import MagicMock, patch

from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.site import (
    missing_stock_images,
    pull_docker_images,
    stock_image_present,
    stock_images_missing,
)

MARIADB_INFO = {
    "name": "mariadb",
    "tag": "11.8",
    "digest": "sha256:aaa",
    "image": "mariadb:11.8@sha256:aaa",
}
FRAPPE_INFO = {
    "name": "ghcr.io/rtcamp/frappe-manager-frappe",
    "tag": "v1.0.0.dev0",
    "digest": None,
    "image": "ghcr.io/rtcamp/frappe-manager-frappe:v1.0.0.dev0",
}


class TestStockImagePresent:
    def test_a_present_tag_is_present(self):
        """A mutable-tag reference needs no fallback: the daemon resolves it directly."""
        docker = MagicMock(name="docker_client")
        docker.image_exists.side_effect = lambda ref: ref == FRAPPE_INFO["image"]

        assert stock_image_present(docker, FRAPPE_INFO) is True

    def test_a_missing_tag_is_missing(self):
        docker = MagicMock(name="docker_client")
        docker.image_exists.return_value = False

        assert stock_image_present(docker, FRAPPE_INFO) is False

    def test_a_digest_ref_present_by_its_own_inspect_is_present(self):
        """The ordinary case: a normal `docker pull` keeps RepoDigests, so the direct inspect
        already succeeds and the tag fallback is never needed."""
        docker = MagicMock(name="docker_client")
        docker.image_exists.side_effect = lambda ref: ref == MARIADB_INFO["image"]

        assert stock_image_present(docker, MARIADB_INFO) is True
        docker.image_exists.assert_called_once_with(MARIADB_INFO["image"])

    def test_a_digest_ref_after_a_load_is_present_via_its_paired_tag(self):
        """`docker load` drops RepoDigests but keeps RepoTags: the full `repo:tag@digest`
        inspect fails even though the bytes are genuinely here, and the paired tag (the same
        evidence a normally-pulled host would have satisfied) must count as presence instead."""
        docker = MagicMock(name="docker_client")
        docker.image_exists.side_effect = lambda ref: ref == "mariadb:11.8"

        assert stock_image_present(docker, MARIADB_INFO) is True

    def test_a_digest_ref_truly_absent_has_no_fallback_to_save_it(self):
        docker = MagicMock(name="docker_client")
        docker.image_exists.return_value = False

        assert stock_image_present(docker, MARIADB_INFO) is False


def _missing_with(images, exists_for: set[str]):
    docker = MagicMock(name="docker_client")
    docker.image_exists.side_effect = lambda ref: ref in exists_for
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
    ):
        return missing_stock_images()


def _stock_images_missing_with(images, exists_for: set[str]) -> bool:
    docker = MagicMock(name="docker_client")
    docker.image_exists.side_effect = lambda ref: ref in exists_for
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
    ):
        return stock_images_missing()


class TestMissingStockImages:
    def test_present_tag_is_not_reported_missing(self):
        """Acceptance case 1: a present tag is not re-pulled."""
        images = {"frappe": FRAPPE_INFO}

        assert _missing_with(images, exists_for={FRAPPE_INFO["image"]}) == []
        assert _stock_images_missing_with(images, exists_for={FRAPPE_INFO["image"]}) is False

    def test_genuinely_missing_image_is_still_reported(self):
        """Acceptance case 2: a genuinely missing image is still pulled."""
        images = {"frappe": FRAPPE_INFO}

        assert _missing_with(images, exists_for=set()) == [FRAPPE_INFO["image"]]

    def test_digest_pinned_present_via_tag_does_not_trigger_the_prefetch(self):
        """Acceptance case 3: a digest-pinned ref whose content is present (RepoDigests absent,
        as after `docker load`) must not arm the whole-stack prefetch."""
        images = {"mariadb": MARIADB_INFO, "frappe": FRAPPE_INFO}

        missing = _missing_with(images, exists_for={"mariadb:11.8", FRAPPE_INFO["image"]})

        assert missing == []

    def test_one_missing_image_among_present_ones_is_the_only_one_reported(self):
        images = {"mariadb": MARIADB_INFO, "frappe": FRAPPE_INFO}

        missing = _missing_with(images, exists_for={"mariadb:11.8"})

        assert missing == [FRAPPE_INFO["image"]]


class TestPullDockerImagesIsScopedByCaller:
    def test_an_explicit_images_list_pulls_only_those_not_the_whole_stock_stack(self):
        """The prefetch gate passes only what `missing_stock_images` named; `pull_docker_images`
        must not go fetch the rest of the stack behind its back."""
        docker = MagicMock(name="docker_client")
        attempted: list[str] = []
        docker.pull.side_effect = lambda container_name, **_k: attempted.append(container_name) or iter([])
        handler = get_global_output_handler()

        with (
            patch("frappe_manager.docker.DockerClient", return_value=docker),
            patch(
                "frappe_manager.utils.site.get_all_docker_images",
                return_value={
                    "a": {"name": "a", "tag": "1", "image": "a:1"},
                    "b": {"name": "b", "tag": "1", "image": "b:1"},
                },
            ),
            patch.object(handler, "live_lines"),
            patch.object(handler, "change_head"),
            patch.object(handler, "info"),
        ):
            result = pull_docker_images(images=["a:1"])

        assert attempted == ["a:1"]
        assert result is True

    def test_omitting_images_still_pulls_the_whole_stock_stack(self):
        """`fmx self update-images` relies on exactly this default: it must keep re-pulling (and
        re-pointing) every mutable tag, missing or not -- that is the operator's explicit ask."""
        docker = MagicMock(name="docker_client")
        attempted: list[str] = []
        docker.pull.side_effect = lambda container_name, **_k: attempted.append(container_name) or iter([])
        handler = get_global_output_handler()

        with (
            patch("frappe_manager.docker.DockerClient", return_value=docker),
            patch(
                "frappe_manager.utils.site.get_all_docker_images",
                return_value={
                    "a": {"name": "a", "tag": "1", "image": "a:1"},
                    "b": {"name": "b", "tag": "1", "image": "b:1"},
                },
            ),
            patch.object(handler, "live_lines"),
            patch.object(handler, "change_head"),
            patch.object(handler, "info"),
        ):
            result = pull_docker_images()

        assert attempted == ["a:1", "b:1"]
        assert result is True
