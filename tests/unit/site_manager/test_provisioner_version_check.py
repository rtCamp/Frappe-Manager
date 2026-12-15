"""`fm create`/`fm bake`'s version gate: an explicit `--python`/`--node` that frappe's own
metadata rejects refuses the build (exit 2) before a single dependency installs, and
`--skip-version-check` bypasses the check entirely rather than downgrading it to a warning --
the shared seam is `provisioner._refuse_incompatible_runtime`, reused by `fm update`'s own copy
of this decision (pinned separately in test_update_and_deploy_contract.py).
"""

from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.site_manager.provisioner import _refuse_incompatible_runtime, provision


def _app_manager(tmp_path, *, python_version=None, node_version=None):
    bench_dir = tmp_path / "frappe-bench"
    (bench_dir / "apps" / "frappe").mkdir(parents=True)
    am = MagicMock()
    am.frappe_bench_dir = bench_dir
    am.bench_config.python_version = python_version
    am.bench_config.node_version = node_version
    return am


# -- _refuse_incompatible_runtime: the shared decision, isolated from provision()'s plumbing --


def test_unreadable_requirement_is_not_evidence_of_conflict():
    """No pin to validate against: refusing here would block a build that might have worked."""
    output = MagicMock()
    validate = MagicMock()

    _refuse_incompatible_runtime(
        output, label="Python", flag="--python", wanted="3.9", requirement=None, validate=validate, suggest=MagicMock()
    )

    validate.assert_not_called()
    output.display_error.assert_not_called()


def test_compatible_version_does_not_refuse():
    output = MagicMock()
    validate = MagicMock(return_value=(True, ""))

    _refuse_incompatible_runtime(
        output,
        label="Python",
        flag="--python",
        wanted="3.12",
        requirement=">=3.11,<3.13",
        validate=validate,
        suggest=MagicMock(),
    )

    output.display_error.assert_not_called()


def test_incompatible_version_refuses_with_exit_2_and_the_validator_reason():
    output = MagicMock()
    validate = MagicMock(return_value=(False, "Python 3.9 does not satisfy >=3.11,<3.13"))
    suggest = MagicMock(return_value="3.12")

    with pytest.raises(typer.Exit) as exc:
        _refuse_incompatible_runtime(
            output,
            label="Python",
            flag="--python",
            wanted="3.9",
            requirement=">=3.11,<3.13",
            validate=validate,
            suggest=suggest,
        )

    assert exc.value.exit_code == 2
    output.display_error.assert_called_once_with("Python 3.9 does not satisfy >=3.11,<3.13", emoji_code=":cross_mark:")
    hints = [c.args[0] for c in output.print.call_args_list if "--python" in str(c.args[0])]
    assert hints == ["Run '--python 3.12'"]


def test_no_hint_when_the_requirement_yields_no_runtime_version():
    output = MagicMock()
    validate = MagicMock(return_value=(False, "incompatible"))
    suggest = MagicMock(return_value=None)

    with pytest.raises(typer.Exit):
        _refuse_incompatible_runtime(
            output, label="Node", flag="--node", wanted="16", requirement="weird-spec", validate=validate, suggest=suggest
        )

    assert not [c for c in output.print.call_args_list if "--node" in str(c.args[0])]


# -- provision(): the create/bake path actually wired to the gate --


@patch("frappe_manager.site_manager.provisioner.validate_python_version_compatibility")
@patch("frappe_manager.site_manager.provisioner.extract_python_version_requirement")
def test_create_path_refuses_an_incompatible_python_before_any_install(extract_req, validate, tmp_path):
    """The refusal must land before `uv pip install` discovers it minutes later as an
    unsatisfiable requirement set, leaving a half-built bench behind."""
    extract_req.return_value = ">=3.11,<3.13"
    validate.return_value = (False, "Python 3.9 does not satisfy >=3.11,<3.13")
    am = _app_manager(tmp_path, python_version="3.9")

    with pytest.raises(typer.Exit) as exc:
        provision(am, [MagicMock(hooks=None)], output=MagicMock(), use_run=True, detect_versions=True)

    assert exc.value.exit_code == 2
    am.setup_python_and_node_environments.assert_not_called()
    # Only the clone pass ran; the dependency-install pass never got a chance to run.
    am.install_apps.assert_called_once()
    assert am.install_apps.call_args.kwargs["clone_only"] is True


@patch("frappe_manager.site_manager.provisioner.validate_python_version_compatibility")
@patch("frappe_manager.site_manager.provisioner.extract_python_version_requirement")
def test_skip_version_check_accepts_an_incompatible_python_without_even_validating(extract_req, validate, tmp_path):
    """`--skip-version-check` is a bypass of the whole gate, not a downgrade to a warning:
    the requirement is never even read."""
    extract_req.return_value = ">=3.11,<3.13"
    validate.return_value = (False, "would refuse if the gate ran")
    am = _app_manager(tmp_path, python_version="3.9")

    provision(am, [MagicMock(hooks=None)], output=MagicMock(), use_run=True, detect_versions=True, skip_version_check=True)

    extract_req.assert_not_called()
    validate.assert_not_called()
    am.setup_python_and_node_environments.assert_called_once_with(use_run=True, recreate_python_env=True)


@patch("frappe_manager.site_manager.provisioner.validate_node_version_compatibility")
@patch("frappe_manager.site_manager.provisioner.extract_node_version_requirement")
def test_create_path_refuses_an_incompatible_node_before_any_install(extract_req, validate, tmp_path):
    extract_req.return_value = ">=18"
    validate.return_value = (False, "Node 16 does not satisfy >=18")
    am = _app_manager(tmp_path, node_version="16")

    with pytest.raises(typer.Exit) as exc:
        provision(am, [MagicMock(hooks=None)], output=MagicMock(), use_run=True, detect_versions=True)

    assert exc.value.exit_code == 2
    am.setup_python_and_node_environments.assert_not_called()
    am.install_apps.assert_called_once()
    assert am.install_apps.call_args.kwargs["clone_only"] is True


@patch("frappe_manager.site_manager.provisioner.validate_node_version_compatibility")
@patch("frappe_manager.site_manager.provisioner.extract_node_version_requirement")
def test_skip_version_check_accepts_an_incompatible_node_without_even_validating(extract_req, validate, tmp_path):
    extract_req.return_value = ">=18"
    validate.return_value = (False, "would refuse if the gate ran")
    am = _app_manager(tmp_path, node_version="16")

    provision(am, [MagicMock(hooks=None)], output=MagicMock(), use_run=True, detect_versions=True, skip_version_check=True)

    extract_req.assert_not_called()
    validate.assert_not_called()
    am.setup_python_and_node_environments.assert_called_once_with(use_run=True, recreate_python_env=True)
