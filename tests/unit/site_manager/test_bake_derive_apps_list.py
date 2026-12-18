"""Contract tests for `BakeManager._derive_apps_list` (clone-source bake, B122).

An app's clone spec is reconstructed from its checkout's origin URL + ref. A checked-out
branch bakes that branch; a detached HEAD (checked out at a tag or a bare commit) must bake
the exact commit it sits on -- never silently fall back to the app's default branch, which is
what `rev-parse --abbrev-ref HEAD` returning the literal string "HEAD" used to cause.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType
from frappe_manager.site_manager.modules.bake import BakeError, BakeManager
from frappe_manager.utils.site import host_bench_dir


def _git(repo, *args):
    import subprocess

    result = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_app_repo(apps_dir, name="testapp", origin_url="https://example.com/x/testapp.git"):
    """A real git repo with one commit on branch 'main', origin URL set, nothing checked out
    yet beyond that commit -- callers put it in whatever ref state the test needs."""
    app_path = apps_dir / name
    app_path.mkdir(parents=True)
    _git(app_path, "init", "-q", "-b", "main")
    _git(app_path, "config", "user.email", "test@example.com")
    _git(app_path, "config", "user.name", "Test")
    _git(app_path, "config", "commit.gpgsign", "false")  # a global tag.gpgsign=true must not break this test
    _git(app_path, "config", "tag.gpgSign", "false")
    (app_path / "hooks.py").write_text(f"app_name = '{name}'")
    _git(app_path, "add", "hooks.py")
    _git(app_path, "commit", "-q", "-m", "initial")
    _git(app_path, "config", "remote.origin.url", origin_url)
    return app_path


def _manager(tmp_path):
    bc = BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=tmp_path / "bench_config.toml",
    )
    return BakeManager(bc, output_handler=MagicMock())


def _apps_dir(tmp_path):
    frappe_bench = host_bench_dir(tmp_path)
    apps_dir = frappe_bench / "apps"
    apps_dir.mkdir(parents=True)
    return apps_dir


def test_branch_checkout_bakes_the_branch(tmp_path):
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    _git(app_path, "checkout", "-q", "-b", "develop")

    apps = _manager(tmp_path)._derive_apps_list()

    assert len(apps) == 1
    assert apps[0].repo == "https://example.com/x/testapp.git"
    assert apps[0].ref == "develop"


def test_detached_at_tag_bakes_the_tag_not_the_default_branch(tmp_path):
    """Checking out a tag detaches HEAD; `rev-parse --abbrev-ref HEAD` reports "HEAD", so the
    old code dropped the ref entirely and baked the app's default branch instead."""
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    _git(app_path, "tag", "v1.0.0")
    _git(app_path, "checkout", "-q", "v1.0.0")  # detaches HEAD

    apps = _manager(tmp_path)._derive_apps_list()

    assert apps[0].ref == "v1.0.0"
    assert apps[0].is_commit is False  # a tag clones shallow via `git clone --branch`


def test_detached_at_sha_with_no_tag_bakes_the_exact_commit(tmp_path):
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    sha = _git(app_path, "rev-parse", "HEAD")
    _git(app_path, "checkout", "-q", sha)  # detaches HEAD, no tag points here

    manager = _manager(tmp_path)
    apps = manager._derive_apps_list()

    assert apps[0].ref == sha
    assert apps[0].is_commit is True  # exactly 40 lowercase hex chars
    manager.output.warning.assert_called()
    assert "detached HEAD" in manager.output.warning.call_args[0][0]


def test_branch_with_unpushed_commits_warns(tmp_path):
    """A local commit on `branch` that origin lacks is invisible to the clone (it clones
    `origin/<branch>`), so baking from it would silently drop that work -- warn instead."""
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    pushed_sha = _git(app_path, "rev-parse", "HEAD")
    _git(app_path, "update-ref", "refs/remotes/origin/main", pushed_sha)  # fake "pushed" state
    (app_path / "hooks.py").write_text("app_name = 'testapp'\nextra = 1\n")
    _git(app_path, "commit", "-q", "-am", "local-only change")

    manager = _manager(tmp_path)
    apps = manager._derive_apps_list()

    assert apps[0].ref == "main"
    manager.output.warning.assert_called()
    assert "not pushed to origin" in manager.output.warning.call_args[0][0]


def test_branch_fully_pushed_does_not_warn(tmp_path):
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    sha = _git(app_path, "rev-parse", "HEAD")
    _git(app_path, "update-ref", "refs/remotes/origin/main", sha)

    manager = _manager(tmp_path)
    apps = manager._derive_apps_list()

    assert apps[0].ref == "main"
    manager.output.warning.assert_not_called()


def test_detached_at_sha_raises_when_head_unreadable(tmp_path, monkeypatch):
    apps_dir = _apps_dir(tmp_path)
    app_path = _make_app_repo(apps_dir)
    sha = _git(app_path, "rev-parse", "HEAD")
    _git(app_path, "checkout", "-q", sha)

    manager = _manager(tmp_path)
    monkeypatch.setattr(BakeManager, "_git_output", staticmethod(lambda *a, **k: None))

    with pytest.raises(BakeError):
        manager._derive_apps_list()


def test_a_workspace_bake_includes_an_app_with_no_git_history(tmp_path):
    """`--source workspace` means "bake the code that is here", and the code is COPIED rather
    than cloned, so git only supplies provenance. Refusing over it broke two real shapes: a
    bench restored from a backup that excluded `.git`, and a deployer-built bench, since
    frappe-deployer clones --depth=1."""
    apps_dir = _apps_dir(tmp_path)
    _make_app_repo(apps_dir, name="frappe", origin_url="https://example.com/x/frappe.git")
    (apps_dir / "easydash").mkdir()
    (apps_dir / "easydash" / "hooks.py").write_text("app_name = 'easydash'")

    apps = _manager(tmp_path)._derive_apps_list(require_git=False)

    assert sorted(a.name for a in apps) == ["easydash", "frappe"]
    assert next(a for a in apps if a.name == "easydash").ref is None
    assert next(a for a in apps if a.name == "frappe").ref == "main"


def test_the_apps_with_no_history_are_named_once(tmp_path):
    """An unknown ref is not recorded in the image's `fm.apps` label, so a later switch cannot
    say what it is deploying for them. Said once, naming them, rather than per app."""
    apps_dir = _apps_dir(tmp_path)
    _make_app_repo(apps_dir, name="frappe", origin_url="https://example.com/x/frappe.git")
    for name in ("easydash", "helpdesk"):
        (apps_dir / name).mkdir()

    manager = _manager(tmp_path)
    manager._derive_apps_list(require_git=False)

    warned = " ".join(str(c.args) for c in manager.output.warning.call_args_list)
    assert "easydash" in warned
    assert "helpdesk" in warned
    assert "version unknown" in warned


def test_a_clone_source_bake_still_refuses_an_app_with_no_git(tmp_path):
    """Unchanged for `source = provision`: that path CLONES each app, so a checkout with no
    origin to clone from is not bakeable."""
    apps_dir = _apps_dir(tmp_path)
    (apps_dir / "easydash").mkdir()

    with pytest.raises(BakeError):
        _manager(tmp_path)._derive_apps_list()


def test_an_empty_apps_directory_still_refuses_a_workspace_bake(tmp_path):
    """The one case that is genuinely unbakeable: nothing on disk to copy."""
    _apps_dir(tmp_path)

    with pytest.raises(BakeError):
        _manager(tmp_path)._derive_apps_list(require_git=False)
