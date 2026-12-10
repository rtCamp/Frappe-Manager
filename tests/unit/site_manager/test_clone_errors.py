"""Unit tests for the git-failure classification shared by `AppCloner` and
`AppConfig.validate_repo_exists` (B158): transient/connect/auth buckets must not overlap, and
the reason/retry-count extraction must behave the same regardless of which caller feeds it."""

from frappe_manager.site_manager.clone_errors import (
    _clone_error_reason,
    _clone_failure_detail,
    _is_auth_clone_error,
    _is_connect_clone_error,
    _is_transient_clone_error,
)


class TestIsTransientCloneError:
    def test_matches_connection_reset(self):
        assert _is_transient_clone_error("fatal: Connection reset by peer")

    def test_matches_timeout(self):
        assert _is_transient_clone_error("fatal: unable to access '...': Operation timed out after 10042 milliseconds")

    def test_matches_a_5xx_status(self):
        assert _is_transient_clone_error("The requested URL returned error: 503")

    def test_matches_early_eof(self):
        assert _is_transient_clone_error("fatal: early EOF")

    def test_does_not_match_a_connect_phase_failure(self):
        """Deliberate: a blackholed connect takes minutes per attempt, so it is never retried."""
        assert not _is_transient_clone_error("ssh: connect to host github.com port 22: Connection refused")

    def test_does_not_match_an_unanswered_preflight(self):
        """C7: our own 10s watchdog firing is a connect-phase failure, so it is never retried
        either, unlike a timeout git itself reports mid-transfer."""
        assert not _is_transient_clone_error("No response from repository within 10s (connect issue?)")

    def test_does_not_match_an_auth_failure(self):
        assert not _is_transient_clone_error("fatal: Authentication failed for 'https://github.com/x/y.git/'")

    def test_does_not_match_repository_not_found(self):
        assert not _is_transient_clone_error("fatal: repository 'https://github.com/x/y.git/' not found")


class TestIsConnectCloneError:
    def test_matches_connection_refused(self):
        assert _is_connect_clone_error("ssh: connect to host github.com port 22: Connection refused")

    def test_matches_could_not_resolve_host(self):
        assert _is_connect_clone_error("fatal: Could not resolve host: github.com")

    def test_does_not_match_a_git_reported_mid_transfer_timeout(self):
        """A mid-transfer timeout git itself reports is classified as transient so it can still
        be retried; a connect failure never is."""
        assert not _is_connect_clone_error("fatal: unable to access '...': Operation timed out after 10042 milliseconds")

    def test_matches_an_unanswered_preflight(self):
        """C7: our own 10s watchdog firing is a connect-phase failure, not a mid-transfer stall."""
        assert _is_connect_clone_error("No response from repository within 10s (connect issue?)")

    def test_does_not_match_an_auth_failure(self):
        assert not _is_connect_clone_error("fatal: Authentication failed for 'https://github.com/x/y.git/'")


class TestIsAuthCloneError:
    def test_matches_authentication_failed(self):
        assert _is_auth_clone_error("fatal: Authentication failed for 'https://github.com/x/y.git/'")

    def test_matches_permission_denied(self):
        assert _is_auth_clone_error("git@github.com: Permission denied (publickey).")

    def test_matches_403(self):
        assert _is_auth_clone_error("The requested URL returned error: 403")

    def test_does_not_match_repository_not_found(self):
        """GitHub answers an anonymous probe of a private repo with 'not found', never a 401/403 --
        this must stay out of the auth bucket or SSH would be tried on every private repo."""
        assert not _is_auth_clone_error("remote: Repository not found.\nfatal: repository '...' not found")

    def test_does_not_match_a_network_failure(self):
        assert not _is_auth_clone_error("ssh: connect to host github.com port 22: Connection refused")


class TestCloneErrorReason:
    def test_extracts_the_fatal_line_out_of_a_gitpython_dump(self):
        text = (
            "Cmd('git') failed due to: exit code(128)\n"
            "  cmdline: git clone https://github.com/x/y.git\n"
            "  stderr: 'fatal: Authentication failed for 'https://github.com/x/y.git/''"
        )
        assert _clone_error_reason(text) == "Authentication failed for 'https://github.com/x/y.git/'"

    def test_falls_back_to_the_last_line_with_no_fatal_or_error_prefix(self):
        assert _clone_error_reason("ssh: connect to host github.com port 22: Connection refused") == (
            "ssh: connect to host github.com port 22: Connection refused"
        )


class TestCloneFailureDetail:
    def test_appends_attempt_count_only_for_a_transient_reason(self):
        assert _clone_failure_detail("fatal: Connection reset by peer") == "Connection reset by peer (after 3 attempts)"

    def test_does_not_append_attempt_count_for_a_permanent_reason(self):
        assert _clone_failure_detail("git@github.com: Permission denied (publickey).") == (
            "git@github.com: Permission denied (publickey)."
        )
