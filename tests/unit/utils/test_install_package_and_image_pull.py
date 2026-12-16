"""Regression contracts for the two helpers `fm self upgrade` and `fm self update-images` stand on.

* `install_package` must use the installer this fm was actually installed with. fm's own
  installer (scripts/install.sh) uses `uv tool install`, and a uv tool venv is not pip-seeded, so
  `python -m pip install` cannot work there -- it exits non-zero and the update path fails
  end to end with a generic error.
* `pull_docker_images` must attempt every image and report the aggregate. `OutputHandler.error()`
  always re-raises, so using it inside the loop aborted on the first failure and made both the
  `no_error` return value and its callers' cleanup unreachable.

No docker daemon, no network and no real installer is invoked: both seams are mocked.
"""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.utils.helpers import build_install_package_command, install_package
from frappe_manager.utils.site import pull_docker_images

HELPERS = "frappe_manager.utils.helpers"
UV_TOOL_PYTHON = "/Users/x/.local/share/uv/tools/frappe-manager/bin/python"


def find_spec_without_pip(name, *args, **kwargs):
    if name == "pip":
        return None
    return MagicMock(name=f"spec:{name}")


# =========================================================================== #
# install_package
# =========================================================================== #


def test_an_interpreter_without_pip_installs_through_uv_tool():
    """D59: `python -m pip install` cannot run in a uv tool venv, so the documented upgrade path
    (`fm self upgrade`) could never install anything on a standard installation."""
    with (
        patch(f"{HELPERS}.importlib.util.find_spec", side_effect=find_spec_without_pip),
        patch(f"{HELPERS}.shutil.which", return_value="/opt/homebrew/bin/uv"),
    ):
        argv = build_install_package_command("frappe-manager", "0.19.3")

    assert argv == ["/opt/homebrew/bin/uv", "tool", "install", "--force", "frappe-manager==0.19.3"]


def test_an_interpreter_inside_a_uv_tools_tree_installs_through_uv_tool():
    """The uv tool venv is the installer's own layout; detect it by path too, so fm never
    reinstalls itself into a venv uv does not track."""
    with (
        patch(f"{HELPERS}.sys.executable", UV_TOOL_PYTHON),
        patch(f"{HELPERS}.shutil.which", return_value="/opt/homebrew/bin/uv"),
    ):
        argv = build_install_package_command("frappe-manager", "0.19.3")

    assert argv[:4] == ["/opt/homebrew/bin/uv", "tool", "install", "--force"]


def test_uv_tool_dir_from_the_environment_is_honoured(monkeypatch, tmp_path):
    monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path))
    with (
        patch(f"{HELPERS}.sys.executable", str(tmp_path / "frappe-manager" / "bin" / "python")),
        patch(f"{HELPERS}.shutil.which", return_value="/opt/homebrew/bin/uv"),
    ):
        argv = build_install_package_command("frappe-manager", "0.19.3")

    assert argv[1:3] == ["tool", "install"]


def test_a_pip_seeded_interpreter_still_uses_pip():
    """A pip install (`pipx`, a plain venv) must keep working exactly as before."""
    with (
        patch(f"{HELPERS}.importlib.util.find_spec", return_value=MagicMock()),
        patch(f"{HELPERS}.shutil.which", return_value=None),
    ):
        argv = build_install_package_command("frappe-manager", "0.19.3")

    assert argv == [sys.executable, "-m", "pip", "install", "frappe-manager==0.19.3"]


def test_neither_installer_available_names_the_manual_command():
    with (
        patch(f"{HELPERS}.importlib.util.find_spec", side_effect=find_spec_without_pip),
        patch(f"{HELPERS}.shutil.which", return_value=None),
        pytest.raises(FrappeManagerException) as excinfo,
    ):
        build_install_package_command("frappe-manager", "0.19.3")

    assert "uv tool install --force frappe-manager==0.19.3" in str(excinfo.value)


def test_install_package_runs_the_resolved_command():
    handler = get_global_output_handler()
    with (
        patch(f"{HELPERS}.build_install_package_command", return_value=["uv", "tool", "install"]) as build,
        patch(f"{HELPERS}.run_command_with_exit_code", return_value=iter([])) as run,
        patch.object(handler, "live_lines"),
    ):
        install_package("frappe-manager", "0.19.3")

    build.assert_called_once_with("frappe-manager", "0.19.3")
    assert run.call_args.args[0] == ["uv", "tool", "install"]


# =========================================================================== #
# pull_docker_images
# =========================================================================== #


