"""
Unit tests for AppConfig model.

Tests the parsing and validation of app configuration strings.
"""


import subprocess

import pytest

from frappe_manager.site_manager.bench_config import (
    AppBatchValidationResult,
    AppConfig,
    AppValidationResult,
    _parse_default_branch,
    app_config_to_toml_doc,
    apps_list_to_toml_array,
)


class TestAppConfigParsing:
    """Test AppConfig.from_string() parsing."""

    def test_parse_simple_app_name(self):
        """Test parsing simple app name (infers frappe repo)."""
        config = AppConfig.from_string("erpnext")

        assert config.name == "erpnext"
        assert config.repo == "frappe/erpnext"
        assert config.ref is None
        assert config.subdir_path is None
        assert config.shallow_clone is True
        assert config.symlink is False

    def test_parse_app_with_branch(self):
        """Test parsing app with branch."""
        config = AppConfig.from_string("erpnext:version-15")

        assert config.name == "erpnext"
        assert config.repo == "frappe/erpnext"
        assert config.ref == "version-15"
        assert config.subdir_path is None

    def test_parse_full_repo_path(self):
        """Test parsing full repo path."""
        config = AppConfig.from_string("frappe/erpnext:version-15")

        assert config.name == "erpnext"
        assert config.repo == "frappe/erpnext"
        assert config.ref == "version-15"

    def test_parse_custom_repo(self):
        """Test parsing custom organization repo."""
        config = AppConfig.from_string("mycompany/custom-app:main")

        assert config.name == "custom-app"
        assert config.repo == "mycompany/custom-app"
        assert config.ref == "main"

    def test_parse_subdirectory_app(self):
        """Test parsing subdirectory app (monorepo)."""
        config = AppConfig.from_string("frappe/frappe:version-15#apps/frappe")

        assert config.name == "frappe"
        assert config.repo == "frappe/frappe"
        assert config.ref == "version-15"
        assert config.subdir_path == "apps/frappe"

    def test_parse_subdirectory_without_branch(self):
        """Test parsing subdirectory app without branch."""
        config = AppConfig.from_string("frappe/frappe#apps/frappe")

        assert config.name == "frappe"
        assert config.repo == "frappe/frappe"
        assert config.ref is None
        assert config.subdir_path == "apps/frappe"

    def test_parse_with_github_token(self):
        """Test parsing ensures repo_url is None to allow auth fallback."""
        config = AppConfig.from_string("erpnext:version-15")

        assert config.name == "erpnext"
        assert config.repo == "frappe/erpnext"
        assert config.ref == "version-15"
        assert config.repo_url is None

    def test_parse_without_github_token(self):
        """Test parsing without GitHub token (repo_url should be None to allow fallback)."""
        config = AppConfig.from_string("erpnext:version-15")

        assert config.repo_url is None

    def test_parse_rtcamp_org(self):
        """Test parsing app from rtcamp organization."""
        config = AppConfig.from_string("rtcamp/frappe-manager:main")

        assert config.name == "frappe-manager"
        assert config.repo == "rtcamp/frappe-manager"
        assert config.ref == "main"

    def test_parse_custom_org_without_branch(self):
        """Test parsing custom org without specifying branch."""
        config = AppConfig.from_string("myorg/myapp")

        assert config.name == "myapp"
        assert config.repo == "myorg/myapp"
        assert config.ref is None

    def test_parse_explicit_frappe_org(self):
        """Test that explicit frappe/ org works same as implicit."""
        config1 = AppConfig.from_string("helpdesk:v1.9.1")
        config2 = AppConfig.from_string("frappe/helpdesk:v1.9.1")

        assert config1.name == config2.name == "helpdesk"
        assert config1.repo == config2.repo == "frappe/helpdesk"
        assert config1.ref == config2.ref == "v1.9.1"

    def test_parse_https_url_with_ref(self):
        config = AppConfig.from_string("https://github.com/frappe/frappe:version-15")

        assert config.name == "frappe"
        assert config.repo == "https://github.com/frappe/frappe"
        assert config.ref == "version-15"

    def test_parse_https_url_without_ref(self):
        config = AppConfig.from_string("https://github.com/frappe/erpnext")

        assert config.name == "erpnext"
        assert config.repo == "https://github.com/frappe/erpnext"
        assert config.ref is None

    def test_parse_https_url_with_git_extension(self):
        config = AppConfig.from_string("https://github.com/frappe/erpnext.git:develop")

        assert config.name == "erpnext"
        assert config.repo == "https://github.com/frappe/erpnext.git"
        assert config.ref == "develop"

    def test_parse_ssh_url_with_ref(self):
        config = AppConfig.from_string("git@github.com:frappe/frappe:version-15")

        assert config.name == "frappe"
        assert config.repo == "git@github.com:frappe/frappe"
        assert config.ref == "version-15"

    def test_parse_ssh_url_without_ref(self):
        config = AppConfig.from_string("git@github.com:frappe/erpnext")

        assert config.name == "erpnext"
        assert config.repo == "git@github.com:frappe/erpnext"
        assert config.ref is None


