"""`docker compose`'s own orphan scan trips on every OTHER bench's containers (all of fm's bench
compose files share one project directory) and prints "Found orphan containers (...)" on an
otherwise clean `up`/`run`. fm never passes `--remove-orphans` -- that would delete those other
benches' containers -- so the fix instead silences compose's own scan via
`COMPOSE_IGNORE_ORPHANS=true` in the subprocess environment.

These tests pin that every `DockerComposeWrapper` subprocess call carries the variable, through
all three execution paths the decorator wraps (plain, `capture_output`-forwarding, streaming),
and that the lower-level `run_command_with_exit_code` merges a caller's `env` with the real
process environment rather than replacing it -- a caller like `fmx shell` needs its own
PATH/HOME alongside whatever a flag like this one adds.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from frappe_manager.docker.docker_compose import COMPOSE_SUBPROCESS_ENV, DockerComposeWrapper
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.utils.docker import run_command_with_exit_code

BOUNDARY = "frappe_manager.docker.docker_compose.run_command_with_exit_code"


def make_wrapper(tmp_path: Path, output=None) -> DockerComposeWrapper:
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n")
    return DockerComposeWrapper(compose_file, output=output)


def test_compose_ignore_orphans_is_true():
    assert COMPOSE_SUBPROCESS_ENV == {"COMPOSE_IGNORE_ORPHANS": "true"}


class TestDecoratorForwardsTheEnvOnEveryPath:
    def test_the_plain_non_streaming_path_carries_it(self, tmp_path):
        wrapper = make_wrapper(tmp_path)
        with patch(BOUNDARY) as boundary:
            boundary.return_value = SubprocessOutput([], [], [], 0)
            wrapper.up()
        assert boundary.call_args.kwargs["env"] == COMPOSE_SUBPROCESS_ENV

    def test_the_capture_output_forwarding_path_carries_it(self, tmp_path):
        wrapper = make_wrapper(tmp_path)
        with patch(BOUNDARY) as boundary:
            boundary.return_value = SubprocessOutput([], [], [], 0)
            wrapper.exec(service="frappe", command="true")
        assert boundary.call_args.kwargs["env"] == COMPOSE_SUBPROCESS_ENV

    def test_the_streaming_path_carries_it(self, tmp_path):
        wrapper = make_wrapper(tmp_path)
        with patch(BOUNDARY) as boundary:
            boundary.return_value = iter([("exit_code", b"0")])
            list(wrapper.up(stream=True))
        assert boundary.call_args.kwargs["env"] == COMPOSE_SUBPROCESS_ENV


class TestLsAndConfigHashMergeRatherThanReplace:
    """`ls` and `config_hash` shell out via plain `subprocess.run`, not the decorator, so they
    have to merge the variable into `os.environ` by hand -- passing just `COMPOSE_SUBPROCESS_ENV`
    as `env=` would replace the WHOLE child environment and lose `PATH`, breaking the `docker`
    lookup itself."""

    def test_ls_merges_into_the_real_environment(self, tmp_path):
        wrapper = make_wrapper(tmp_path)
        fake_result = MagicMock(returncode=0, stdout=b"")
        with patch("frappe_manager.docker.docker_compose.run", return_value=fake_result) as run_mock:
            wrapper.ls()
        env = run_mock.call_args.kwargs["env"]
        assert env["COMPOSE_IGNORE_ORPHANS"] == "true"
        assert env["PATH"] == os.environ["PATH"]

    def test_config_hash_merges_into_the_real_environment(self, tmp_path):
        wrapper = make_wrapper(tmp_path)
        fake_result = MagicMock(returncode=0, stdout=b"")
        with patch("frappe_manager.docker.docker_compose.run", return_value=fake_result) as run_mock:
            wrapper.config_hash()
        env = run_mock.call_args.kwargs["env"]
        assert env["COMPOSE_IGNORE_ORPHANS"] == "true"
        assert env["PATH"] == os.environ["PATH"]


class TestRunCommandWithExitCodeMergesEnvOnTheInteractivePath:
    """The `stream=False, capture_output=False` branch is what `fmx shell` uses for an
    interactive `docker compose exec`. It used to hand `env=` straight to `subprocess.run`,
    which REPLACES the child's entire environment rather than extending it -- an operator's
    shell would have lost its own PATH/HOME the moment this fix added an `env` here."""

    def test_a_partial_env_is_merged_with_the_real_process_environment(self):
        with patch("frappe_manager.utils.docker.run") as run_mock:
            run_mock.return_value = MagicMock(returncode=0)
            run_command_with_exit_code(
                ["true"], stream=False, capture_output=False, env={"COMPOSE_IGNORE_ORPHANS": "true"}
            )
        env = run_mock.call_args.kwargs["env"]
        assert env["COMPOSE_IGNORE_ORPHANS"] == "true"
        assert env["PATH"] == os.environ["PATH"]

    def test_env_none_still_means_no_explicit_env_passed(self):
        """Unaffected callers (no `env=` given at all) keep getting `env=None`, i.e. "inherit
        the parent process as-is" -- not a freshly merged copy of it."""
        with patch("frappe_manager.utils.docker.run") as run_mock:
            run_mock.return_value = MagicMock(returncode=0)
            run_command_with_exit_code(["true"], stream=False, capture_output=False)
        assert run_mock.call_args.kwargs["env"] is None