def test_every_image_is_attempted_even_after_a_failure():
    """D61: `output.error()` always re-raises, so the loop aborted on the first image -- a single
    rate-limited pull skipped every remaining image and made `return no_error` unreachable."""
    attempted: list[str] = []

    def pull(container_name, stream):
        attempted.append(container_name)
        if container_name == "Aimg:1":
            raise DockerException(
                ["docker", "pull", container_name],
                SubprocessOutput(stdout=[], stderr=["toomanyrequests"], combined=[], exit_code=1),
            )
        return iter([])

    docker = MagicMock(name="docker_client")
    docker.pull.side_effect = pull
    handler = get_global_output_handler()

    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch(
            "frappe_manager.utils.site.get_all_docker_images",
            return_value={
                "a": {"name": "Aimg", "tag": "1", "image": "Aimg:1"},
                "b": {"name": "Bimg", "tag": "2", "image": "Bimg:2"},
            },
        ),
        patch.object(handler, "live_lines"),
        patch.object(handler, "change_head"),
        patch.object(handler, "info") as printed,
        patch.object(handler, "display_error") as errored,
    ):
        result = pull_docker_images()

    assert attempted == ["Aimg:1", "Bimg:2"]
    assert result is False
    # The failed image must not also be announced as pulled.
    reported = SimpleNamespace(
        pulled="\n".join(c.args[0] for c in printed.call_args_list),
        failed="\n".join(c.args[0] for c in errored.call_args_list),
    )
    assert "Bimg:2" in reported.pulled
    assert "Aimg:1" not in reported.pulled
    assert "Aimg:1" in reported.failed
    assert "rate-limiting" in reported.failed


def test_one_cause_failing_every_image_is_reported_once():
    """A broken credential helper or an unreachable registry refuses all ten of a first install's
    pulls identically. Ten copies of the same paragraph bury the one line that fixes it, so the
    images are listed and their shared diagnosis printed once."""

    def pull(container_name, stream):
        raise DockerException(
            ["docker", "pull", container_name],
            SubprocessOutput(
                stdout=[],
                stderr=['error getting credentials - err: exec: "docker-credential-desktop": not found'],
                combined=[],
                exit_code=1,
            ),
        )

    docker = MagicMock(name="docker_client")
    docker.pull.side_effect = pull
    handler = get_global_output_handler()

    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch(
            "frappe_manager.utils.site.get_all_docker_images",
            return_value={
                "a": {"name": "Aimg", "tag": "1", "image": "Aimg:1"},
                "b": {"name": "Bimg", "tag": "2", "image": "Bimg:2"},
                "c": {"name": "Cimg", "tag": "3", "image": "Cimg:3"},
            },
        ),
        patch.object(handler, "live_lines"),
        patch.object(handler, "change_head"),
        patch.object(handler, "print"),
        patch.object(handler, "display_error") as errored,
    ):
        assert pull_docker_images() is False

    lines = [c.args[0] for c in errored.call_args_list]
    assert sum("credsStore" in line for line in lines) == 1
    assert [line for line in lines if "Aimg:1" in line and "Bimg:2" in line and "Cimg:3" in line]


def test_two_registries_failing_differently_each_get_their_own_diagnosis():
    """Grouping must not merge causes: a first install pulls from ghcr.io AND Docker Hub, and a
    stale login for one says nothing about the other."""

    def pull(container_name, stream):
        stderr = ["error from registry: denied"] if container_name.startswith("ghcr.io") else ["toomanyrequests"]
        raise DockerException(
            ["docker", "pull", container_name],
            SubprocessOutput(stdout=[], stderr=stderr, combined=[], exit_code=1),
        )

    docker = MagicMock(name="docker_client")
    docker.pull.side_effect = pull
    handler = get_global_output_handler()

    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch(
            "frappe_manager.utils.site.get_all_docker_images",
            return_value={
                "a": {"name": "ghcr.io/rtcamp/frappe-manager-frappe", "tag": "v1", "image": "ghcr.io/rtcamp/frappe-manager-frappe:v1"},
                "b": {"name": "redis", "tag": "8-alpine", "image": "redis:8-alpine"},
            },
        ),
        patch.object(handler, "live_lines"),
        patch.object(handler, "change_head"),
        patch.object(handler, "print"),
        patch.object(handler, "display_error") as errored,
    ):
        assert pull_docker_images() is False

    text = "\n".join(c.args[0] for c in errored.call_args_list)
    assert "ghcr.io" in text
    assert "rate-limiting" in text


def test_all_images_pulled_reports_success():
    docker = MagicMock(name="docker_client")
    docker.pull.return_value = iter([])
    handler = get_global_output_handler()

    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch(
            "frappe_manager.utils.site.get_all_docker_images",
            return_value={"a": {"name": "Aimg", "tag": "1", "image": "Aimg:1"}},
        ),
        patch.object(handler, "live_lines"),
        patch.object(handler, "change_head"),
        patch.object(handler, "print"),
    ):
        assert pull_docker_images() is True


def _check_with(images, *, local, published=None, exists_for: set[str] | None = None):
    from frappe_manager.utils.site import check_docker_images

    docker = MagicMock(name="docker_client")
    docker.image_repo_digests.side_effect = lambda ref: local.get(ref, [])
    docker.registry_digest.side_effect = lambda ref: (published or {}).get(ref)
    docker.image_exists.side_effect = lambda ref: ref in (exists_for or set())
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
        patch("frappe_manager.utils.site.write_registry_cache"),
    ):
        return check_docker_images()