class TestAppConfigCommitDetection:
    """Test commit SHA detection."""

    def test_is_commit_with_sha(self):
        """Test is_commit property with 40-character hex SHA."""
        config = AppConfig.from_string("erpnext:a1b2c3d4e5f6789012345678901234567890abcd")

        assert config.is_commit is True

    def test_is_commit_with_branch(self):
        """Test is_commit property with branch name."""
        config = AppConfig.from_string("erpnext:version-15")

        assert config.is_commit is False

    def test_is_commit_with_tag(self):
        """Test is_commit property with tag."""
        config = AppConfig.from_string("erpnext:v14.0.0")

        assert config.is_commit is False

    def test_is_commit_without_ref(self):
        """Test is_commit property without ref."""
        config = AppConfig.from_string("erpnext")

        assert config.is_commit is False


class TestAppConfigFromDict:
    """Test AppConfig.from_dict() conversion."""

    def test_from_dict_simple(self):
        """Test converting simple dict format."""
        app_dict: dict[str, str | None] = {"app": "erpnext", "branch": "version-15"}
        config = AppConfig.from_dict(app_dict)

        assert config.name == "erpnext"
        assert config.repo == "frappe/erpnext"
        assert config.ref == "version-15"

    def test_from_dict_without_branch(self):
        """Test converting dict without branch."""
        app_dict: dict[str, str | None] = {"app": "erpnext", "branch": None}
        config = AppConfig.from_dict(app_dict)

        assert config.name == "erpnext"
        assert config.ref is None

    def test_from_dict_with_token(self):
        """Test converting dict with GitHub token (repo_url should be None to allow fallback)."""
        app_dict: dict[str, str | None] = {"app": "mycompany/private-app", "branch": "main"}
        token = "ghp_test123"
        config = AppConfig.from_dict(app_dict, github_token=token)

        assert config.name == "private-app"
        assert config.repo == "mycompany/private-app"
        assert config.repo_url is None

    def test_from_dict_invalid_empty_app(self):
        """Test that empty app name raises ValueError."""
        app_dict: dict[str, str | None] = {"app": "", "branch": "main"}

        with pytest.raises(ValueError, match="app_dict must contain 'app' key"):
            AppConfig.from_dict(app_dict)

    def test_from_dict_invalid_missing_app(self):
        """Test that missing app key raises ValueError."""
        app_dict: dict[str, str | None] = {"branch": "main"}

        with pytest.raises(ValueError, match="app_dict must contain 'app' key"):
            AppConfig.from_dict(app_dict)


class TestAppConfigFieldDefaults:
    """Test default field values."""

    def test_default_shallow_clone(self):
        """Test shallow_clone defaults to True."""
        config = AppConfig.from_string("erpnext")
        assert config.shallow_clone is True

    def test_default_symlink(self):
        """Test symlink defaults to False."""
        config = AppConfig.from_string("erpnext")
        assert config.symlink is False

    def test_default_subdir_path(self):
        """Test subdir_path defaults to None."""
        config = AppConfig.from_string("erpnext")
        assert config.subdir_path is None


class TestAppConfigEdgeCases:
    """Test edge cases and special scenarios."""

    def test_parse_app_with_dashes(self):
        """Test parsing app with dashes in name."""
        config = AppConfig.from_string("custom-app-name:main")
        assert config.name == "custom-app-name"

    def test_parse_app_with_underscores(self):
        """Test parsing app with underscores."""
        config = AppConfig.from_string("custom_app_name:main")
        assert config.name == "custom_app_name"

    def test_parse_nested_subdirectory(self):
        """Test parsing nested subdirectory path."""
        config = AppConfig.from_string("company/monorepo:main#packages/apps/custom")

        assert config.name == "custom"
        assert config.subdir_path == "packages/apps/custom"

    def test_parse_subdirectory_extracts_correct_name(self):
        """Test that subdirectory path correctly extracts app name."""
        config = AppConfig.from_string("frappe/payments:main#apps/payments_integration")

        assert config.name == "payments_integration"
        assert config.repo == "frappe/payments"


