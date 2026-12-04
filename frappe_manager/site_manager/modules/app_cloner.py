"""
AppCloner - Parallel Git Cloning Module

This module handles parallel cloning of Frappe apps with multi-auth fallback.
Runs on the host machine (not in container) to access SSH keys and avoid Docker overhead.

Key Features:
- Parallel cloning using ThreadPoolExecutor (2-3x faster)
- Smart auth prioritization: Token first when provided, HTTPS fallback
- Support for subdirectory apps (monorepos)
- Shallow clones for speed (--depth 1)
- Repository validation before cloning
"""

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.logger import ctx_submit, get_logger
from frappe_manager.output_manager import OutputHandler
from frappe_manager.site_manager.bench_config import AppConfig, extract_app_python_module_name
from frappe_manager.utils.helpers import redact_credentials_in_text, strip_url_credentials

# B156: an HTTPS clone reset mid-transfer was never retried -- it fell straight through to SSH
# (no key configured) and the operator saw an opaque python-env install failure instead of "the
# network dropped the HTTPS clone". A small bounded retry absorbs a single bad connection without
# retrying a clone that will never succeed (bad credentials, repo doesn't exist).
_CLONE_MAX_ATTEMPTS = 3
_CLONE_RETRY_BACKOFF_SECONDS = 2.0

# Substrings (matched case-insensitively against the raised error's text) that mark a clone
# failure as transient -- worth retrying -- versus permanent.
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


def _is_transient_clone_error(error: BaseException) -> bool:
    text = str(error).lower()
    if any(pattern in text for pattern in _TRANSIENT_CLONE_ERROR_PATTERNS):
        return True
    return bool(_HTTP_5XX_RE.search(text))


def _is_auth_clone_error(error: BaseException) -> bool:
    text = str(error).lower()
    return any(pattern in text for pattern in _AUTH_CLONE_ERROR_PATTERNS)


