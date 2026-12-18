"""
Classification of git failures (`git clone` and `git ls-remote` alike) shared by `AppCloner`
(site_manager/modules/app_cloner.py) and `AppConfig.validate_repo_exists`
(site_manager/bench_config.py)'s repo-existence preflight, so the two agree on what counts as
transient, a network failure, or an auth failure instead of drifting apart (B158).
"""

import re

from frappe_manager.utils.helpers import redact_credentials_in_text

# B156: an HTTPS clone reset mid-transfer was never retried -- it fell straight through to SSH
# (no key configured) and the operator saw an opaque python-env install failure instead of "the
# network dropped the HTTPS clone". A small bounded retry absorbs a single bad connection without
# retrying a clone that will never succeed (bad credentials, repo doesn't exist). B158's
# `git ls-remote` preflight reuses this same bound rather than inventing its own, so a blip there
# gets exactly as many chances as the clone that follows it.
_CLONE_MAX_ATTEMPTS = 3
_CLONE_RETRY_BACKOFF_SECONDS = 2.0

# Substrings (matched case-insensitively against the raised error's text) that mark a clone
# failure as transient -- worth retrying -- versus permanent. Connect-phase failures ("Failed to
# connect", "Connection refused", "Could not resolve host") are deliberately absent: a blackholed
# connect takes ~135 s per attempt (measured), so three attempts cost minutes for the same answer.
_TRANSIENT_CLONE_ERROR_PATTERNS = (
    "connection reset",
    "connection timed out",
    "timed out",
    "timeout",
    "early eof",
    "unexpected eof",
    "the remote end hung up unexpectedly",
    "rpc failed",
)
_HTTP_5XX_RE = re.compile(r"\b5\d{2}\b")

# Substrings that mark a failure as connect-phase: DNS/TCP never reached the remote at all, so
# there is no repository answer and no credential to blame. B158: these (and an exhausted
# transient timeout) are reported as a plain NETWORK failure -- "could not reach <url>" -- never
# with the private-repo/token/SSH-key suggestion that belongs to an auth failure.
_CONNECT_CLONE_ERROR_PATTERNS = (
    "failed to connect",
    "connection refused",
    "could not resolve host",
    "network is unreachable",
    "no route to host",
    # C7: `_ls_remote_with_retry`'s own 10s watchdog firing (`subprocess.TimeoutExpired`) means
    # git never got a response at all -- the same "never reached the remote" situation as the
    # patterns above, just caught by us instead of by git. A real git-reported "timed out"/
    # "timeout" (a response, then a stall mid-transfer) stays in the transient bucket below and
    # still gets retried.
    "no response from repository",
)

# Substrings that mark a failure as credentials/permission related. SSH is only worth trying
# after one of these -- not after a missing repository or a network blip, which SSH would just
# fail at too, slower and with a more confusing message.
_AUTH_CLONE_ERROR_PATTERNS = (
    "authentication failed",
    "could not read username",
    "could not read password",
    "permission denied",
    "access denied",
    " 403",
    " 401",
)


def _is_transient_clone_error(error: BaseException | str) -> bool:
    text = str(error).lower()
    if any(pattern in text for pattern in _TRANSIENT_CLONE_ERROR_PATTERNS):
        return True
    return bool(_HTTP_5XX_RE.search(text))


def _is_connect_clone_error(error: BaseException | str) -> bool:
    text = str(error).lower()
    return any(pattern in text for pattern in _CONNECT_CLONE_ERROR_PATTERNS)


def _is_auth_clone_error(error: BaseException | str) -> bool:
    text = str(error).lower()
    return any(pattern in text for pattern in _AUTH_CLONE_ERROR_PATTERNS)


def _clone_error_reason(text: str) -> str:
    """git's own failure line (``fatal: ...`` or ``error: ...``) out of GitPython's multi-line
    ``Cmd('git') failed ... cmdline: ... stderr: '...'`` dump, which is unreadable on one line.

    GitPython wraps the real reason inside its own ``stderr: '...'`` line rather than starting
    the line with it, so this searches for ``fatal:``/``error:`` anywhere in each line, and trims
    only GitPython's own closing quote -- not one git's own message may legitimately end with.
    """
    def _trim_wrap(reason: str) -> str:
        # An odd quote count means the last quote is GitPython's closing wrap, not git's own.
        return reason[:-1] if reason.endswith("'") and reason.count("'") % 2 == 1 else reason

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for prefix in ("fatal:", "error:"):
        for line in lines:
            idx = line.find(prefix)
            if idx != -1:
                return _trim_wrap(line[idx + len(prefix) :].strip())
    return _trim_wrap(lines[-1] if lines else text)


def _clone_failure_detail(error: BaseException | str) -> str:
    """The reason to show the operator for a failed clone/validation attempt, with
    ``(after N attempts)`` appended when the retry loop actually exhausted its retries on a
    transient error."""
    reason = _clone_error_reason(redact_credentials_in_text(str(error)))
    if _is_transient_clone_error(error):
        reason += f" (after {_CLONE_MAX_ATTEMPTS} attempts)"
    return reason