class TestGetAuthMethodsPrioritization:
    def test_no_token_prioritizes_https_first(self):
        config = AppConfig.from_string("frappe/erpnext:version-15")
        methods = config.get_auth_methods(github_token=None)

        assert len(methods) == 2
        assert methods[0][0] == "HTTPS"
        assert methods[1][0] == "SSH"

    def test_with_token_prioritizes_token_first(self):
        config = AppConfig.from_string("rtcamp/private-app:main")
        methods = config.get_auth_methods(github_token="ghp_test123")

        assert len(methods) == 3
        assert methods[0][0] == "GitHub Token"
        assert methods[1][0] == "HTTPS"
        assert methods[2][0] == "SSH"

    def test_token_url_contains_token(self):
        config = AppConfig.from_string("myorg/repo:main")
        methods = config.get_auth_methods(github_token="ghp_secret")

        token_method = next((m for m in methods if m[0] == "GitHub Token"), None)
        assert token_method is not None
        assert "ghp_secret" in token_method[1]
        assert "https://ghp_secret@github.com" in token_method[1]

    def test_full_url_ignores_token(self):
        config = AppConfig.from_string("https://github.com/frappe/frappe:version-15")
        methods = config.get_auth_methods(github_token="ghp_test123")

        assert len(methods) == 1
        assert methods[0][0] == "Full URL"
        assert "ghp_test123" not in methods[0][1]


class TestAppValidationResult:
    def test_validation_result_success_with_branch(self):
        result = AppValidationResult(
            app_name="erpnext",
            repo="frappe/erpnext",
            ref="version-15",
            success=True,
            auth_method="HTTPS",
            validated_url="https://github.com/frappe/erpnext.git",
        )

        assert result.success is True
        assert result.auth_method == "HTTPS"
        assert "erpnext" in result.display_message
        assert "branch 'version-15'" in result.display_message
        assert "accessible via https" in result.display_message
        assert not result.display_message.startswith("✓")

    def test_validation_result_success_with_commit(self):
        commit_sha = "a" * 40
        result = AppValidationResult(
            app_name="erpnext",
            repo="frappe/erpnext",
            ref=commit_sha,
            success=True,
            auth_method="SSH",
            validated_url="git@github.com:frappe/erpnext.git",
        )

        assert result.success is True
        assert f"commit {commit_sha[:8]}..." in result.display_message
        assert "accessible via ssh" in result.display_message
        assert not result.display_message.startswith("✓")

    def test_validation_result_failure(self):
        result = AppValidationResult(
            app_name="erpnext",
            repo="frappe/erpnext",
            ref="version-15",
            success=False,
            auth_method=None,
            validated_url=None,
            error_message="erpnext: Repository not found",
        )

        assert result.success is False
        assert result.error_message == "erpnext: Repository not found"
        assert result.display_message == "erpnext: Repository not found"
        assert not result.display_message.startswith("❌")


class TestAppBatchValidationResult:
    def test_all_valid_returns_true(self):
        results = [
            AppValidationResult("app1", "org/app1", "main", True, "HTTPS", "url1"),
            AppValidationResult("app2", "org/app2", "dev", True, "SSH", "url2"),
        ]
        batch = AppBatchValidationResult(results)

        assert batch.all_valid is True
        assert batch.failure_count == 0

    def test_all_valid_returns_false_with_failures(self):
        results = [
            AppValidationResult("app1", "org/app1", "main", True, "HTTPS", "url1"),
            AppValidationResult("app2", "org/app2", "dev", False, None, None, "Error"),
        ]
        batch = AppBatchValidationResult(results)

        assert batch.all_valid is False
        assert batch.failure_count == 1

    def test_messages_returns_all_display_messages(self):
        results = [
            AppValidationResult("app1", "org/app1", "main", True, "HTTPS", "url1"),
            AppValidationResult("app2", "org/app2", "dev", False, None, None, "❌ app2: Failed"),
        ]
        batch = AppBatchValidationResult(results)

        messages = batch.messages
        assert len(messages) == 2
        assert any("app1" in msg and "https" in msg for msg in messages)
        assert any("app2" in msg and "Failed" in msg for msg in messages)