def test_a_pinned_image_is_judged_against_its_pin_not_against_the_tag():
    """A moving tag must never make a pinned host look behind: only the pin decides."""
    images = {"db": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"}}

    assert (
        _check_with(
            images,
            local={"mariadb:11.8@sha256:aaa": ["sha256:aaa"]},
            published={"mariadb:11.8@sha256:aaa": "sha256:bbb"},
            exists_for={"mariadb:11.8@sha256:aaa"},
        )
        == {}
    )


def test_a_pinned_image_the_daemon_does_not_have_is_reported_as_pinned():
    images = {"db": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"}}

    assert _check_with(images, local={"mariadb:11.8@sha256:aaa": ["sha256:old"]}) == {
        "mariadb:11.8@sha256:aaa": ("pinned", "sha256:aaa")
    }


def test_a_pinned_image_loaded_via_docker_load_is_not_reported_missing():
    """`docker load` drops RepoDigests but keeps RepoTags, so the digest lookup alone would false-
    negative a present image; the paired tag is accepted exactly as `stock_image_present` accepts
    it for the actual pull-skip decision, so `--check` cannot contradict what a pull would do."""
    images = {"db": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"}}

    assert (
        _check_with(
            images,
            local={"mariadb:11.8@sha256:aaa": []},
            exists_for={"mariadb:11.8"},
        )
        == {}
    )


def test_a_pinned_image_with_a_stale_paired_tag_is_reported_pinned():
    """M18: the paired tag resolves, but it carries RepoDigests from an older pull that
    disagree with the pin -- `--check` must flag this host, not agree with the old fallback
    that silently matched any resolvable tag regardless of what it actually pointed at."""
    images = {"db": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"}}

    assert _check_with(
        images,
        local={"mariadb:11.8": ["sha256:old"]},
        exists_for={"mariadb:11.8"},
    ) == {"mariadb:11.8@sha256:aaa": ("pinned", "sha256:aaa")}


def test_a_floating_tag_that_moved_in_the_registry_is_reported_as_moved():
    images = {"web": {"name": "fm/frappe", "tag": "v1", "digest": None, "image": "fm/frappe:v1"}}

    assert _check_with(
        images, local={"fm/frappe:v1": ["sha256:old"]}, published={"fm/frappe:v1": "sha256:new"}
    ) == {"fm/frappe:v1": ("moved", "sha256:new")}


def test_one_registry_call_per_distinct_image_however_many_composes_name_it():
    """The bench, workers and admin-tools composes all name fm's own frappe image. One call each
    made `--check` take 33s on a host that was entirely up to date; the calls are seconds."""
    same = {"name": "fm/frappe", "tag": "v1", "digest": None, "image": "fm/frappe:v1"}
    images = {"bench": dict(same), "workers": dict(same), "tools": dict(same)}

    docker = MagicMock(name="docker_client")
    docker.registry_digest.side_effect = lambda ref: "sha256:new"
    docker.image_repo_digests.side_effect = lambda ref: ["sha256:new"]
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
        patch("frappe_manager.utils.site.write_registry_cache"),
    ):
        from frappe_manager.utils.site import describe_docker_images

        rows = describe_docker_images()

    assert docker.registry_digest.call_count == 1
    assert [row[0] for row in rows] == ["fm/frappe:v1"]


def test_an_image_that_matches_is_reported_too_not_only_the_behind_ones():
    """`--check` used to answer a bare verdict, so a silent skip and a real match looked the
    same. The report names every image it judged, and how."""
    images = {
        "web": {"name": "fm/frappe", "tag": "v1", "digest": None, "image": "fm/frappe:v1"},
        "db": {"name": "mariadb", "tag": "11.8", "digest": "sha256:aaa", "image": "mariadb:11.8@sha256:aaa"},
    }

    docker = MagicMock(name="docker_client")
    docker.registry_digest.side_effect = lambda ref: "sha256:new"
    docker.image_repo_digests.side_effect = lambda ref: ["sha256:new"]
    docker.image_exists.side_effect = lambda ref: True
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
        patch("frappe_manager.utils.site.write_registry_cache"),
    ):
        from frappe_manager.utils.site import describe_docker_images

        kinds = {row[0]: row[1] for row in describe_docker_images()}

    assert kinds == {"fm/frappe:v1": "ok", "mariadb:11.8@sha256:aaa": "ok"}


def test_a_registry_that_does_not_answer_is_said_so_never_counted_as_behind():
    """Offline, rate-limited or private: a report that cannot be made is not a host that needs
    to pull, and `fmx self update-images` would not fix it."""
    images = {"web": {"name": "fm/frappe", "tag": "v1", "digest": None, "image": "fm/frappe:v1"}}

    docker = MagicMock(name="docker_client")
    docker.registry_digest.side_effect = lambda ref: None
    docker.image_repo_digests.side_effect = lambda ref: ["sha256:local"]
    with (
        patch("frappe_manager.docker.DockerClient", return_value=docker),
        patch("frappe_manager.utils.site.get_all_docker_images", return_value=images),
    ):
        from frappe_manager.utils.site import check_docker_images, describe_docker_images

        assert [row[1] for row in describe_docker_images()] == ["unreachable"]
        assert check_docker_images() == {}