def _clone_error_reason(text: str) -> str:
    """git's own failure line (``fatal: ...`` or ``error: ...``) out of GitPython's multi-line
    ``Cmd('git') failed ... cmdline: ... stderr: '...'`` dump, which is unreadable on one line.

    GitPython wraps the real reason inside its own ``stderr: '...'`` line rather than starting
    the line with it, so this searches for ``fatal:``/``error:`` anywhere in each line, and trims
    only GitPython's own closing quote -- not one git's own message may legitimately end with.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for prefix in ("fatal:", "error:"):
        for line in lines:
            idx = line.find(prefix)
            if idx != -1:
                reason = line[idx + len(prefix) :].strip()
                return reason[:-1] if reason.endswith("'") else reason
    last = lines[-1] if lines else text
    return last[:-1] if last.endswith("'") else last


def _clone_failure_detail(error: Exception) -> str:
    """The reason to show the operator for a failed clone attempt, with ``(after N attempts)``
    appended when `_git_clone_with_retry` actually exhausted its retries on a transient error."""
    reason = _clone_error_reason(redact_credentials_in_text(str(error)))
    if _is_transient_clone_error(error):
        reason += f" (after {_CLONE_MAX_ATTEMPTS} attempts)"
    return reason


class AppClonerError(FrappeManagerException):
    """Custom exception for app cloning errors."""


class AppCloner:
    """
    Handles parallel Git cloning with authentication fallback.

    Runs on HOST MACHINE (not in container) to:
    - Access SSH keys (~/.ssh/)
    - Avoid Docker overhead
    - Enable parallel operations

    Authentication priority:
    1. HTTPS (public repos)
    2. GitHub token (private repos with --github-token)
    3. SSH (private repos with SSH keys configured)
    """

    def __init__(
        self,
        apps_dir: Path,
        github_token: str | None = None,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize AppCloner.

        Args:
            apps_dir: Path to bench apps directory (e.g., /benches/mybench/workspace/frappe-bench/apps)
            github_token: Optional GitHub personal access token for private repos
            output_handler: Optional output handler for progress updates
        """
        self.logger = get_logger(component="app_cloner")
        self.apps_dir = Path(apps_dir)
        self.github_token = github_token
        self.output = output_handler
        # Apps whose directory already existed. The caller's count must not call these clones.
        self.skipped_apps: list[str] = []

        self.apps_dir.mkdir(parents=True, exist_ok=True)

    def clone_apps_parallel(self, apps: list[AppConfig], max_workers: int = 5) -> dict[str, Path]:
        """
        Clone multiple apps in parallel.

        Optimizes for monorepos: If multiple apps come from the same repo+ref with
        subdirectories, the monorepo is cloned once and shared.

        Args:
            apps: List of AppConfig objects to clone
            max_workers: Maximum number of parallel workers (default: 5)

        Returns:
            Dict mapping app_name to clone_path

        Raises:
            AppClonerError: If any clone operation fails
        """
        if not apps:
            return {}

        self.logger.info(f"Starting parallel clone of {len(apps)} apps")

        monorepo_groups = {}
        standalone_apps = []

        for app in apps:
            if app.subdir_path:
                key = f"{app.repo}:{app.ref or 'default'}"
                if key not in monorepo_groups:
                    monorepo_groups[key] = []
                monorepo_groups[key].append(app)
            else:
                standalone_apps.append(app)

        cloned_apps = {}
        failed_apps = []

        if standalone_apps:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_app = {ctx_submit(executor, self._clone_app, app): app for app in standalone_apps}

                for future in as_completed(future_to_app):
                    app = future_to_app[future]
                    try:
                        app_name, clone_path, freshly_cloned = future.result()
                        cloned_apps[app_name] = clone_path
                        verb = "Cloned" if freshly_cloned else "Reused existing"
                        if not freshly_cloned:
                            self.skipped_apps.append(app_name)
                        self.logger.info(f"{verb} {app_name} at {clone_path}")
                    except Exception as e:
                        failed_apps.append((app.name, str(e)))
                        self.logger.error(f"Failed to clone {app.name}: {e}")

        # Handle monorepo groups (sequential per group, but parallel within group extraction)
        for repo_key, group_apps in monorepo_groups.items():
            try:
                self.logger.info(f"Processing monorepo {repo_key} with {len(group_apps)} apps")
                monorepo_results = self._clone_monorepo_apps(group_apps)
                cloned_apps.update(monorepo_results)
            except Exception as e:
                failed_apps.append((repo_key, str(e)))
                for app in group_apps:
                    self.logger.error(f"Failed to clone {app.name} from monorepo: {e}")

        if failed_apps:
            error_msg = "\n".join(error for _name, error in failed_apps)
            raise AppClonerError(error_msg)

        return cloned_apps

    def _clone_monorepo_apps(self, apps: list[AppConfig]) -> dict[str, Path]:
        """
        Clone multiple apps from the same monorepo efficiently.

        Strategy:
        1. Clone the monorepo once to a temporary location
        2. Extract each subdirectory to its respective app directory
        3. Clean up the shared monorepo clone

        Args:
            apps: List of AppConfig objects from the same repo

        Returns:
            Dict mapping app_name to clone_path
        """
        import shutil

        if not apps:
            return {}

        first_app = apps[0]
        repo_name = first_app.repo.replace("/", "_")

        shared_clone_path = self.apps_dir / f".tmp_monorepo_{repo_name}"

        if shared_clone_path.exists():
            shutil.rmtree(shared_clone_path)

        self.logger.info(f"Cloning shared monorepo {first_app.repo} to {shared_clone_path}")

        auth_methods = self._get_auth_methods(first_app)
        cloned = False
        last_error: Exception | None = None
        https_error: Exception | None = None
        https_url: str | None = None

        for method_name, repo_url in auth_methods:
            if method_name == "SSH" and not (https_error is not None and _is_auth_clone_error(https_error)):
                # B156: HTTPS failing is not a credentials problem by itself; trying SSH (which
                # usually has no key configured) only swapped a clear network error for a
                # confusing "Host key verification failed" that hid the real HTTPS cause.
                self.logger.debug(
                    f"Skipping SSH for monorepo {first_app.repo}: HTTPS did not fail for an auth reason",
                )
                continue

            try:
                self.logger.debug(f"Trying {method_name} for monorepo {first_app.repo}")
                self._git_clone_with_retry(repo_url, shared_clone_path, first_app)
                self.logger.info(f"Successfully cloned monorepo using {method_name}")
                cloned = True
                break
            except Exception as e:
                last_error = e
                if method_name == "HTTPS":
                    https_error = e
                    https_url = repo_url
                self.logger.debug(f"{method_name} failed for monorepo: {redact_credentials_in_text(str(e))}")
                if shared_clone_path.exists():
                    shutil.rmtree(shared_clone_path)
                continue

        if not cloned:
            primary_error = https_error if https_error is not None else last_error
            display_url = strip_url_credentials(https_url) if https_url else first_app.repo
            detail = _clone_failure_detail(primary_error) if primary_error is not None else "unknown error"
            raise Exception(
                "\n".join(f"could not clone {app.name} from {display_url}: {detail}" for app in apps),
            )

        result = {}

        for app in apps:
            try:
                temp_app_path = self.apps_dir / app.name

                if temp_app_path.exists():
                    self.logger.info(f"App {app.name} already exists, skipping")
                    result[app.name] = temp_app_path
                    continue

                subdir_path = shared_clone_path / (app.subdir_path or "")

                if not subdir_path.exists():
                    raise Exception(
                        f"Subdirectory '{app.subdir_path}' not found in monorepo. "
                        f"Available: {[d.name for d in shared_clone_path.iterdir() if d.is_dir() and not d.name.startswith('.')]}",
                    )

                self.logger.info(f"Extracting {app.name} from {app.subdir_path}")
                shutil.copytree(subdir_path, temp_app_path, symlinks=True)

                actual_app_name = extract_app_python_module_name(temp_app_path)

                if actual_app_name != app.name:
                    final_app_path = self.apps_dir / actual_app_name
                    if final_app_path.exists():
                        self.logger.warning(
                            f"App directory {actual_app_name} already exists. Using subdirectory name instead.",
                        )
                        actual_app_name = app.name
                        final_app_path = temp_app_path
                    else:
                        self.logger.info(
                            f"Renaming app directory from '{app.name}' to '{actual_app_name}' (Python module name)",
                        )
                        shutil.move(str(temp_app_path), str(final_app_path))
                else:
                    final_app_path = temp_app_path

                app.name = actual_app_name
                result[actual_app_name] = final_app_path

                if self.output:
                    self.output.info(f"Extracted {actual_app_name}")

            except Exception as e:
                self.logger.error(f"Failed to extract {app.name}: {e}")
                raise

        if shared_clone_path.exists():
            self.logger.debug(f"Cleaning up shared monorepo at {shared_clone_path}")
            shutil.rmtree(shared_clone_path)

        return result

    def _clone_app(self, app: AppConfig) -> tuple[str, Path, bool]:
        """
        Clone a single standalone app (non-subdirectory) with authentication fallback.

        NOTE: This method should ONLY be called for standalone apps (app.subdir_path is None).
        Subdirectory apps are handled by _clone_monorepo_apps() for efficiency.

        If app.repo_url is set (by AppConfig.validate_repository), it will be used directly
        without trying other authentication methods. This avoids redundant auth attempts.

        Args:
            app: AppConfig object with repo details (must NOT have subdir_path)

        Returns:
            Tuple of (app_name, clone_path)

        Raises:
            Exception: If all authentication methods fail
        """
        if app.subdir_path:
            raise ValueError(
                f"_clone_app() called with subdirectory app {app.name}. "
                "Subdirectory apps must be handled by _clone_monorepo_apps().",
            )

        clone_path = self.apps_dir / app.name

        if clone_path.exists():
            # Reported as a SKIP, not a clone: the caller used to print "Cloned X" and count it,
            # so a stale directory on the wrong branch was announced as a fresh checkout.
            self.logger.info(f"App {app.name} already exists at {clone_path}, skipping")
            return (app.name, clone_path, False)

        auth_methods = self._get_auth_methods(app)
        last_error = None
        https_error: Exception | None = None
        https_url: str | None = None
        from git import GitCommandError

        for method_name, repo_url in auth_methods:
            if method_name == "SSH" and not (https_error is not None and _is_auth_clone_error(https_error)):
                # B156: HTTPS failing is not a credentials problem by itself; trying SSH (which
                # usually has no key configured) only swapped a clear network error for a
                # confusing "Host key verification failed" that hid the real HTTPS cause.
                self.logger.debug(f"Skipping SSH for {app.name}: HTTPS did not fail for an auth reason")
                continue

            try:
                self.logger.debug(f"Trying {method_name} for {app.name}: {strip_url_credentials(repo_url)}")
                self._git_clone_with_retry(repo_url, clone_path, app)
                self.logger.info(f"Successfully cloned {app.name} using {method_name}")
                # File-only until now, while "which branch did I actually get, and did my token
                # or my SSH key fetch it?" is the first question when a private-repo clone picks
                # the wrong credential.
                if self.output:
                    ref = f" at {app.ref}" if getattr(app, "ref", None) else ""
                    self.output.info(f"Cloned {app.name}{ref} via {method_name}")

                actual_app_name = extract_app_python_module_name(clone_path)

                if actual_app_name != app.name:
                    final_path = self.apps_dir / actual_app_name
                    if final_path.exists():
                        self.logger.warning(f"App directory {actual_app_name} already exists. Using repo name instead.")
                        actual_app_name = app.name
                        final_path = clone_path
                    else:
                        self.logger.info(
                            f"Renaming app directory from '{app.name}' to '{actual_app_name}' (Python module name)",
                        )
                        import shutil

                        shutil.move(str(clone_path), str(final_path))
                        clone_path = final_path

                app.name = actual_app_name

                return (actual_app_name, clone_path, True)

            except (GitCommandError, Exception) as e:
                last_error = e
                if method_name == "HTTPS":
                    https_error = e
                    https_url = repo_url
                self.logger.debug(f"{method_name} failed for {app.name}: {redact_credentials_in_text(str(e))}")
                if clone_path.exists():
                    import shutil

                    shutil.rmtree(clone_path)
                continue

        primary_error = https_error if https_error is not None else last_error
        display_url = strip_url_credentials(https_url) if https_url else app.repo
        raise Exception(f"could not clone {app.name} from {display_url}: {_clone_failure_detail(primary_error)}")

    def _get_auth_methods(self, app: AppConfig) -> list[tuple[str, str]]:
        """
        Get list of authentication methods to try in order.

        Delegates to AppConfig.get_auth_methods() for consistency with validation.
        Priority order:
        - With token: Token → HTTPS → SSH
        - Without token: HTTPS → SSH

        Returns:
            List of (method_name, repo_url) tuples
        """
        return app.get_auth_methods(github_token=self.github_token)

    def _git_clone_with_retry(self, repo_url: str, clone_path: Path, app: AppConfig) -> None:
        """Retry `_git_clone` a bounded number of times, but only for errors
        `_is_transient_clone_error` recognises -- a reset or timeout mid-transfer is worth one
        more attempt; bad credentials or a missing repository would just fail the same way
        again, slower.
        """
        last_error: Exception | None = None

        for attempt in range(1, _CLONE_MAX_ATTEMPTS + 1):
            try:
                self._git_clone(repo_url, clone_path, app)
                return
            except Exception as e:
                last_error = e
                if clone_path.exists():
                    import shutil

                    shutil.rmtree(clone_path)
                if attempt >= _CLONE_MAX_ATTEMPTS or not _is_transient_clone_error(e):
                    raise
                backoff = _CLONE_RETRY_BACKOFF_SECONDS * attempt
                self.logger.debug(
                    f"Transient clone error for {app.name} (attempt {attempt}/{_CLONE_MAX_ATTEMPTS}): "
                    f"{redact_credentials_in_text(str(e))}; retrying in {backoff:.0f}s",
                )
                time.sleep(backoff)

        if last_error is not None:
            raise last_error

    def _git_clone(self, repo_url: str, clone_path: Path, app: AppConfig) -> None:
        """
        Execute git clone operation.

        Args:
            repo_url: Git repository URL
            clone_path: Destination path for clone
            app: AppConfig object with clone options
        """
        from git import Repo

        clone_kwargs = {
            "branch": app.ref if app.ref and not app.is_commit else None,
            "depth": 1 if app.shallow_clone and not app.is_commit else None,
        }

        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ASKPASS"] = "echo"
        clone_kwargs["env"] = env

        clone_kwargs = {k: v for k, v in clone_kwargs.items() if v is not None}

        clone_type = "shallow" if clone_kwargs.get("depth") == 1 else "full"
        ref_info = f" (ref: {app.ref})" if app.ref else ""
        # The URL may carry the token; the log must not.
        self.logger.debug(f"Cloning {app.name} from {strip_url_credentials(repo_url)}{ref_info} [{clone_type} clone]")

        repo = Repo.clone_from(repo_url, clone_path, **clone_kwargs)

        # git records the URL it cloned FROM as the remote, so a token-bearing URL leaves the
        # credential sitting in apps/<app>/.git/config forever -- outliving the command by any
        # amount, readable by anything that can read the bench, and copied into every image baked
        # from that workspace. Rewritten to the credential-free form immediately after the clone.
        clean_url = strip_url_credentials(repo_url)
        if clean_url != repo_url:
            repo.remote().set_url(clean_url)

        if app.is_commit:
            self.logger.debug(f"Checking out commit {app.ref} for {app.name}")
            repo.git.checkout(app.ref)