# --------------------------------------------------------------------------- validate_repo_exists: B158
#
# `validate_repo_exists` classifies a `git ls-remote` failure the same way `AppCloner`
# classifies a clone failure (`site_manager/clone_errors.py`): a transient blip is retried on
# the SAME method, SSH is only tried after an auth/permission failure on HTTPS, and the final
# message names which of network/not-found/auth actually happened instead of always guessing
# "may be private".


def _ls_remote_calls(monkeypatch, responses: dict[str, list]):
    """Fake `subprocess.run` for `git ls-remote`, replaying `responses[url]` in order per URL --
    each retry on that URL pops the next queued outcome -- and recording every URL actually
    invoked (so a test can assert both the retry count and that a method was never reached).

    An outcome is `"timeout"`, or an `(returncode, stdout, stderr)` tuple.
    """
    calls: list[str] = []
    queues = {url: list(outcomes) for url, outcomes in responses.items()}

    def fake_run(cmd, **kwargs):
        url = next(arg for arg in cmd if arg in queues)
        calls.append(url)
        outcome = queues[url].pop(0)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        returncode, stdout, stderr = outcome
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr("frappe_manager.site_manager.bench_config.subprocess.run", fake_run)
    return calls


def _no_sleep(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr("frappe_manager.site_manager.bench_config.time.sleep", sleeps.append)
    return sleeps


class TestValidateRepoExistsNetworkFailures:
    def test_an_unanswered_preflight_is_reported_as_could_not_reach_and_not_retried(self, monkeypatch):
        """Deliberate (C7): our own 10s watchdog firing means git never got a response at all --
        a connect-phase situation, same as a DNS/TCP failure git reports itself -- so this gets
        exactly one try, not three (~37s saved)."""
        calls = _ls_remote_calls(monkeypatch, {"https://192.0.2.1/x/y.git": ["timeout", "timeout", "timeout"]})
        sleeps = _no_sleep(monkeypatch)
        config = AppConfig.from_string("https://192.0.2.1/x/y.git")  # a Full URL repo: no SSH fallback exists

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == ["https://192.0.2.1/x/y.git"]  # one attempt, no retry
        assert sleeps == []
        assert result.error_message == (
            "y (https://192.0.2.1/x/y.git): could not reach https://192.0.2.1/x/y.git: "
            "No response from repository within 10s (connect issue?)"
        )
        assert "token" not in result.error_message.lower()
        assert "ssh" not in result.error_message.lower()

    def test_a_connect_phase_failure_is_not_retried(self, monkeypatch):
        """Deliberate: a blackholed connect costs real time per attempt, so unlike a timeout it
        gets exactly one try, not three."""
        stderr = "fatal: Could not resolve host: github.com"
        calls = _ls_remote_calls(
            monkeypatch,
            {
                "https://github.com/frappe/erpnext.git": [(128, "", stderr)],
                "git@github.com:frappe/erpnext.git": [(128, "", stderr)],
            },
        )
        sleeps = _no_sleep(monkeypatch)
        config = AppConfig.from_string("frappe/erpnext")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == ["https://github.com/frappe/erpnext.git"]  # one attempt, SSH never tried
        assert sleeps == []
        assert result.error_message == (
            "erpnext (frappe/erpnext): could not reach https://github.com/frappe/erpnext.git: "
            "Could not resolve host: github.com"
        )

    def test_a_transient_error_that_recovers_on_retry_still_succeeds(self, monkeypatch):
        ok = (0, "abc123\trefs/heads/main\n", "")
        calls = _ls_remote_calls(
            monkeypatch,
            {"https://github.com/frappe/erpnext.git": [(128, "", "fatal: Connection reset by peer"), ok]},
        )
        sleeps = _no_sleep(monkeypatch)
        config = AppConfig.from_string("frappe/erpnext")

        result = config.validate_repo_exists()

        assert result.success
        assert result.auth_method == "HTTPS"
        assert len(calls) == 2
        assert sleeps == [2.0]


class TestValidateRepoExistsNotFound:
    def test_a_plain_not_found_from_a_non_github_host_is_reported_as_such(self, monkeypatch):
        """C7: GitHub answers a missing and a private repo identically, so a GitHub "not found"
        is ambiguous and belongs in the auth bucket (see TestValidateRepoExistsAuthFailures
        below). A non-GitHub host's "not found" carries no such ambiguity and is still reported
        plainly."""
        stderr = "remote: Repository not found.\nfatal: repository 'https://git.example.com/team/ghost.git/' not found"
        calls = _ls_remote_calls(monkeypatch, {"https://git.example.com/team/ghost.git": [(128, "", stderr)]})
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("https://git.example.com/team/ghost.git")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == ["https://git.example.com/team/ghost.git"]  # no SSH alternative for a Full URL repo
        assert result.error_message == "ghost (https://git.example.com/team/ghost.git): Repository not found"

    def test_a_branch_miss_reports_the_branch_specifically_not_the_generic_not_found_message(self, monkeypatch):
        """Both messages contain the words "not found"; the specific one must win."""
        calls = _ls_remote_calls(monkeypatch, {"https://github.com/frappe/erpnext.git": [(0, "", "")]})
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("frappe/erpnext:no-such-branch")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == ["https://github.com/frappe/erpnext.git"]  # SSH skipped: not an auth failure
        assert result.error_message == (
            "erpnext (frappe/erpnext): Branch/tag 'no-such-branch' not found\n"
            "   Check branch name or use a valid tag/commit"
        )


class TestValidateRepoExistsAuthFailures:
    def test_an_auth_failure_on_https_tries_ssh_and_suggests_token_or_ssh_key(self, monkeypatch):
        calls = _ls_remote_calls(
            monkeypatch,
            {
                "https://github.com/frappe/erpnext.git": [
                    (128, "", "fatal: Authentication failed for 'https://github.com/frappe/erpnext.git/'"),
                ],
                "git@github.com:frappe/erpnext.git": [(128, "", "git@github.com: Permission denied (publickey).")],
            },
        )
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("frappe/erpnext")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == [
            "https://github.com/frappe/erpnext.git",
            "git@github.com:frappe/erpnext.git",
        ]  # auth failure on HTTPS is the one case SSH IS worth trying
        assert result.error_message == (
            "erpnext (frappe/erpnext): Could not access repository\n"
            "   • HTTPS: refused (Authentication failed for 'https://github.com/frappe/erpnext.git/')\n"
            "   • SSH: refused (git@github.com: Permission denied (publickey).)\n"
            "   💡 GitHub answers the same for a missing and a private repository: "
            "check the name, or use --github-token / an SSH key"
        )

    def test_a_github_401_followed_by_a_generic_ssh_refusal_still_gets_the_auth_block(self, monkeypatch):
        """B158/B160 regression (measured on git 2.53): an anonymous HTTPS probe of a repo that
        is either missing or private gets GitHub's 401 either way, so SSH is tried; SSH then
        refuses for its own generic reason (no key configured), which matches none of
        `_AUTH_CLONE_ERROR_PATTERNS`. Classifying on SSH's error alone fell through to a flat
        "could not access <SSH url>", naming the SSH URL and losing the auth hint HTTPS's 401
        earned. The overall result must still be the auth block, named after the HTTPS attempt."""
        calls = _ls_remote_calls(
            monkeypatch,
            {
                "https://github.com/frappe/this-repo-does-not-exist-xyz.git": [
                    (128, "", "fatal: The requested URL returned error: 401"),
                ],
                "git@github.com:frappe/this-repo-does-not-exist-xyz.git": [
                    (128, "", "fatal: Could not read from remote repository."),
                ],
            },
        )
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("frappe/this-repo-does-not-exist-xyz")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == [
            "https://github.com/frappe/this-repo-does-not-exist-xyz.git",
            "git@github.com:frappe/this-repo-does-not-exist-xyz.git",
        ]  # SSH still tried: HTTPS failed for an auth reason
        assert result.error_message == (
            "this-repo-does-not-exist-xyz (frappe/this-repo-does-not-exist-xyz): "
            "Could not access repository\n"
            "   • HTTPS: refused (The requested URL returned error: 401)\n"
            "   • SSH: refused (Could not read from remote repository.)\n"
            "   💡 GitHub answers the same for a missing and a private repository: "
            "check the name, or use --github-token / an SSH key"
        )
        assert "could not access git@github.com" not in result.error_message.lower()

    def test_a_github_not_found_is_as_ambiguous_as_a_401_c7(self, monkeypatch):
        """C7 (e2e matrix): `fmx apps add e2ec7-missing-org/e2ec7-does-not-exist-xyz` printed the
        flat "Repository not found" instead of the auth block. Reproducing the exact command
        (`git ls-remote --heads --tags` with `GIT_TERMINAL_PROMPT=0`/`GIT_ASKPASS=echo`, matching
        this method) against that literal repo gives GitHub's own text below -- no "401"/"403"
        substring at all, just "not found" -- which used to short-circuit straight to the flat
        message before the auth-block branch ever ran."""
        stderr = (
            "remote: Repository not found.\n"
            "fatal: repository 'https://github.com/e2ec7-missing-org/e2ec7-does-not-exist-xyz/' not found"
        )
        calls = _ls_remote_calls(
            monkeypatch,
            {"https://github.com/e2ec7-missing-org/e2ec7-does-not-exist-xyz.git": [(128, "", stderr)]},
        )
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("e2ec7-missing-org/e2ec7-does-not-exist-xyz")

        result = config.validate_repo_exists()

        assert not result.success
        # SSH still skipped here: this plain "not found" earns the auth-BLOCK message, not an
        # SSH attempt -- that SSH-skip decision is unrelated to C7 and stays as B156 left it.
        assert calls == ["https://github.com/e2ec7-missing-org/e2ec7-does-not-exist-xyz.git"]
        assert result.error_message == (
            "e2ec7-does-not-exist-xyz (e2ec7-missing-org/e2ec7-does-not-exist-xyz): "
            "Could not access repository\n"
            "   • HTTPS: refused (repository "
            "'https://github.com/e2ec7-missing-org/e2ec7-does-not-exist-xyz/' not found)\n"
            "   💡 GitHub answers the same for a missing and a private repository: "
            "check the name, or use --github-token / an SSH key"
        )
        assert "Repository not found" not in result.error_message

    def test_a_full_url_repo_never_names_a_method_it_never_tried(self, monkeypatch):
        """A repo given as a bare URL has no Token/SSH alternative at all (`get_auth_methods`
        returns only "Full URL"); the bullet list must not claim HTTPS/SSH were tried when they
        never were."""
        calls = _ls_remote_calls(
            monkeypatch,
            {"https://git.example.com/team/private.git": [(128, "", "remote: 403 Forbidden")]},
        )
        _no_sleep(monkeypatch)
        config = AppConfig.from_string("https://git.example.com/team/private.git")

        result = config.validate_repo_exists()

        assert not result.success
        assert calls == ["https://git.example.com/team/private.git"]
        assert result.error_message == (
            "private (https://git.example.com/team/private.git): Could not access repository\n"
            "   • HTTPS: refused (remote: 403 Forbidden)\n"
            "   💡 If private repo: use --github-token or configure SSH keys"
        )

    def test_a_github_token_never_reaches_the_error_message(self, monkeypatch):
        """git echoes the URL it tried, and the GitHub Token method's URL carries the token."""
        monkeypatch.setattr(
            "frappe_manager.site_manager.bench_config._ls_remote_with_retry",
            lambda cmd, env: (
                False,
                "",
                f"fatal: Authentication failed for '{next(a for a in cmd if 'github.com' in a)}/'",
            ),
        )
        config = AppConfig.from_string("acme/private")

        result = config.validate_repo_exists(github_token="ghp_SECRETTOKEN123")

        assert not result.success
        assert "ghp_SECRETTOKEN123" not in result.error_message


class TestValidateRepoExistsResolvesDefaultBranch:
    """An app given with no explicit ref gets its default branch resolved from the SAME
    `git ls-remote` call that confirms the repo is reachable (`--symref`, no `--heads`/`--tags`
    filter), so `fmx create --dry-run` can show the branch a real create would actually clone,
    with no second network round trip."""

    def test_the_symref_head_line_resolves_the_default_branch(self, monkeypatch):
        stdout = (
            "ref: refs/heads/develop\tHEAD\n"
            "abc123\tHEAD\n"
            "abc123\trefs/heads/develop\n"
            "def456\trefs/heads/version-15\n"
        )
        calls = _ls_remote_calls(monkeypatch, {"https://github.com/frappe/erpnext.git": [(0, stdout, "")]})
        config = AppConfig.from_string("frappe/erpnext")

        result = config.validate_repo_exists()

        assert result.success
        assert calls == ["https://github.com/frappe/erpnext.git"]  # one call, no extra round trip
        assert config.default_branch_hint == "develop"

    def test_an_explicit_ref_never_triggers_default_branch_resolution(self, monkeypatch):
        """The branch is already pinned; nothing is left to resolve, and `default_branch_hint`
        must stay unset so the preview never shows a second, unrelated branch beside it."""
        ok = (0, "abc123\trefs/heads/version-15\n", "")
        _ls_remote_calls(monkeypatch, {"https://github.com/frappe/erpnext.git": [ok]})
        config = AppConfig.from_string("frappe/erpnext:version-15")

        result = config.validate_repo_exists()

        assert result.success
        assert config.default_branch_hint is None

    def test_a_missing_symref_line_leaves_the_hint_unset_rather_than_guess(self, monkeypatch):
        """A remote that answers with no HEAD symref at all must not invent a branch name."""
        _ls_remote_calls(monkeypatch, {"https://github.com/frappe/erpnext.git": [(0, "", "")]})
        config = AppConfig.from_string("frappe/erpnext")

        result = config.validate_repo_exists()

        assert result.success
        assert config.default_branch_hint is None


class TestParseDefaultBranch:
    """Unit coverage for the symref-line parser itself, isolated from any subprocess."""

    def test_extracts_the_branch_name_off_a_symref_head_line(self):
        assert _parse_default_branch("ref: refs/heads/develop\tHEAD\nabc\tHEAD\n") == "develop"

    def test_a_branch_name_containing_a_slash_is_kept_whole(self):
        assert _parse_default_branch("ref: refs/heads/release/v2\tHEAD\n") == "release/v2"

    def test_no_symref_line_returns_none(self):
        assert _parse_default_branch("abc123\trefs/heads/main\n") is None

    def test_empty_output_returns_none(self):
        assert _parse_default_branch("") is None


class TestAppConfigToTomlDoc:
    """`app_config_to_toml_doc`/`apps_list_to_toml_array`: the `fmx create --dry-run`-only
    renderer of the `[[apps]]` entries a real create would write, were the table not read-only."""

    def test_a_plain_app_with_no_ref_and_no_hint_carries_no_ref_key(self):
        app = AppConfig.from_string("erpnext")

        doc = app_config_to_toml_doc(app)

        assert dict(doc) == {
            "name": "erpnext",
            "repo": "frappe/erpnext",
            "shallow_clone": True,
            "symlink": False,
        }

    def test_an_explicit_ref_is_shown_verbatim(self):
        app = AppConfig.from_string("erpnext:version-15")

        doc = app_config_to_toml_doc(app)

        assert doc["ref"] == "version-15"

    def test_a_resolved_default_branch_fills_in_ref_right_after_repo(self):
        app = AppConfig.from_string("erpnext")
        app.default_branch_hint = "develop"

        doc = app_config_to_toml_doc(app)

        assert doc["ref"] == "develop"
        assert list(doc.keys()).index("ref") == list(doc.keys()).index("repo") + 1

    def test_default_branch_hint_never_appears_as_its_own_key(self):
        """It only ever substitutes for `ref`; it is `exclude=True` on the model for exactly
        this reason."""
        app = AppConfig.from_string("erpnext")
        app.default_branch_hint = "develop"

        doc = app_config_to_toml_doc(app)

        assert "default_branch_hint" not in doc

    def test_an_explicit_ref_wins_over_a_stray_default_branch_hint(self):
        app = AppConfig.from_string("erpnext:version-15")
        app.default_branch_hint = "develop"  # should never be set together, but ref must still win

        doc = app_config_to_toml_doc(app)

        assert doc["ref"] == "version-15"

    def test_a_resolved_repo_url_appears(self):
        app = AppConfig.from_string("erpnext")
        app.repo_url = "https://github.com/frappe/erpnext.git"

        doc = app_config_to_toml_doc(app)

        assert doc["repo_url"] == "https://github.com/frappe/erpnext.git"

    def test_a_monorepo_subdir_app_shows_its_subdir_path(self):
        app = AppConfig.from_string("frappe/frappe:version-15#apps/frappe")

        doc = app_config_to_toml_doc(app)

        assert doc["subdir_path"] == "apps/frappe"

    def test_apps_list_to_toml_array_keeps_order(self):
        apps = [AppConfig.from_string("frappe"), AppConfig.from_string("erpnext"), AppConfig.from_string("hrms")]

        array = apps_list_to_toml_array(apps)

        assert [dict(entry)["name"] for entry in array] == ["frappe", "erpnext", "hrms"]
