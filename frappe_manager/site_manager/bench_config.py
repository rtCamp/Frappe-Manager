import json
import os
import re
import subprocess
import time
from collections.abc import Collection, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any, Literal

import tomlkit
from packaging.version import InvalidVersion
from packaging.version import Version as PackagingVersion
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from tomlkit.items import Array as TOMLArray

from frappe_manager import COMMON_SITE_CONFIG_FILE
from frappe_manager.site_manager.clone_errors import (
    _CLONE_MAX_ATTEMPTS,
    _CLONE_RETRY_BACKOFF_SECONDS,
    _clone_error_reason,
    _clone_failure_detail,
    _is_auth_clone_error,
    _is_connect_clone_error,
    _is_transient_clone_error,
)
from frappe_manager.ssl_manager import LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.certificate import SSLCertificate
from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig
from frappe_manager.ssl_manager.letsencrypt_certificate import CERTIFICATE_ADAPTER
from frappe_manager.utils import toml_document
from frappe_manager.utils.config_keys import (
    coerce_enum_repr,
    collect_unknown_keys,
    unwrap_enum_for_toml,
    unwrap_toml_value,
)
from frappe_manager.utils.helpers import (
    ImageRef,
    get_bench_connection_config,
    get_container_name_prefix,
    get_current_fm_version,
    redact_credentials_in_text,
    strip_url_credentials,
)
from frappe_manager.utils.site import host_bench_dir


def extract_app_python_module_name(app_path: Path) -> str:
    """
    Extract Python module name from pyproject.toml or hooks.py.

    This is critical for subdirectory apps where the directory name may not match
    the Python module name. For example:
    - Directory: frappe-consent-management (with dashes)
    - Python module: frappe_consent_management (with underscores)

    Priority order:
    1. pyproject.toml [project] name field
    2. hooks.py app_name variable
    3. Fallback to directory name

    Args:
        app_path: Path to the app directory

    Returns:
        Python module name (e.g., "frappe_consent_management")
    """
    pyproject = app_path / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomlkit.parse(pyproject.read_text())
            if "project" in data and "name" in data["project"]:
                return data["project"]["name"]
        except Exception:
            pass

    hooks_files = list(app_path.glob("*/hooks.py"))

    top_level_hooks = [f for f in hooks_files if len(f.relative_to(app_path).parts) == 2]

    if top_level_hooks:
        try:
            hooks_py = top_level_hooks[0]
            content = hooks_py.read_text()
            match = re.search(r'app_name\s*=\s*["\']([^"\']+)["\']', content)
            if match:
                return match.group(1)
        except Exception:
            pass

    return app_path.name


def _ls_remote_with_retry(cmd: list[str], env: dict[str, str]) -> tuple[bool, str, str]:
    """Run one `git ls-remote` auth-method attempt, retrying a transient failure git itself
    reports (reset, timeout, 5xx, early EOF) up to `_CLONE_MAX_ATTEMPTS` times with the same
    backoff `AppCloner._git_clone_with_retry` uses, so a blip during validation gets exactly as
    many chances as the clone that follows it (B158). A connect-phase failure never matches
    `_is_transient_clone_error` and so gets no extra attempt: it is a NETWORK failure, not a
    repository fact that might change in 2s. `FileNotFoundError` (no `git` binary) is not caught
    here -- it would fail identically on every attempt and every method, so the caller lets it
    propagate straight out instead of retrying or trying SSH after it.

    C7: this process's own 10s watchdog firing (`subprocess.TimeoutExpired`) means git never got
    a response at all -- a connect-phase failure, same bucket as `_CONNECT_CLONE_ERROR_PATTERNS`,
    just caught here instead of by git -- so it is returned straight away, never retried, unlike
    a timeout git itself reports mid-transfer (a response did arrive, then it stalled).

    Returns (success, stdout, error_text); error_text is "" on success.
    """
    error_text = ""
    for attempt in range(1, _CLONE_MAX_ATTEMPTS + 1):
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)
        except subprocess.TimeoutExpired:
            return False, "", "No response from repository within 10s (connect issue?)"

        if result.returncode == 0:
            return True, result.stdout, ""
        error_text = result.stderr.strip()

        if attempt >= _CLONE_MAX_ATTEMPTS or not _is_transient_clone_error(error_text):
            return False, "", error_text
        time.sleep(_CLONE_RETRY_BACKOFF_SECONDS * attempt)

    return False, "", error_text


_SYMREF_HEAD_RE = re.compile(r"^ref:\s+refs/heads/(\S+)\tHEAD$", re.MULTILINE)


def _parse_default_branch(ls_remote_output: str) -> str | None:
    """Pull the branch name off a `git ls-remote --symref` HEAD line
    (``ref: refs/heads/<name>\\tHEAD``). None when the line is absent -- an unreachable remote,
    or one answering with no HEAD at all -- so the caller leaves `ref` out rather than guess."""
    match = _SYMREF_HEAD_RE.search(ls_remote_output)
    return match.group(1) if match else None


def extract_python_version_requirement(frappe_app_path: Path) -> str | None:
    """
    Extract Python version requirement from frappe app's pyproject.toml.

    Reads the [project] requires-python field or [tool.poetry.dependencies] python field.

    Args:
        frappe_app_path: Path to the frappe app directory

    Returns:
        Python version requirement string (e.g., ">=3.10,<3.14") or None if not found
    """
    pyproject = frappe_app_path / "pyproject.toml"
    if not pyproject.exists():
        return None

    try:
        data = tomlkit.parse(pyproject.read_text())

        if "project" in data and "requires-python" in data["project"]:
            return str(data["project"]["requires-python"])

        if "tool" in data and "poetry" in data["tool"]:
            if "dependencies" in data["tool"]["poetry"]:
                if "python" in data["tool"]["poetry"]["dependencies"]:
                    python_dep = data["tool"]["poetry"]["dependencies"]["python"]
                    if isinstance(python_dep, str):
                        return python_dep
                    if isinstance(python_dep, dict) and "version" in python_dep:
                        return str(python_dep["version"])

        return None
    except Exception:
        return None


def extract_node_version_requirement(frappe_app_path: Path) -> str | None:
    """
    Extract Node version requirement from frappe app's package.json.

    Reads the engines.node field.

    Args:
        frappe_app_path: Path to the frappe app directory

    Returns:
        Node version requirement string (e.g., ">=18") or None if not found
    """
    package_json = frappe_app_path / "package.json"
    if not package_json.exists():
        return None

    try:
        import json

        data = json.loads(package_json.read_text())

        if "engines" in data and "node" in data["engines"]:
            return str(data["engines"]["node"])

        return None
    except Exception:
        return None


def _search_version_digits(version_requirement: str | None, pattern: str) -> re.Match[str] | None:
    """
    Shared scaffold for the runtime version parsers.

    Rejects empty input, strips whitespace and a leading poetry/npm caret (^3.11 -> 3.11),
    then searches `pattern` anywhere in what is left. Anything that goes wrong -- including
    a non-string argument -- is reported as "no match" rather than raised, which is what
    both callers want from a best-effort parse of a user-editable field.

    Args:
        version_requirement: Version requirement string, or None
        pattern: Regex applied to the cleaned requirement string

    Returns:
        The first match, or None if there is nothing to parse
    """
    if not version_requirement:
        return None

    try:
        version_str = version_requirement.strip()

        if version_str.startswith("^"):
            version_str = version_str[1:]

        return re.search(pattern, version_str)
    except Exception:
        return None


def parse_python_version_for_runtime(version_requirement: str | None) -> str | None:
    """
    Parse Python version requirement string to extract a usable Python version.

    Handles various formats:
    - ">=3.10,<3.14" -> "3.10"
    - ">=3.14,<3.15" -> "3.14"
    - "^3.11" -> "3.11"
    - "3.11" -> "3.11"
    - "3.10.5" -> "3.10"

    Strategy: Extract the minimum compatible version for maximum compatibility.

    Args:
        version_requirement: Version requirement string from pyproject.toml

    Returns:
        Python version string suitable for UV (e.g., "3.10", "3.14")
        Returns None if parsing fails
    """
    # Match patterns like: >=3.10, 3.10.5, 3.10
    match = _search_version_digits(version_requirement, r"(\d+)\.(\d+)(?:\.\d+)?")
    if match:
        major = match.group(1)
        minor = match.group(2)
        return f"{major}.{minor}"

    return None


def parse_node_version_for_runtime(version_requirement: str | None) -> str | None:
    """
    Parse Node version requirement string to extract a usable Node version.

    Handles various formats:
    - ">=18" -> "18"
    - ">=24" -> "24"
    - "^18.0.0" -> "18"
    - "18.x" -> "18"
    - "18.12.0" -> "18"

    Strategy: Extract the major version for fnm compatibility.

    Args:
        version_requirement: Version requirement string from package.json

    Returns:
        Node major version string suitable for fnm (e.g., "18", "24")
        Returns None if parsing fails
    """
    # Match only the major version number: >=18, 18.12.0, 18.x, 18
    match = _search_version_digits(version_requirement, r"(\d+)")
    if match:
        return match.group(1)

    return None


def validate_python_version_compatibility(user_version: str, frappe_requirement: str) -> tuple[bool, str]:
    """
    Validate if user-provided Python version is compatible with Frappe requirement.

    Args:
        user_version: User-provided version (e.g., "3.11", ">=3.10,<3.14")
        frappe_requirement: Frappe's requirement (e.g., ">=3.14,<3.15")

    Returns:
        Tuple of (is_compatible, error_message)
    """

    def parse_version_range(version_str: str) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
        min_ver = None
        max_ver = None

        match_min = re.search(r">=(\d+)\.(\d+)", version_str)
        if match_min:
            min_ver = (int(match_min.group(1)), int(match_min.group(2)))

        match_max = re.search(r"<(\d+)\.(\d+)", version_str)
        if match_max:
            max_ver = (int(match_max.group(1)), int(match_max.group(2)))

        exact_match = re.match(r"^(\d+)\.(\d+)$", version_str.strip())
        if exact_match:
            ver = (int(exact_match.group(1)), int(exact_match.group(2)))
            min_ver = ver
            max_ver = (ver[0], ver[1] + 1)

        return min_ver, max_ver

    user_min, user_max = parse_version_range(user_version)
    frappe_min, frappe_max = parse_version_range(frappe_requirement)

    if not user_min:
        return False, f"Could not parse user version: {user_version}"

    if not frappe_min:
        return True, ""

    if frappe_max:
        if user_min < frappe_min or user_min >= frappe_max or (user_max and user_max > frappe_max):
            return False, f"Python {user_version} is incompatible with Frappe requirement {frappe_requirement}"
    elif user_min < frappe_min:
        return False, f"Python {user_version} is incompatible with Frappe requirement {frappe_requirement}"

    return True, ""


def validate_node_version_compatibility(user_version: str, frappe_requirement: str) -> tuple[bool, str]:
    """
    Validate if user-provided Node version is compatible with Frappe requirement.

    Args:
        user_version: User-provided version (e.g., "18", ">=20")
        frappe_requirement: Frappe's requirement (e.g., ">=24")

    Returns:
        Tuple of (is_compatible, error_message)
    """

    def extract_min_version(version_str: str) -> int | None:
        match = re.search(r">=?(\d+)", version_str)
        if match:
            return int(match.group(1))

        exact_match = re.match(r"^(\d+)$", version_str.strip())
        if exact_match:
            return int(exact_match.group(1))

        return None

    user_min = extract_min_version(user_version)
    frappe_min = extract_min_version(frappe_requirement)

    if user_min is None:
        return False, f"Could not parse user version: {user_version}"

    if frappe_min is None:
        return True, ""

    if user_min < frappe_min:
        return False, f"Node {user_version} is incompatible with Frappe requirement {frappe_requirement}"

    return True, ""


class FMBenchEnvType(str, Enum):
    prod = "prod"
    dev = "dev"


class RestartPolicyEnum(str, Enum):
    """
    Docker Compose restart policy options.

    - no: Never restart (default, current behavior)
    - always: Always restart, even after manual stop
    - on_failure: Restart only on non-zero exit code
    - unless_stopped: Restart unless manually stopped (recommended for production)
    """

    no = "no"
    always = "always"
    on_failure = "on-failure"
    unless_stopped = "unless-stopped"


@dataclass
class AppValidationResult:
    """Result of validating a single app repository."""

    app_name: str
    repo: str
    ref: str | None
    success: bool
    auth_method: str | None
    validated_url: str | None
    error_message: str | None = None

    @property
    def display_message(self) -> str:
        """Get user-friendly display message."""
        if self.success:
            ref_info = (
                f"commit {self.ref[:8]}..."
                if self.ref and len(self.ref) == 40
                else f"branch '{self.ref}'"
                if self.ref
                else "default branch"
            )
            auth = self.auth_method.lower().replace("github token", "token")
            return f"{self.app_name} → {self.repo}:{ref_info} accessible via {auth}"
        return self.error_message or f"{self.app_name} ({self.repo}): Validation failed"


@dataclass
class AppBatchValidationResult:
    """Result of validating multiple app repositories."""

    results: list[AppValidationResult]

    @property
    def all_valid(self) -> bool:
        """Check if all apps validated successfully."""
        return all(r.success for r in self.results)

    @property
    def failure_count(self) -> int:
        """Count of failed validations."""
        return sum(1 for r in self.results if not r.success)

    @property
    def messages(self) -> list[str]:
        """Get all display messages (success + error)."""
        return [r.display_message for r in self.results]

    @property
    def failure_summary(self) -> str:
        """The one summary all three callers print; the access hint lives only on auth-failure lines."""
        return f"{self.failure_count}/{len(self.results)} repositories could not be checked; each reason is above"


class AppConfig(BaseModel):
    """
    Configuration for a single Frappe app.

    Supports multiple input formats:
    - Simple: "erpnext:version-15"
    - Repo: "frappe/erpnext:version-15"
    - Full URL: "https://github.com/frappe/erpnext:version-15"
    - Subdirectory: "frappe/frappe:version-15#apps/frappe"
    """

    # extra="allow": the last splatted model still on pydantic's default "ignore" -- an unknown
    # key inside an [[apps]] entry was silently dropped rather than retained. Same reasoning as
    # every other model here (certificate.py:19-23): retained and collectible instead of vanishing.
    # `apps`/`apps_list` is a READ_ONLY_INPUT_KEY (export_to_toml never rewrites it from the
    # model; see `toml_document.apply`'s `keep=`), so this is purely about making the drop
    # visible, not a new round-trip risk: the on-disk table was already left untouched on save.
    model_config = ConfigDict(extra="allow")

    name: str = Field(..., description="App name (e.g., 'erpnext')")
    repo: str = Field(..., description="GitHub repo (e.g., 'frappe/erpnext')")
    ref: str | None = Field(None, description="Branch, tag, or commit SHA")
    repo_url: str | None = Field(None, description="Full repo URL (auto-generated)")
    shallow_clone: bool = Field(True, description="Use shallow clone (depth=1)")
    subdir_path: str | None = Field(None, description="Subdirectory path for monorepo apps")
    symlink: bool = Field(False, description="Use symlink for subdirectory apps")
    hooks: "AppBuildHooks | None" = Field(None, description="Per-app build hooks (deps/build, container + host).")
    # exclude=True: a `--dry-run` preview is the only reader (see `app_config_to_toml_doc`). An
    # app left without a ref clones whatever `HEAD` resolves to on the real clone, same as
    # before -- this is never fed back into `ref` itself, so it cannot pin a bench to a branch
    # name nobody asked for. Set by `validate_repo_exists`, which already learns it from the
    # SAME `git ls-remote` call that confirms the repo is reachable, so showing it costs no
    # extra network round trip.
    default_branch_hint: str | None = Field(
        None, exclude=True, description="Default branch resolved by repo validation, preview-only."
    )

    @property
    def is_commit(self) -> bool:
        """Check if ref is a commit SHA (40 hex characters)."""
        if self.ref is None:
            return False
        return len(self.ref) == 40 and all(c in "0123456789abcdef" for c in self.ref.lower())

    def _is_github_repo(self) -> bool:
        from urllib.parse import urlparse

        if self.repo.startswith(("http://", "https://")):
            parsed = urlparse(self.repo)
            return parsed.netloc == "github.com"

        if self.repo.startswith("git@"):
            return self.repo.startswith("git@github.com:")

        if "/" in self.repo and not self.repo.startswith(("http://", "https://", "git@")):
            return True

        return False

    @classmethod
    def from_string(cls, app_string: str) -> "AppConfig":
        """
        Parse app string into AppConfig.

        Formats:
        - "erpnext" → frappe/erpnext:default-branch
        - "erpnext:version-15" → frappe/erpnext:version-15
        - "frappe/erpnext:version-15" → frappe/erpnext:version-15
        - "mycompany/custom-app:main" → mycompany/custom-app:main
        - "frappe/frappe:version-15#apps/frappe" → subdirectory app

        Args:
            app_string: String describing the app to install

        Returns:
            AppConfig instance
        """
        if "#" in app_string:
            app_part, subdir_path = app_string.split("#", 1)
        else:
            app_part = app_string
            subdir_path = None

        is_full_url = app_part.startswith(("http://", "https://"))
        is_ssh_url = app_part.startswith("git@")

        ref = None
        if is_full_url:
            parts = app_part.split(":")
            if len(parts) > 2:
                repo_part = ":".join(parts[:-1])
                ref = parts[-1]
            else:
                repo_part = app_part
        elif is_ssh_url:
            at_index = app_part.index("@")
            remainder = app_part[at_index + 1 :]
            if remainder.count(":") > 1:
                last_colon_idx = remainder.rfind(":")
                repo_part = app_part[: at_index + 1 + last_colon_idx]
                ref = remainder[last_colon_idx + 1 :]
            else:
                repo_part = app_part
        elif ":" in app_part:
            repo_part, ref = app_part.split(":", 1)
        else:
            repo_part = app_part

        if is_full_url or is_ssh_url:
            repo = repo_part
            path_part = repo_part.split("/")[-1]
            name = path_part.replace(".git", "")
        elif "/" in repo_part:
            repo = repo_part
            name = repo_part.split("/")[-1]
        else:
            name = repo_part
            repo = f"frappe/{name}"

        if subdir_path:
            name = subdir_path.split("/")[-1]

        return cls(
            name=name,
            repo=repo,
            ref=ref,
            repo_url=None,
            shallow_clone=True,
            subdir_path=subdir_path,
        )

    @classmethod
    def from_dict(cls, app_dict: dict[str, str | None], github_token: str | None = None) -> "AppConfig":
        """
        Convert from simple dict format to AppConfig.

        Args:
            app_dict: {"app": "erpnext", "branch": "version-15"}
            github_token: Optional GitHub token (unused, kept for backward compatibility)

        Returns:
            AppConfig instance
        """
        app_name = app_dict.get("app")
        if not app_name:
            raise ValueError("app_dict must contain 'app' key with non-empty value")

        branch = app_dict.get("branch")

        if branch:
            app_string: str = f"{app_name}:{branch}"
        else:
            app_string: str = app_name

        return cls.from_string(app_string)

    @staticmethod
    def validate_github_token(github_token: str) -> tuple[bool, str | None]:
        """
        Validate GitHub token by making an API call to GitHub.

        Args:
            github_token: GitHub personal access token

        Returns:
            Tuple of (is_valid, error_message)
        """
        import subprocess

        from frappe_manager.logger import get_logger

        logger = get_logger(component="bench_config")

        try:
            cmd = ["git", "ls-remote", f"https://{github_token}@github.com/octocat/hello-world.git", "HEAD"]
            env = os.environ.copy()
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["GIT_ASKPASS"] = "echo"

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)

            if result.returncode == 0:
                logger.debug("GitHub token validated successfully")
                return (True, None)
            error = result.stderr.strip()
            if "bad credentials" in error.lower() or "authentication failed" in error.lower():
                return (False, "Invalid or expired GitHub token")
            if "could not resolve host" in error.lower():
                return (False, "Network error: Cannot reach GitHub")
            return (False, f"Token validation failed: {error}")

        except subprocess.TimeoutExpired:
            return (False, "Timeout while validating token (network issue?)")
        except FileNotFoundError:
            logger.error("Git is not installed or not in PATH")
            return (False, "Git is not installed")
        except Exception as e:
            logger.debug(f"Exception during token validation: {e}")
            return (False, f"Unexpected error: {e!s}")

    def get_auth_methods(self, github_token: str | None = None) -> list[tuple[str, str]]:
        """
        Get ordered list of authentication methods to try for this app.

        Returns list of (method_name, repo_url) tuples to try in fallback order.
        If self.repo_url is already set (from previous validation), returns it first,
        but ALWAYS includes fallback methods for resilience.

        Args:
            github_token: Optional GitHub token for private repos

        Returns:
            List of (method_name, url) tuples ordered by priority
        """
        methods = []

        if self.repo_url:
            methods.append(("Validated URL", self.repo_url))

        if self.repo.startswith(("http://", "https://", "git@")):
            if self.repo not in [m[1] for m in methods]:
                methods.append(("Full URL", self.repo))
        else:
            if github_token:
                token_url = f"https://{github_token}@github.com/{self.repo}.git"
                if token_url != self.repo_url:
                    methods.append(("GitHub Token", token_url))

            https_url = f"https://github.com/{self.repo}.git"
            if https_url != self.repo_url:
                methods.append(("HTTPS", https_url))

            ssh_url = f"git@github.com:{self.repo}.git"
            if ssh_url != self.repo_url:
                methods.append(("SSH", ssh_url))

        return methods

    def validate_repo_exists(self, github_token: str | None = None) -> AppValidationResult:
        """
        Validate that this app's repository exists and is accessible.

        Uses git ls-remote to check repository without cloning. Tries authentication methods in
        priority order:
        - With token: Token → HTTPS → SSH
        - Without token: HTTPS → SSH
        - Repo given as a full URL: that URL only, no fallback
        Validates GitHub token before attempting to use it.

        Classifies a failure the same way `AppCloner` classifies a clone failure, so the two
        never disagree about what went wrong (B158): a transient blip (reset, timeout, 5xx,
        early EOF) is retried a bounded number of times on the SAME method before moving on; SSH
        is only tried once HTTPS itself failed for an auth/permission reason, never for a
        network failure or a missing repository, which SSH would just fail at too, slower and
        with a more confusing message; and the final error names which of "could not reach the
        host", "repository not found" or "access denied" actually happened, instead of always
        guessing "may be private".

        Args:
            github_token: Optional GitHub token for private repos

        Returns:
            AppValidationResult with success status, auth method used, and validated URL
        """
        from frappe_manager.logger import get_logger

        logger = get_logger(component="bench_config")

        if github_token and self._is_github_repo():
            is_valid, error_msg = AppConfig.validate_github_token(github_token)
            if not is_valid:
                logger.warning(f"GitHub token validation failed: {error_msg}")
                logger.warning(f"Will attempt to validate {self.name} without token authentication")

        auth_methods = self.get_auth_methods(github_token)
        attempted: list[str] = []
        last_error = ""
        last_method: str | None = None
        last_url: str | None = None
        ref_miss = False
        # Set only by the "HTTPS" method, matching `AppCloner`'s B156 gate exactly: an auth
        # failure on the GitHub Token attempt alone does not open SSH, because HTTPS (which
        # carries no credentials of its own) answering "not found" is GitHub deliberately hiding
        # whether a private repo exists -- not a reason to believe SSH would fare any better.
        https_error = ""

        for method_name, url in auth_methods:
            if method_name == "SSH" and not (https_error and _is_auth_clone_error(https_error)):
                logger.debug(f"Skipping SSH for {self.name}: HTTPS did not fail for an auth reason")
                continue

            # No explicit ref: `--symref`, with no `--heads`/`--tags` filter, makes the SAME call
            # that confirms the repo is reachable also return HEAD's symbolic target -- the
            # default branch a real clone (and this preview) would use. Filtering by
            # `--heads --tags` suppresses that line entirely (git only emits it for a queried ref
            # outside those namespaces), so the no-ref case has to drop the filter to get it.
            resolve_default_branch = not self.is_commit and not self.ref
            if self.is_commit:
                cmd = ["git", "ls-remote", url, "HEAD"]
            elif resolve_default_branch:
                cmd = ["git", "ls-remote", "--symref", url]
            else:
                cmd = ["git", "ls-remote", "--heads", "--tags", url, self.ref]

            env = os.environ.copy()
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["GIT_ASKPASS"] = "echo"

            try:
                ok, stdout, error_text = _ls_remote_with_retry(cmd, env)
            except FileNotFoundError:
                logger.error("Git is not installed or not in PATH")
                return AppValidationResult(
                    app_name=self.name,
                    repo=self.repo,
                    ref=self.ref,
                    success=False,
                    auth_method=None,
                    validated_url=None,
                    error_message="Git is not installed or not in PATH",
                )

            method_ref_miss = False
            if ok and self.is_commit and not stdout:
                ok = False
                error_text = "Repository exists but appears empty or inaccessible"
            elif ok and self.ref and not self.is_commit and not stdout:
                ok = False
                error_text = f"Branch/tag '{self.ref}' not found"
                method_ref_miss = True

            if ok:
                self.repo_url = url
                if resolve_default_branch:
                    # Absent (unreachable, or no HEAD symref in the output) leaves it None --
                    # the preview then shows no `ref` at all rather than guess one.
                    self.default_branch_hint = _parse_default_branch(stdout)
                logger.info(f"Validated {self.name} ({self.repo}) using {method_name}")
                return AppValidationResult(
                    app_name=self.name,
                    repo=self.repo,
                    ref=self.ref,
                    success=True,
                    auth_method=method_name,
                    validated_url=url,
                )

            logger.debug(f"Validation failed for {self.name} using {method_name}: {redact_credentials_in_text(error_text)}")
            if url.startswith(("git@", "ssh://")):
                protocol = "SSH"
            elif method_name in ("Full URL", "Validated URL"):
                protocol = "HTTPS"
            else:
                protocol = method_name
            # git echoes the attempted URL, which for the GitHub Token method carries the token.
            reason = _clone_error_reason(redact_credentials_in_text(error_text))
            attempted.append(f"{protocol}: refused ({reason})")
            last_error = error_text
            last_method = method_name
            last_url = url
            ref_miss = method_ref_miss
            if method_name == "HTTPS":
                https_error = error_text

        ref_info = f" (ref: {self.ref})" if self.ref else ""
        display_url = strip_url_credentials(last_url) if last_url else self.repo

        if ref_miss:
            error_msg = (
                f"{self.name} ({self.repo}): Branch/tag '{self.ref}' not found\n"
                f"   Check branch name or use a valid tag/commit"
            )
        elif (
            _is_auth_clone_error(last_error)
            or _is_auth_clone_error(https_error)
            or (
                self._is_github_repo()
                and ("not found" in last_error.lower() or (https_error and "not found" in https_error.lower()))
            )
        ):
            # SSH tried after an HTTPS auth failure (line ~718) often fails for an unrelated,
            # generic reason (no key configured, agent not running) rather than one of
            # `_AUTH_CLONE_ERROR_PATTERNS` itself -- classifying on `last_error` alone then fell
            # through to the catch-all "could not access <SSH url>" below, losing the
            # token/SSH-key hint that an HTTPS auth failure earned (measured on git 2.53: a
            # missing/private GitHub repo prints GitHub's 401, then a keyless SSH attempt's
            # generic refusal, and the operator deserves the auth hint either way).
            #
            # C7: GitHub's own git error text for a missing repo and a private one is identical
            # -- `remote: Repository not found.` / `fatal: repository '...' not found`, with no
            # "401"/"403" substring at all (measured directly against github.com) -- so on a
            # GitHub repo a plain "not found" is exactly as ambiguous as an explicit 401/403 and
            # belongs in this same bucket instead of the flat "Repository not found" below. A
            # "not found" from any OTHER host is trusted at face value below: only GitHub is
            # known to answer a missing and a private repo identically.
            logger.warning(f"Auth/permission failure validating {self.name}: {redact_credentials_in_text(last_error)}")
            lines = [f"{self.name} ({self.repo}{ref_info}): Could not access repository"]
            lines.extend(f"   • {attempt}" for attempt in attempted)
            if self._is_github_repo():
                lines.append(
                    "   💡 GitHub answers the same for a missing and a private repository: "
                    "check the name, or use --github-token / an SSH key"
                )
            else:
                lines.append("   💡 If private repo: use --github-token or configure SSH keys")
            error_msg = "\n".join(lines)
        elif "not found" in last_error.lower():
            error_msg = f"{self.name} ({self.repo}{ref_info}): Repository not found"
        elif _is_connect_clone_error(last_error) or _is_transient_clone_error(last_error):
            error_msg = (
                f"{self.name} ({self.repo}{ref_info}): could not reach {display_url}: "
                f"{_clone_failure_detail(last_error)}"
            )
        else:
            error_msg = (
                f"{self.name} ({self.repo}{ref_info}): could not access {display_url}: "
                f"{_clone_failure_detail(last_error)}"
            )

        logger.error(f"Failed to validate {self.name}: {redact_credentials_in_text(last_error)}")
        return AppValidationResult(
            app_name=self.name,
            repo=self.repo,
            ref=self.ref,
            success=False,
            auth_method=None,
            validated_url=None,
            error_message=error_msg,
        )

    @classmethod
    def validate_repos_batch(
        cls,
        apps: list["AppConfig"],
        github_token: str | None = None,
        max_workers: int = 10,
    ) -> AppBatchValidationResult:
        """
        Validate multiple app repositories in parallel.

        Args:
            apps: List of AppConfig objects to validate
            github_token: Optional GitHub token for private repos
            max_workers: Maximum parallel workers (default: 10)

        Returns:
            AppBatchValidationResult with all individual results
        """
        from frappe_manager.logger import ctx_submit

        results = []

        with ThreadPoolExecutor(max_workers=min(max_workers, len(apps))) as executor:
            futures = [ctx_submit(executor, app.validate_repo_exists, github_token) for app in apps]
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                if not result.success and "Git is not installed" in result.error_message:
                    break

        return AppBatchValidationResult(results=results)


def ssl_certificate_to_toml_doc(cert: SSLCertificate) -> tomlkit.TOMLDocument | None:
    """Convert a single certificate to TOML document."""
    if cert.ssl_type == SUPPORTED_SSL_TYPES.none:
        return None

    # Nothing is excluded and nothing is renamed: the model holds exactly the keys that belong on
    # disk, `domain` included. exclude_none drops the optional Let's Encrypt fields a certificate
    # never set, so an http01 certificate does not gain an empty dns_provider line.
    model_dict = cert.model_dump(exclude_none=True)
    toml_doc = tomlkit.document()

    for key, value in model_dict.items():
        if isinstance(value, Path):
            toml_doc[key] = str(value.absolute())
        else:
            toml_doc[key] = unwrap_enum_for_toml(value)
    return toml_doc


def ssl_certificates_to_toml_array(certs: list[SSLCertificate]) -> TOMLArray:
    """Convert a list of certificates to TOML array-of-tables."""
    toml_aot = tomlkit.aot()
    for cert in certs:
        if cert.ssl_type != SUPPORTED_SSL_TYPES.none:
            cert_doc = ssl_certificate_to_toml_doc(cert)
            if cert_doc:
                toml_aot.append(cert_doc)
    return toml_aot


def _coerce_certificate_enum_strings(cert_data: Mapping[str, Any]) -> dict[str, Any]:
    """`cert_data`'s `ssl_type`/`challenge_type`, accepting the pre-1.0.0 tomlkit repr spelling.

    `CERTIFICATE_ADAPTER.validate_python` dispatches on the raw `ssl_type` string BEFORE any
    model-level validator runs (pydantic resolves a discriminated union ahead of field
    validation), so a repr value there fails with "no matching variant" instead of the usual
    validation error -- it has to be cleaned on the dict itself, here, before the adapter ever
    sees it.
    """
    data = dict(cert_data)
    if "ssl_type" in data:
        data["ssl_type"] = coerce_enum_repr(data["ssl_type"], SUPPORTED_SSL_TYPES)
    if "challenge_type" in data:
        data["challenge_type"] = coerce_enum_repr(data["challenge_type"], LETSENCRYPT_PREFERRED_CHALLENGE)
    return data


def app_config_to_toml_doc(app: AppConfig) -> tomlkit.TOMLDocument:
    """Convert a single resolved app to the ``[[apps]]`` entry a real create would write for it,
    were the table not read-only (see `READ_ONLY_INPUT_KEYS`).

    Used only by `fmx create --dry-run`'s preview (`commands/create.py:_resolved_config_text`):
    `export_to_toml` itself must never call this, since a save must never produce an `[[apps]]`
    table that a later save could then go and clobber a bake config's own table with.

    Nothing is excluded and nothing is renamed, mirroring `ssl_certificate_to_toml_doc`: the model
    holds exactly the keys that belong in the entry, `repo_url` included once `--apps`/`--config`
    validation has resolved it. exclude_none drops fields this app never set (`subdir_path`,
    `hooks`) so a plain app does not gain empty lines a hand-written config never had either.

    `ref` is the one field that can come from OFF the model: an app given with no explicit ref
    shows `default_branch_hint` instead, when validation resolved one (see `validate_repo_exists`)
    -- the branch a real create would actually clone, not a bare absence that reads as "none
    picked yet". `default_branch_hint` is `exclude=True` precisely so it never appears as its own
    key here; it only ever substitutes for `ref`.
    """
    model_dict = app.model_dump(exclude_none=True)
    if "ref" not in model_dict and app.default_branch_hint:
        # Inserted right after `repo`, matching the field's normal position, so this reads the
        # same as an app that pinned its own ref.
        with_ref = {}
        for key, value in model_dict.items():
            with_ref[key] = value
            if key == "repo":
                with_ref["ref"] = app.default_branch_hint
        model_dict = with_ref
    toml_doc = tomlkit.document()
    for key, value in model_dict.items():
        if isinstance(value, Path):
            toml_doc[key] = str(value.absolute())
        else:
            toml_doc[key] = value
    return toml_doc


def apps_list_to_toml_array(apps: list["AppConfig"]) -> TOMLArray:
    """Convert a resolved app list to the ``[[apps]]`` array-of-tables a real create would write.

    Same dry-run-only caveat as `app_config_to_toml_doc`.
    """
    toml_aot = tomlkit.aot()
    for app in apps:
        toml_aot.append(app_config_to_toml_doc(app))
    return toml_aot


class SchemaState(BaseModel):
    """The on-disk schema version this bench has been migrated to (`[schema]`), splatted directly.

    # extra="allow": this was the one model in the file Phase 1's forbid -> allow sweep missed,
    # because it was never "forbid" to begin with -- it had no model_config at all, which is
    # pydantic's default "ignore". "ignore" is worse than "forbid" here, not better: a stray key
    # does not raise, but it also does not round-trip, so it is silently deleted on the very next
    # save. That is the one outcome the Phase 1 ruling forbids (fm never deletes a key it does
    # not understand), so this model gets the same flag as Deployment and every sibling
    # (certificate.py:19-23) rather than staying the outlier.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    # `migrated_to` is the key's pre-1.0.0 spelling, accepted so a bench written before the rename
    # still reports its real version to the gate instead of reading as 0.0.0 -- which now REFUSES
    # migration rather than replaying every migration ever shipped. Read-only: the writer always
    # emits `version`, and v1.0.0's migration renames it on disk.
    version: str | None = Field(
        None,
        validation_alias=AliasChoices("version", "migrated_to"),
        description="Schema version this bench is migrated to (e.g., '1.0.0')",
    )
    last_migration_date: str | None = Field(None, description="ISO timestamp of last migration")

    # A hand-edited file can carry either field as a bare TOML-native date/datetime/int/bool
    # (tomlkit hands those back typed, not as `str`) or a stray `[schema.version]` sub-table.
    # Without this coercion, `SchemaState(**schema_data)` raises `pydantic.ValidationError` on any
    # of those -- one bad TYPE on a recognised key crashes the whole host the same way the
    # `InvalidVersion` guard in `_bench_is_at_current_version` protects against below, just earlier
    # in the same load.
    @field_validator("version", "last_migration_date", mode="before")
    @classmethod
    def _coerce_non_string_scalar(cls, value: Any) -> Any:
        if value is None or isinstance(value, str):
            return value
        return str(unwrap_toml_value(value))


class SiteMigration(BaseModel):
    """Written before a site's `bench migrate` runs (`status="started"`) and again after it
    finishes (`status="done"`); a site absent from `InProgressDeploy.sites` was never started.
    A custom `[switch].migrate_command` runs once for the whole bench, so on that configuration
    the single sentinel site `"*"` stands for every site (`InProgressDeploy.all_sites=True`).
    """

    # extra="allow": same reasoning as Deployment just below (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    status: Literal["started", "done"] = Field(
        ..., description="'started' before this site's migrate runs, 'done' once it finishes."
    )
    image: str = Field(..., description="The image whose code migrated (or is migrating) this site.")


class InProgressDeploy(BaseModel):
    """Present means the bench is PARKED: the maintenance page is on, the workers are suspended,
    and jobs queue in redis rather than being lost (`[deployments.in_progress]`).

    Cleared on a successful deploy, and on any unwind where `schema_moved` is False (nothing a
    person needs to decide about). Left in place on every failure/interrupt after a schema moved,
    so `fmx switch`/`fmx start`/`fmx restart`/`fmx info`/`fmx list` can all read the same record.
    """

    # extra="allow": same reasoning as Deployment just below (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    app_image: str = Field(..., description="Target of the unfinished switch.")
    nginx_image: str | None = Field(None, description="Its nginx companion, if resolved before the switch stopped.")
    # Distinct from `app_image`/`nginx_image` above: those name the switch's TARGET, used for the
    # "Finish it" suggestion even after a revert (see `unfinished_switch_suggestions`); these name
    # what the workers compose should ACTUALLY be pinned to right now, which moves backward (to
    # `from_image`) when an abort reverts the web tier while the park itself survives (a
    # schema-moved rolling-swap abort: `_abort_rolling`), including to None when there was no
    # prior deployment to revert to. `worker_pin_set` tells the two apart from "never written":
    # False means either a fresh switch before its first pin, or a record from before this field
    # existed -- both read as "not yet diverged", so `pinned_image`/`pinned_nginx_image` below
    # fall back to the target pair instead of treating an unset None as an explicit no-image.
    worker_image: str | None = Field(None, description="What the workers compose is pinned to right now, once it diverges from app_image.")
    worker_nginx_image: str | None = Field(None, description="Its nginx companion, paired with worker_image.")
    worker_pin_set: bool = Field(default=False, description="Whether worker_image/worker_nginx_image were ever explicitly recorded.")
    from_image: str | None = Field(None, description="What the bench ran when the switch began (the rollback target).")
    started_at: str = Field(..., description="ISO 8601 UTC timestamp the switch entered its unwind window.")
    phase: str = Field(
        ..., description="Where the switch stopped: 'prepare' | 'migrate' | 'swap' | 'health' | 'finalize'."
    )
    sites: dict[str, SiteMigration] = Field(
        default_factory=dict, description="Per-site migrate progress; a site absent here was never started."
    )
    all_sites: bool = Field(
        default=False, description="A custom [switch].migrate_command ran once for every site (one sentinel entry '*')."
    )
    backup_dir: str | None = Field(None, description="Pre-migrate DB dump directory for this switch, once dumps exist.")
    restore_db_dir: str | None = Field(
        None,
        description="Directory holding the dump(s) the OPERATOR asked to restore via --restore-db for this "
        "switch, recorded the moment that restore is attempted -- before any park, so it survives one. "
        "Distinct from backup_dir: that is fm's OWN insurance backup of the CURRENT database, taken fresh "
        "whenever this switch parks or resumes; this is the older dump the operator actually asked to land, "
        "found again via `backups_from` on resume. Set together with restore_db_requested below (True); a "
        "record from before --restore-db was ever attempted for this park has both unset.",
    )
    restore_db_requested: bool | None = Field(
        None,
        description="Whether --restore-db was EVER attempted across this park's life -- None means neither "
        "this fmx nor any prior run of it has recorded an answer, which is the shape of a park written "
        "before this field existed (an older fmx). Set to False the moment a switch first parks under a "
        "fmx that understands this field, even when that run never touched --restore-db, so a FUTURE "
        "resume can tell 'proven no restore was ever requested' (False: --restore-db may now safely fall "
        "back to backup_dir) apart from 'cannot tell' (None: refuse rather than guess backup_dir is the "
        "operator's requested dump, which is exactly the bug restore_db_dir was added to fix). Flipped to "
        "True together with restore_db_dir the moment a restore is attempted, and never reset back by a "
        "later resume that carries the park forward without requesting one.",
    )
    backup_quiesced: bool = Field(
        default=True,
        description="Whether backup_dir's dumps were taken with the maintenance page actually up (or frappe not "
        "running): false means [switch].maintenance = never kept the site serving writes through the dump, so a "
        "restore from it can land behind writes made after it was taken. Recorded once, at dump time, so a later "
        "resume of a parked switch -- which may run with a DIFFERENT --maintenance override -- still reports the "
        "ORIGINAL dump's guarantee rather than this run's.",
    )
    maintenance_recorded: bool = Field(
        default=False,
        description="Whether THIS park's own first set_maintenance_mode(1) already captured the "
        "allow_reads/maintenance_mode/pause_scheduler fields below. A finish or go-back retry on an "
        "already-parked switch calls set_maintenance_mode(1) again; without this flag that retry would "
        "re-read fm's OWN earlier writes (maintenance_mode already 1, allow_reads already 0) and record "
        "them as if they were the operator's, losing what this field set exists to keep: the state from "
        "BEFORE the switch ever touched any of them, so a later clear -- in whichever process runs it --"
        " restores exactly that, not fm's own values.",
    )
    maintenance_mode_already_on: bool = Field(
        default=False,
        description="Whether Frappe's maintenance_mode was already on before this park's own "
        "set_maintenance_mode(1) forced it to 1. If so, clearing leaves it on: an operator's own flag is "
        "not this switch's to drop.",
    )
    pause_scheduler_already_on: bool = Field(
        default=False,
        description="Whether pause_scheduler was already on before this park's own set_maintenance_mode(1) "
        "also forced it to 1 (belt alongside maintenance_mode, see set_scheduler_paused). If so, clearing "
        "leaves it on, same rule as maintenance_mode_already_on.",
    )
    allow_reads_prior_present: bool = Field(
        default=False,
        description="Whether allow_reads_during_maintenance existed in common_site_config.json before this "
        "park's own set_maintenance_mode(1) forced it to 0. False means clearing must REMOVE the key, not "
        "write fm's own 0 back as if the operator had set it.",
    )
    allow_reads_prior: Any = Field(
        default=None,
        description="Its value, when allow_reads_prior_present is True (meaningless/absent otherwise). Any, "
        "not bool: an operator may have set it to something other than True/False.",
    )

    @property
    def pinned_image(self) -> str | None:
        """The image the workers compose should be pinned to right now -- `worker_image` (which
        may itself be None: no prior deployment to revert to) once `worker_pin_set` records an
        explicit divergence, else `app_image`."""
        return self.worker_image if self.worker_pin_set else self.app_image

    @property
    def pinned_nginx_image(self) -> str | None:
        """`nginx_image` companion of `pinned_image`, same fallback rule."""
        return self.worker_nginx_image if self.worker_pin_set else self.nginx_image

    @property
    def schema_moved(self) -> bool:
        """Whether ANY site's schema may have changed: any site recorded as started or done."""
        return any(site.status in ("started", "done") for site in self.sites.values())


class SiteCreationRecord(BaseModel):
    """Present means a site create began and has not finished (`[site_creation]`). Written to
    disk BEFORE `new-site` runs -- `[sites."<site>"]` is saved at the same moment, already in its
    real shape -- and cleared once that create's own final save lands, the same write-before/
    clear-after shape as `[deployments.in_progress]`. A record surviving past that point is
    exactly what a kill after `new-site`, or a caught failure, leaves behind: `fmx info` and
    `fmx list` show it, and `fmx delete BENCH/SITE` (or `fmx delete BENCH` for a bench's first
    site) is the one way out -- a rerun of `fmx create` refuses by name instead of colliding.
    """

    # extra="allow": same reasoning as Deployment just below (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    site: str = Field(..., description="The site this create is adding (or the bench's first site).")
    started_at: str = Field(..., description="ISO 8601 UTC timestamp this create began recording.")


class SSLOperationRecord(BaseModel):
    """Present means an SSL add or remove began and has not finished (`[ssl.pending."<domain>"]`
    per domain). Written to disk BEFORE the certificate manager does anything irreversible --
    before acme.sh issues a certificate, before an existing one's symlinks are unlinked -- and
    cleared by the SAME save that records the operation's own outcome (the new
    `[[ssl.certificates]]` entry for an add, or its removal for a remove), the same
    write-before/clear-after shape as `[site_creation]` and `[deployments.in_progress]`.

    A record surviving past that point is exactly what a kill mid-`fmx ssl add` or
    mid-`fmx ssl remove` leaves behind. For `add`, the certificate may already be live
    (symlinked, serving, acme.sh's own renewal conf written) with no `[[ssl.certificates]]`
    entry to tell `fmx ssl renew` it exists -- `fmx info`/`fmx ssl list` name it unrecorded until
    a rerun of `fmx ssl add` finishes it, or `fmx ssl remove` undoes it (using `ssl_type` to find
    the right certificate files, since no `[[ssl.certificates]]` entry exists yet to read it
    from). For `remove`, the files may already be gone with the proxy not yet told to drop
    them -- rerunning `fmx ssl remove` finishes it; every removal step already tolerates a target
    that is partly gone.
    """

    # extra="allow": same reasoning as Deployment just below (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    domain: str = Field(..., description="The domain this add/remove is acting on.")
    action: str = Field(..., description="'add' or 'remove'.")
    ssl_type: str = Field(
        default="",
        description="The certificate type being added or removed (a SUPPORTED_SSL_TYPES value); "
        "empty for a 'remove' record whose certificate is still in ssl_certificates (the type is "
        "readable from there). Carried over when a 'remove' record instead undoes an abandoned "
        "'add' with no [[ssl.certificates]] entry yet -- so a kill mid-undo still leaves a record "
        "'fmx ssl remove' can resolve on retry instead of neither finding a cert nor a fallback.",
    )
    started_at: str = Field(..., description="ISO 8601 UTC timestamp this operation began recording.")


class Deployment(BaseModel):
    """One recorded image deploy: the SAME record used three times by :class:`Deployments`
    (``current``, ``previous``, and each ``history[]`` row) instead of six flat keys saying two
    things.

    `deployed_at` IS this record's identity; there is no separate id. A deploy holds the bench
    lock for the whole operation, so two deploys cannot share a timestamp.
    """

    # extra="allow", not "forbid": an unknown key here used to raise, which takes down every
    # command that skips the migration gate (fm list/bake/switch/maintenance). The key is now
    # retained and reported by the collector with its dotted path; the caller decides refuse vs
    # warn. See certificate.py:19-23 for the incident that made forbid-on-read the wrong default.
    model_config = ConfigDict(extra="allow")

    app_image: str = Field(..., description="App image deployed (full reference, e.g. repo:tag).")
    app_digest: str | None = Field(
        None,
        description="Registry digest fm read from the daemon right after deploying app_image "
        "(full reference, e.g. repo@sha256:...). Pins the exact bytes a moving tag can no longer "
        "say it deployed: docker keeps a pulled image resolvable by digest even after its tag is "
        "retagged elsewhere, so 'fmx switch --previous' prefers this over app_image when the "
        "daemon can still resolve it. None for an image that was never pushed (nothing to pin), "
        "and always None on a record written before fm recorded this -- an absent digest is "
        "normal here, never an error.",
    )
    nginx_image: str | None = Field(
        None,
        description="Its nginx companion (full reference). Written by 'fmx create --nginx-image', by "
        "'fmx switch'/rollback's own resolver, and by the 1.0.0 migration's backfill on every "
        "pre-existing record. None means no companion is recorded yet: the image predates the fm.nginx.image "
        "label, or was never resolved (e.g. an unmigrated legacy record).",
    )
    deployed_at: str = Field(..., description="ISO timestamp of the deploy; also this record's identity.")
    migrate_status: str = Field(..., description="Migrate outcome: 'migrated', 'skipped', 'failed', or 'rollback'.")
    backups: dict[str, str] = Field(
        default_factory=dict,
        description="Pre-migrate DB dumps taken during this deploy, keyed by SITE: every site the bench "
        "serves gets its own dump, because every site has its own schema (consumed by "
        "`fmx switch --previous --restore-db`, which reads them straight off `current`).",
    )
    hook_failed: list[str] = Field(
        default_factory=list,
        description="Switch hook phase name(s) that failed on this committed deploy, e.g. "
        "['after_restart'] or ['host_after_restart'] -- the deploy still committed (B18).",
    )


class Deployments(BaseModel):
    """Image deploy state (`[deployments]` in bench_config.toml).

    `current`/`previous`/each `history[]` row are all the same :class:`Deployment` record. `previous`
    is kept as an explicit record rather than `history[-2]`: history is pruned by
    `[switch].keep_releases`, so the rollback target must not depend on retention.
    """

    # extra="allow": same reasoning as Deployment just above (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    last_at: str | None = Field(None, description="ISO timestamp of the last successful deploy.")
    current: Deployment | None = Field(None, description="Currently deployed record.")
    previous: Deployment | None = Field(None, description="Previously deployed record (rollback target).")
    history: list[Deployment] = Field(default_factory=list, description="Chronological deploy history.")
    in_progress: InProgressDeploy | None = Field(
        None, description="An unfinished switch (`[deployments.in_progress]`); present means the bench is parked."
    )


class BenchRuntime(str, Enum):
    """Bench runtime: live-mounted code (``mount``) vs immutable app image (``image``)."""

    mount = "mount"
    image = "image"


class BuildHookScripts(BaseModel):
    """Per-app build hooks for a single location (container or host)."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23). AppBuildHooks
    # inherits this model_config; do not re-forbid on the subclass.
    model_config = ConfigDict(extra="allow")

    before_deps: str | None = Field(None, description="Before this app's dependency install (uv pip install -e).")
    after_deps: str | None = Field(None, description="After this app's dependency install.")
    before_build: str | None = Field(None, description="Before this app's `bench build --app`.")
    after_build: str | None = Field(None, description="After this app's `bench build --app`.")


class AppBuildHooks(BuildHookScripts):
    """Per-app build hooks: container scripts + a nested ``host`` set."""

    host: BuildHookScripts | None = Field(None, description="Host-side build hooks for this app.")


class SwitchHookScripts(BaseModel):
    """Switch-phase hooks for a single location (container or host)."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23). SwitchHooks
    # inherits this model_config; do not re-forbid on the subclass.
    model_config = ConfigDict(extra="allow")

    before_restart: str | None = Field(None, description="Before the container swap.")
    after_restart: str | None = Field(None, description="After the swap (finalize).")
    before_migrate: str | None = Field(None, description="Before `bench migrate`.")
    after_migrate: str | None = Field(
        None,
        description="After `bench migrate` -- runs on success AND failure "
        "(hook env: MIGRATE_STATUS=migrated|failed, full log at MIGRATE_LOG_FILE[_HOST]).",
    )
    after_switch: str | None = Field(
        None,
        description="After the whole switch ends -- ALWAYS, on success and every failure. Branch on "
        "DEPLOY_OUTCOME (hook env: DEPLOY_OUTCOME=succeeded|rolled_back|halted|aborted; on a rollback "
        "also ROLLBACK_REASON=migrate_failed|health_check_failed, FAILED_IMAGE and ROLLBACK_TO_IMAGE). "
        "For notifications, and external-DB restores fmx cannot do itself (restore on rolled_back).",
    )


class SwitchHooks(SwitchHookScripts):
    """Switch hooks: container scripts + a nested ``host`` set."""

    host: SwitchHookScripts | None = Field(None, description="Host-side switch hooks.")


class WebAuthConfig(BaseModel):
    """The basic auth of ONE web scope: a bench's whole web surface, or a single site's.

    Everything here is expressible per site, which is why it is separate from
    :class:`AuthConfig`: a site's `[sites."<name>".auth]` uses THIS model, so `tools` is not a key
    it can carry. That is a correctness boundary, not tidiness. There is one Adminer and one
    Mailpit per bench, so a per-site `tools` value could only ever be ignored, and a config able to
    state an ignored value is a config that lies to whoever reads it.
    """

    # extra="allow": same reasoning as Deployment (certificate.py:19-23). AuthConfig
    # inherits this model_config; do not re-forbid on the subclass.
    model_config = ConfigDict(extra="allow")

    user: str = Field("admin", description="Basic auth username for this scope.")
    password: str | None = Field(None, description="Basic auth password; generated on first enable when unset.")
    web: bool = Field(False, description="Prompt on the frappe + socketio surface (every path bar the admin tools).")
    allow_ips: list[str] = Field(
        default_factory=list,
        description="Addresses/CIDRs that skip the prompt wherever auth applies (satisfy any).",
    )
    allow_paths: list[str] = Field(
        default_factory=list,
        description="Path prefixes served without a prompt; applies to the web surface.",
    )


class AuthConfig(WebAuthConfig):
    """The bench's basic auth (``[auth]``): its web surface plus the admin tools, and the
    credentials both use.

    Both are enforced by the bench nginx, the only route into the bench (it publishes
    no host ports), against one host-side htpasswd file. A site that carries its own
    `[sites."<name>".auth]` overrides the web half of this for its own hostnames; the tools half is
    bench-wide and cannot be overridden.
    """

    # Default OFF: a surface is protected because `fm auth` protected it, never because a model
    # default said so. Defaulting on claimed protection for benches nobody had asked, which left a
    # surface marked protected with no credential behind it and made something else mint one later.
    tools: bool = Field(False, description="Prompt on the admin tools paths (/adminer/, /mailpit/).")
    tools_user: str | None = Field(
        None,
        description="Basic auth username for the admin tools; falls back to `user` when unset, which is what "
        "an existing bench does until tools credentials are set explicitly.",
    )
    tools_password: str | None = Field(
        None, description="Basic auth password for the admin tools; falls back to `password` when unset."
    )

    @property
    def effective_tools_user(self) -> str:
        return self.tools_user or self.user

    @property
    def effective_tools_password(self) -> str | None:
        return self.tools_password or self.password


class WorkersConfig(BaseModel):
    """Worker-care configuration (``[workers]``): how ``fm restart`` and the ``fm switch``
    pipeline treat RQ workers and their in-flight jobs."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    drain: bool = Field(True, description="Drain RQ workers (suspend + wait for in-flight jobs) before cycling them.")
    drain_timeout: int = Field(
        300, description="Seconds to wait for in-flight jobs; restart and switch abort when exceeded."
    )
    drain_poll: int = Field(5, description="Poll interval in seconds while draining.")
    # No key bounds the queue-backlog wait before a redis queue move, deliberately. Its scale is
    # the QUEUE, not a job, so any default would be as arbitrary as the job-sized 300 that was
    # briefly reused there -- and a bound whose only action is "revert and try again" tells the
    # operator nothing the plan did not already print (`47 pending and 2 in flight`) before they
    # committed. That wait runs until the queue empties or Ctrl-C, and `--abandon-queued` is the
    # decision flag for switching without waiting.
    skip_stale: bool = Field(True, description="Skip idle workers that stop responding while draining.")
    stale_timeout: int = Field(15, description="Seconds an idle unresponsive worker may block the drain wait.")
    kill_timeout: int = Field(
        15, description="Seconds after SIGINT before escalating to a supervisor stop (no-drain path)."
    )
    kill_poll: float = Field(3.0, description="Poll interval while waiting for a killed worker to exit.")

class JobsConfig(BaseModel):
    """Background-job pause record (``[jobs]``): written by ``fmx jobs pause``, cleared by
    ``fmx jobs resume``. Its presence is what tells `site_manager.modules.leftovers` a paused
    queue is deliberate rather than a kill -9's leftover."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    paused_at: str | None = Field(
        None, description="ISO timestamp 'fmx jobs pause' set; absent when fmx has not paused this bench."
    )


class BenchPruneConfig(BaseModel):
    """Per-bench disk-hygiene overrides (`[prune]` in bench_config.toml).

    Every field optional: an absent key falls through to the host-wide `[prune]` table in
    fm_config.toml, then to the built-in default. Command flags override both. See
    `FMPruneConfig` (metadata_manager.py) for what each key means.
    """

    # extra="allow": same reasoning as SwitchConfig below.
    model_config = ConfigDict(extra="allow")

    keep_backup_sessions: int | None = Field(
        None, description="Backup sessions kept per location; overrides the host-wide [prune] value."
    )
    keep_log_archives: int | None = Field(
        None, description="Rotated .gz archives kept per log file; overrides the host-wide [prune] value."
    )
    rotate_logs_over: str | None = Field(
        None, description="Only rotate log files larger than this (e.g. '10M'); overrides the host-wide value."
    )


class SwitchConfig(BaseModel):
    """Switch/migrate pipeline configuration (`[switch]` in bench_config.toml)."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    migrate: bool = Field(
        True,
        description="Run bench migrate during switch. There is no 'detect whether it is needed' mode: a DocType "
        "field change ships with no patch and no version bump, so any such probe reports 'clean' while "
        "bench migrate would still sync the schema.",
    )
    migrate_timeout: int = Field(
        300,
        description="Seconds the one-shot bench migrate may run before it is killed (0 disables the budget).",
    )
    migrate_command: str | None = Field(None, description="Custom migrate command override.")
    startup_timeout: int = Field(
        300,
        description="Seconds a newly started frappe container may take to answer before the deploy is "
        "considered failed. This is a startup budget, not a per-request timeout: it covers the whole boot.",
    )
    maintenance: Literal["drain", "migrate", "never"] = Field(
        "drain",
        description="Maintenance window for schema-changing steps (migrate or --restore-db). "
        "'drain': today's order -- page UP, drain, backup, migrate, swap, page DOWN. 'migrate': "
        "drain while the site still serves, then page UP before backup, migrate, swap, page DOWN -- "
        "for a bench where the drain is the long part. 'never': no page at any point, which is also "
        "what makes the deploy eligible for a rolling swap; fmx cannot check the migration is "
        "additive and says so.",
    )
    backup_db: bool | Literal["auto"] = Field(
        True,
        description="Dump the DB (+ site-config snapshot) before the switch: true, false, or "
        "'auto' (dump only when the deploy will run bench migrate).",
    )
    rollback_image: bool = Field(
        True,
        description="On a failed health gate: re-pin the previous image IF this deploy never migrated a "
        "schema; once a schema has moved, the bench parks instead (code only, never touches the DB).",
    )
    rollback_db: bool = Field(
        False,
        description="On failure: restore every touched site's DB dump (requires backup_db); the image "
        "rolls back only when every one of them was restored, otherwise the bench parks.",
    )
    install_apps: bool = Field(True, description="Install new apps to the site during finalize.")
    keep_releases: int = Field(
        7,
        description="Releases `fmx prune` keeps (history rows + dumps + local tags); "
        "current + previous are always safe.",
    )
    common_site_config: dict[str, Any] | None = Field(None, description="Keys to merge into common_site_config.json.")
    site_config: dict[str, Any] | None = Field(None, description="Keys to merge into site_config.json.")
    hooks: SwitchHooks | None = Field(None, description="Switch-phase hooks (restart/migrate, container + host).")

    @model_validator(mode="after")
    def _rollback_db_requires_backup_db(self):
        if self.rollback_db and self.backup_db is False:
            raise ValueError(
                "switch.rollback_db = true requires switch.backup_db = true (there is no dump to restore)."
            )
        return self


# Keys removed from a model: add one line here so `_drop_removed_config_keys` (migrate_1_0_0.py)
# strips it off disk during the 1.0.0 migration, freeing the name for reuse.
#
# `[switch].maintenance_mode`/`maintenance_mode_phases` are NOT listed here even though they are
# gone from the model: a blind strip would run with no memory of what the keys SAID, and
# `_rewrite_switch_maintenance` (migrate_1_0_0.py) needs their values to translate them into
# `maintenance` first. That rewrite does its own stripping and runs before this blind one.
# Not a read-path filter: these models are `extra="allow"`, so a leftover key is retained as an
# unknown extra and warned about by `import_from_toml` once the bench is current (not while it is
# still behind `version`, since the migration has not gotten to it yet).
REMOVED_CONFIG_KEYS: dict[str, frozenset[str]] = {
    "switch": frozenset({"search_replace"}),
}

# Whole tables that no longer exist on any model. `import_from_toml` builds its input explicitly, so
# a leftover table was never read; `_drop_removed_config_keys` is what strips it off disk. Purely a
# migration-strip list, same as `REMOVED_CONFIG_KEYS`: a bench still carrying `[registry]` is
# retained and version-gated like any other stray, not exempted from the warning by name.
REMOVED_CONFIG_TABLES: frozenset[str] = frozenset({"registry"})

# BenchConfig fields that never reach bench_config.toml: create-time inputs, derived values, secrets
# the design keeps out of the file, and the two written by hand under [ssl]. Shared with the example
# generator (scripts/gen_config_example.py) so the documented schema cannot claim a key fm refuses to
# write, which is how the old templates/bench_config.toml drifted out of date unnoticed.
NOT_WRITTEN_TO_DISK: frozenset[str] = frozenset(
    {
        "root_path",
        "userid",
        "usergroup",
        "apps_list",
        "admin_pass",
        "use_uv",  # always uv + pip fallback; not a config option
        "environment_type",  # written as `environment`
        "ssl_certificates",  # written under [ssl]
        "dns_providers",
        "ssl_pending",  # written under [ssl.pending]
        "db_admin_user",
        "db_admin_password",
        "db_password",
        "db_password_generated",
        "attach_existing_site",
        "encryption_key",
        # The one credential that used to be persisted, beside `db_admin_password` and
        # `db_password` which never were. A PAT copied into bench_config.toml outlives the command
        # that needed it, is readable by anything that can read the bench, and rides along in every
        # copy of that file. Supplied per run instead, like the database admin credentials.
        "github_token",
    }
)

# Read by import_from_toml, never produced by the dump above. Excluding them is right (fm must not
# write a secret it did not mint, nor an app list it learns from the container), but the file-level
# prune in toml_document.apply would then DELETE them: `fm bake --config` persists `[[apps]]` and
# promises it is the source of truth, and `admin_pass` is what `fm info` shows for an attached site
# whose site_config.json has no admin_password.
READ_ONLY_INPUT_KEYS: frozenset[str] = frozenset({"apps", "apps_list", "admin_pass"})


def recognised_bench_config_keys() -> frozenset[str]:
    """Every top-level bench_config.toml key `import_from_toml` (and the `--config` overlay
    seam ahead of it, see deploy_config_overlay.py) treats as meaningful.

    Derived from `BenchConfig.model_fields` rather than listed a second time: every field name is
    a legitimate on-disk spelling by definition, which already covers `NOT_WRITTEN_TO_DISK`
    (fields like `db_password` a hand-written file may still name, even though fm never writes
    them back) and `READ_ONLY_INPUT_KEYS` (`apps_list`/`admin_pass`, both real field names) without
    naming either set again here -- the one way this cannot drift from the model is to read it
    off the model. Three on-disk spellings are NOT field names and are added by hand: `environment`
    (the field is `environment_type`), `apps` (the field is `apps_list`), and `ssl` (the table
    `ssl_certificates`/`dns_providers` are read out of; neither is itself a top-level TOML key).

    A retired table (`[registry]`) or a not-yet-relocated pre-migration name
    (`admin_tools_username`, `alias_domains`, a top-level `database`, ...) is deliberately NOT
    unioned in here: `BenchConfig` is `extra="allow"`, so either kind is retained as an unknown
    key exactly like a genuine typo, and the two are told apart by the version-gated warning in
    `import_from_toml`, not by this set. A bench behind `version` stays silent about all of
    them; one at the current version gets the same "unrecognised key" warning a typo would, which
    is the right answer for a name the migration should already have moved or stripped by then.
    """
    # `model_fields` are FIELD names, so a field whose TOML name differs must be named by hand:
    # `environment`/`apps`/`ssl`, plus `schema` (the field is `schema_state`) and its pre-1.0.0
    # spelling `migration_state`, which v1.0.0's migration renames on disk.
    return frozenset(BenchConfig.model_fields) | {"environment", "apps", "ssl", "schema", "migration_state"}


# Every key `import_from_toml` reads out of `[ssl]` by hand (like `[deployments]` below, not
# splatted into a model): `certificates`/`dns_providers`/`pending` are the three TOML-facing
# names, distinct from the internal field names `BenchConfig` stores them under
# (`ssl_certificates`/`dns_providers`/`ssl_pending` -- the middle one happens to match, the other
# two do not).
def recognised_ssl_keys() -> frozenset[str]:
    """Every `[ssl]` key `import_from_toml` looks at: `certificates` (a list of certificate
    tables, read into `ssl_certificates`), `dns_providers` (labelled DNS-01 credential sets), and
    `pending` (domain -> SSLOperationRecord, read into `ssl_pending`).
    """
    return frozenset({"certificates", "dns_providers", "pending"})


def recognised_deployments_keys() -> frozenset[str]:
    """Every `[deployments]` key `import_from_toml` looks at without raising: `Deployments`'s own
    fields (`current`/`previous`, each read by hand as a `Deployment` rather than a scalar field,
    plus `history`, a list of the same).

    Also the exclusion set `collect_from_data` uses to build `Deployments`'s retained-extra
    remainder: a key in neither group is passed straight through (`extra="allow"`), so
    `collect_unknown_keys` finds it structurally instead of needing its own hand-list the way
    `[ssl]` still does. No pre-rename spelling to tolerate here: a bench still carrying the OLD
    `[deploy_state]` shape is refused outright by the guard in `import_from_toml` before this
    function is ever consulted, so `[deployments]` itself is only ever the current shape.
    """
    return frozenset(Deployments.model_fields)


# Per-process de-duplication for the unrecognised-key warning below: an ordinary invocation reads a
# bench's config at least twice (a parameter callback resolves the address before the command body
# reloads the same file via `Bench.get_object`), so warning about the same typo twice reads like two
# problems. Keyed by the exact unknown-key list, not by path: a long-lived process must warn again
# when the CONTENT changes, and `_forget_stale_warning` clears the entry on a clean load so it never
# outlives the content that earned it.
_warned_unknown_keys: dict[str, tuple[str, ...]] = {}


def _should_warn_once(path: Path, unknown_keys: list[str]) -> bool:
    """True the first time this exact `unknown_keys` list is seen for `path` in this process.

    Only ever called with a non-empty `unknown_keys` (see `import_from_toml`): the empty case is
    `_forget_stale_warning`'s job, not this function's, because forgetting must run whether or not
    the bench is pre-migration, while recording a signature here must not (see `import_from_toml`'s
    call site: recording during the silent pre-migration window would make the eventual
    current-version load think it already warned about a typo the operator never actually saw).
    """
    key = str(path)
    signature = tuple(unknown_keys)
    if _warned_unknown_keys.get(key) == signature:
        return False
    _warned_unknown_keys[key] = signature
    return True


def _forget_stale_warning(path: Path) -> None:
    """Drop any dedup entry for `path`: called on every load that found zero unknown keys.

    Without this, a load that happens to find nothing never touches `_warned_unknown_keys` at
    all (the old code only called `_should_warn_once` when `unknown_keys` was non-empty), so a
    signature from an EARLIER typo survives untouched. The operator then fixes the file, reloads
    clean, re-introduces the exact same typo, and gets silence instead of a second warning --
    the same stale-entry failure the keyed-by-content design above exists to prevent, just
    reached from the other side. Popping here also caps the dict at one entry per path that
    currently has something to warn about, rather than one entry per path ever loaded.
    """
    _warned_unknown_keys.pop(str(path), None)


def _recorded_schema_version(schema: Any) -> Any:
    """`[schema].version`, accepting the pre-1.0.0 key name `migrated_to`."""
    if not isinstance(schema, dict):
        return None
    return schema.get("version") or schema.get("migrated_to")


def _bench_is_at_current_version(data: Any) -> bool:
    """True only when `[schema].version` is exactly fm's current version. False when
    it is behind, ahead, absent, or unparseable.

    This decides whether fm may warn about an unrecognised key at all, so it is phrased as the
    question the caller actually asks: is this file the shape THIS build is responsible for.

    Severity by origin, applied to time rather than to a file. A key on a bench that has not been
    migrated yet is not a typo, it is a shape `fm migrate` is about to rewrite, so warning about it
    is noise the operator cannot act on until they run that command anyway. A key on a bench a
    NEWER fm has already migrated is not a typo either, it is a schema this build predates and can
    have no opinion about; that is reachable without anything exotic, by testing a dev build and
    going back to stable, or by two hosts on different fm versions sharing a bench directory.
    Warning there would tell the operator their config is wrong when the truth is that their fm is
    older than their bench.

    So both directions are silent and only equality speaks. The alternative, warning whenever the
    file is not strictly behind, made fm confidently wrong in the one case where it knows least.

    `packaging.version.Version` compares directly here rather than
    `frappe_manager.migration_manager.version.Version`: this module has no import back into
    `migration_manager` (see the comment on `REMOVED_CONFIG_KEYS` above), and the comparison
    itself needs nothing that thin wrapper adds over `packaging`.

    `version` is untrusted, hand-editable file content, not a value fm itself ever writes
    wrong: a fork or nightly build string, a bare TOML date (tomlkit hands that back as a `date`/
    `datetime`, not a `str`), a stray `[schema.version]` sub-table, or any other non
    PEP 440 text all make `PackagingVersion` raise `InvalidVersion`. This is read on every command
    that skips the migration gate (`fm list`, `bake`, `switch`, `maintenance`), so letting that
    propagate takes down every bench on the host over one bad value in one bench's file, the exact
    failure mode this whole version gate exists to replace. An unparseable version is therefore
    treated exactly like an absent one: fm cannot place the file at all, so it stays silent (never
    raise, never warn) until `fm migrate` gives it a version fm can parse.
    """
    schema = data.get("schema") or data.get("migration_state")
    version = _recorded_schema_version(schema)
    if not version:
        return False
    try:
        return PackagingVersion(str(version)) == PackagingVersion(get_current_fm_version())
    except InvalidVersion:
        return False


class BuildConfig(BaseModel):
    """Image build configuration for `fm bake` (`[build]`)."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    base_image: str | None = Field(None, description="Base image for the runtime Dockerfile FROM.")
    source: str = Field(
        "provision",
        description="App source: 'provision' (clone+install fresh, reproducible) or 'workspace' "
        "(snapshot the bench's on-disk workspace; bench mode only).",
    )
    python_version: str | None = Field(None, description="Python version (uv) baked into the image.")
    node_version: str | None = Field(None, description="Node version (fnm) baked into the image.")
    platform: str | None = Field(
        None,
        description="Target build platform (e.g. 'linux/amd64'). None = the build daemon's "
        "native arch. Cross-arch bakes run under emulation (needs binfmt/Rosetta).",
    )
    push: bool = Field(
        False,
        description="Push the built image to the registry. Overridden either way by "
        "`fmx bake --push/--no-push`. A bake that does not push still loads the image "
        "into the local daemon, so a same-host `fmx switch` needs no registry at all.",
    )
    include: list[str] = Field(
        default_factory=list,
        description="Extra host paths baked into the image: 'src' or 'src:dest' (dest relative to "
        "/workspace/frappe-bench). Applied after source; overrides existing files.",
    )


class NewRelicConfig(BaseModel):
    """NewRelic APM settings (`[telemetry.newrelic]`)."""

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    enabled: bool = Field(False, description="Enable NewRelic APM monitoring for the web process.")
    license_key: str | None = Field(None, description="NewRelic ingest license key.")


class TelemetryConfig(BaseModel):
    """Telemetry backends (`[telemetry]`).

    One sub-table per provider, each free to carry its own shape: an APM ingest key, an OTLP
    endpoint and a DSN have nothing in common but the `enabled` flag, so there is no shared
    credential field to hoist. `extra="allow"` is what makes a provider fm does not know yet
    load rather than raise, which is also why an unrecognised sub-table here is accepted and
    reported by `collect_unknown_keys`, not rejected.

    Named `telemetry` rather than `monitoring` because the umbrella holds more than APM
    (traces, metrics, log shipping, uptime). fm's own future usage reporting, if it ever gains
    any, belongs under `fm self`, never here: this table is always about a BENCH's data leaving
    for a third party.
    """

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    newrelic: NewRelicConfig | None = Field(None, description="NewRelic APM.")


class DatabaseEngine(StrEnum):
    """Which database engine a site runs on. Frappe's own `db_type`.

    `StrEnum`, not `(str, Enum)` like this module's older enums: ruff's UP042 flags that form and
    the repo is 3.13-only. Same call as `CDNProxyStatus` (cdn_detection.py:52).
    """

    mariadb = "mariadb"
    postgres = "postgres"


DEFAULT_DATABASE_PORTS: dict[DatabaseEngine, int] = {
    DatabaseEngine.mariadb: 3306,
    DatabaseEngine.postgres: 5432,
}


class DatabaseConfig(BaseModel):
    """The database one site lives on (`[sites."<site>".database]`), written for EVERY site.

    Two independent facts, and the table records both:

    - `type` -- which engine. Frappe's `db_type`, so this is the value that reaches
      `site_config.json`.
    - `host` -- whose server. Present means one fm does not own; ABSENT means fm's own container
      for that engine.

    "No table means fm's mariadb" is retired. It was a sound rule while there was exactly one
    managed thing; with two engines it degenerates into two unwritten facts, one of them true only
    for historical reasons, and it produced a sites table where one site carried a `[database]` row
    and its neighbour did not purely because the engine differed. Writing `host = "mariadb"` for
    the managed case was the other way to make it uniform and was rejected: it leaks a compose
    service name into config and destroys the meaning of "external".
    """

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    type: DatabaseEngine = Field(
        DatabaseEngine.mariadb,
        description="Database engine: 'mariadb' or 'postgres'. This is Frappe's own db_type.",
    )
    host: str | None = Field(
        None,
        description="Database server hostname or IP. Absent means fmx's own container for this engine.",
    )
    port: int | None = Field(
        None,
        description="Database server port. Absent takes the engine's default (3306 / 5432).",
    )
    name: str | None = Field(
        None,
        description="Schema (database) name for this site. Absent on an fmx-managed server, where "
        "fmx derives it.",
    )
    user: str | None = Field(
        None,
        description="Login user for the schema; omitted means equal to name; must equal name on v15.",
    )
    ca: str | None = Field(None, description="Host path to the CA bundle; required when the server enforces TLS.")
    check_hostname: bool = Field(
        True,
        description="Verify the server certificate names the host dialled. Set false only for a certificate that "
        "cannot name it.",
    )

    @property
    def external(self) -> bool:
        """Whether this site's server is one fm does not run.

        The single reading of "whose server", replacing the old `get_database_config(...) is None`
        test that every caller had to re-derive from a MISSING object.
        """
        return self.host is not None

    @property
    def resolved_port(self) -> int:
        """The port to dial: what was written, else the engine's own default."""
        return self.port if self.port is not None else DEFAULT_DATABASE_PORTS[self.type]

    @property
    def login_user(self) -> str | None:
        """The user fm logs in as: `user` when set, otherwise the schema name."""
        return self.user or self.name


def read_default_site(bench_root: Path | str | None) -> str | None:
    """Frappe's own `default_site`, read from the bench's `common_site_config.json`.

    ``bench_root`` is the bench DIRECTORY, the one holding `bench_config.toml`, not that file.
    Callers holding the file path (`BenchConfig.root_path` IS the file, despite its name) pass
    its parent.

    This is the ONE place the answer is written down. `bench use <site>` writes it, fm writes it
    when it creates a bench's first site, and frappe's CLI reads it to resolve a bare `bench`
    command (`--site` beats `FRAPPE_SITE` beats this beats the deprecated `currentsite.txt`).
    Nothing in frappe's HTTP path reads it, so it means exactly "which site is meant when none is
    named", which is the same question `resolve_primary_site` answers for fm.

    Silent about every failure. It is consulted from parameter callbacks, so a bench mid-create, a
    file frappe has not written yet, or a config someone hand-edited into invalid JSON must fall
    through to the name-shaped rules rather than take the command down before it starts.
    """
    if not bench_root:
        return None
    path = host_bench_dir(Path(bench_root)) / "sites" / COMMON_SITE_CONFIG_FILE
    try:
        value = json.loads(path.read_text()).get("default_site")
    except Exception:
        return None
    return value if isinstance(value, str) and value else None


def read_sites_on_disk(bench_root: Path | str | None) -> set[str]:
    """The recorded sites that actually EXIST: a directory holding a `site_config.json`.

    ``bench_root`` is the bench DIRECTORY, same as :func:`read_default_site`.

    A site is real when Frappe can open it, and `sites/<name>/site_config.json` is what Frappe
    looks for. A `[sites]` entry without one is a record of a site that was never created, or was
    created and removed by hand, and `bench --site <name>` answers "does not exist" for it.

    Empty on any failure, and an empty result means "cannot tell", NOT "nothing exists": a bench
    mid-create has its sites recorded before any directory is made, so a caller must never read
    emptiness as grounds to refuse.
    """
    if not bench_root:
        return set()
    sites_dir = host_bench_dir(Path(bench_root)) / "sites"
    try:
        return {entry.name for entry in sites_dir.iterdir() if (entry / "site_config.json").is_file()}
    except OSError:
        return set()


def resolve_primary_site(
    bench_name: str,
    sites: Mapping[str, Any] | None,
    default_site: str | None = None,
    on_disk: Collection[str] | None = None,
) -> str | None:
    """Which of a bench's recorded sites is its own, or None when none can be called "the" one.

    The one implementation of this rule. `BenchConfig.primary_site` and `Bench.site_name` both call
    it: they each carried a copy, and the copies drifted the moment one learned to recognise the
    site named after the bench in its FQDN form, so a two-site bench resolved in one place and
    refused in the other.

    `default_site` is frappe's own recorded answer and outranks everything below it. The rules
    after it reconstruct fm's CREATION CONVENTION from string shapes, which is guessing; this is
    reading.

    `on_disk` names the recorded sites that actually exist (see :func:`read_sites_on_disk`), and
    every rule below picks from those in preference to the full table. A `[sites]` entry with no
    `site_config.json` is a site `bench --site` answers "does not exist" for, and choosing one
    made fm's primary a site no command could act on while a real site sat beside it. This
    outranks `default_site` too: a recorded default pointing at a site that was removed by hand is
    just as unusable as a name-rule guess at one.

    PREFERENCE, not a requirement: when none of the recorded sites exist yet the full table is
    used instead. That is the mid-create state, where the sites are recorded before any directory
    is made, and `fm create` itself reads this while building the very site it is about to create.
    Requiring existence there would make creating a bench impossible.

    Taking both as parameters rather than reading the disk here keeps this pure and keeps the IO at
    the callers, who already know the bench's directory.

    Enumeration must not depend on this: routing has to publish every site of a bench whose primary
    is ambiguous, and only a caller asking "which site does a bench-scoped command mean" needs to
    fail. Hence None rather than an exception.
    """
    if not sites:
        # Nothing recorded: mid-create, or a migration part-way through writing the table.
        return bench_name

    selectable = {name: value for name, value in sites.items() if name in (on_disk or ())} or sites

    # 0. What someone actually wrote down, as long as it names a site this bench serves. A
    # `default_site` naming an unrecorded site is drift in the other direction, and falling
    # through is what keeps fm from acting on a site it has no record of.
    if default_site and default_site in selectable:
        return default_site

    # Then the guesses, for a bench whose default was never recorded: one created before fm wrote
    # it, or one whose common_site_config is missing or unreadable. Both spellings of "the site
    # named after the bench", bare for a bench whose name is already an FQDN (`fm create
    # shop.localhost`) and suffixed for one that is not (`fm create shop` serving shop.localhost).
    for candidate in (bench_name, f"{bench_name}.localhost" if "." not in bench_name else None):
        if candidate and candidate in selectable:
            return candidate

    if len(selectable) == 1:
        return next(iter(selectable))
    return None


# Canonical: every scope that accepts an upload limit validates against this one pattern. It lives
# here rather than in site.py because site.py imports FROM this module, so the reverse would cycle,
# and a second copy is how two scopes end up accepting different spellings of the same setting.
UPLOAD_LIMIT_RE = re.compile(r"^\d+[MG]$", re.IGNORECASE)


class SiteConfig(BaseModel):
    """One Frappe site inside a bench (`[sites."<name>"]`).

    A bench may hold several sites, each keyed by its name; `fm create BENCH/SITE` adds one to a
    bench that already exists (`commands/create.py:_add_site_to_bench`). This type was introduced
    while a bench still held exactly one, so that the per-site things had somewhere to live BEFORE
    the multi-site create path landed, which is what made that change additive rather than a
    re-shaping.

    The rule for what belongs here: fm stores what the OPERATOR told fm; Frappe stores what Frappe
    generated. `database` is the first kind, which is why it can move here cleanly: the operator
    named an external server at create time, Frappe never writes that table, so there is exactly
    one owner and nothing to reconcile.

    The schema's own credentials (`db_name`, `db_user`, `db_password`) are the second kind and
    deliberately do NOT live here, though they were briefly added. Frappe writes them into
    `sites/<site>/site_config.json` at `new-site` and rewrites them on restore and reinstall
    without telling fm, so a copy here would go stale silently with no invalidation path and two
    answers with no rule for which wins. The apparent payoff was letting fm still act when that
    file is unreadable, which is the case `orphaned_database_error` reports; but this file sits in
    the same bench directory, on the same disk, inside the same `rm -rf`, so it is almost never the
    surviving copy. `get_bench_db_connection_info` reads them from Frappe's file, which stays the
    single source.

    `db_admin_user` and `db_admin_password` remain create-time only for a different reason: they
    provision schemas on someone else's server, so no LATER fm run should be able to.

    `alias_domains` moved here for the same reason `database` did, and because a bench-level list
    could not say which site an alias reached: `get_site_mappings` had to guess, sending every alias
    to the primary site (or to the first recorded one when no primary could be named) and admitting
    in a comment that this was the one place an alias could reach a site the operator did not
    intend. A site's name is its canonical domain, so an alias belongs to the site it is an
    alternate FOR.

    `auth` is here for the third time the same argument applies, and it could not be before: basic
    auth is a server-context directive, so with ONE nginx server block covering every hostname there
    was no way to prompt on one site and not another. One block per site made a per-site value
    expressible, and the bench-level `[auth]` stays the default a site inherits when it has none of
    its own. `tools` is deliberately NOT per-site even so: there is one Adminer and one Mailpit per
    bench, so protecting the path on one hostname while another serves it unprotected locks one of
    two doors into the same room.
    """

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    database: DatabaseConfig = Field(
        default_factory=DatabaseConfig,
        description="Which database this site runs on, and whose server it is. Written for every "
        "site. The default is fm's own mariadb, which is also what a config written before this "
        "table existed means.",
    )
    alias_domains: list[str] = Field(
        default=[],
        description="Extra hostnames this site is served on, besides its own name. A site's name "
        "IS its canonical domain; these are alternates for the same site.",
    )
    auth: WebAuthConfig | None = Field(
        None,
        description="Basic auth for THIS site's hostnames, overriding the bench's `[auth]`. Absent "
        "means the site inherits the bench setting, which is what every bench did before per-site "
        "server blocks existed.",
    )
    serve_admin_tools: bool | None = Field(
        None,
        description="Route /adminer/ and /mailpit/ from THIS site's hostnames. Absent means the "
        "site follows the bench's top-level `admin_tools`. This is routing only: the containers "
        "are one pair per bench and the bench-level key is what starts and stops them.",
    )
    upload_limit: str | None = Field(
        None,
        description="Maximum upload size for THIS site's hostnames (e.g. '50M', '1G'), overriding "
        "the bench's `upload_limit`. Absent means the site inherits the bench default.",
    )

    @field_validator("upload_limit")
    @classmethod
    def _valid_upload_limit(cls, value):
        """Same format `fm update --upload-limit` enforces, applied here so a bad per-site value
        is refused at config load instead of reaching the bench's nginx conf.
        """
        if value is not None and not UPLOAD_LIMIT_RE.match(value):
            raise ValueError(f"Invalid upload limit format: {value!r}. Use format like '50M' or '1G'")
        return value

    @field_validator("database", mode="before")
    @classmethod
    def _default_database(cls, value):
        """`None` means fm's own mariadb, which is the default record.

        Callers that have no external endpoint to pass say so with None, and that is the same
        statement as the field's default. Coercing here rather than making every one of them
        construct a record keeps "no external database" a thing a caller can express.
        """
        return DatabaseConfig() if value is None else value


class RedisConfig(BaseModel):
    """External redis for this bench (`[redis]`), per side.

    Each key names a redis fm does NOT own; an absent key means that side stays on fm's own
    per-bench container. So the table carries only the sides you moved out, and an absent table
    means both are fm's -- the same "absent means managed" convention every other fm table uses.

    A SPLIT is a first-class shape, not a degenerate one. Frappe has always taken `redis_cache`
    and `redis_queue` as independent config keys and does not care whether they name one server;
    requiring both was fm's own restriction. The split is usually the better architecture: the
    queue is the stateful half, where a managed provider's durability and failover earn their
    keep, while the cache is throwaway and latency-sensitive, so paying a network hop and a
    per-operation charge for data you can regenerate is the worse trade.

    It also removes a hazard instead of adding one: the shared-logical-database danger below
    cannot arise when the two sides live on physically different servers.
    """

    # extra="allow": same reasoning as Deployment (certificate.py:19-23).
    model_config = ConfigDict(extra="allow")

    cache: str | None = Field(
        None, description="Redis URL for the framework cache; absent leaves it on fmx's container."
    )
    queue: str | None = Field(
        None, description="Redis URL for the queue and realtime; absent leaves it on fmx's container."
    )

    @model_validator(mode="after")
    def _at_least_one_side(self) -> "RedisConfig":
        """An empty `[redis]` table is a mistake, not a shape.

        Both sides managed is spelled by having no table at all, so a table naming neither side
        would read as "external redis" while addressing fm's own containers.
        """
        if not self.cache and not self.queue:
            raise ValueError("[redis] must name at least one of cache or queue; drop the table to use both of fmx's own")
        return self

    @model_validator(mode="after")
    def _distinct_logical_databases(self) -> "RedisConfig":
        """Cache and queue must not be the same logical database.

        A restore calls ``frappe.cache.delete_keys("")``, a mass delete, so a shared index would
        destroy the queue along with the cache. Only checkable when BOTH sides are external: a
        split has one side on fm's own container, which is a different server by construction.
        """
        from frappe_manager.site_manager.modules.compose_shape import validate_redis_endpoints

        if self.cache and self.queue:
            validate_redis_endpoints(self.cache, self.queue)
        return self


AppConfig.model_rebuild()


def requests_immutable_runtime_inputs(
    *,
    python_version: str | None = None,
    node_version: str | None = None,
    apps: list | None = None,
    developer_mode_enable: bool = False,
) -> bool:
    """True when an input set asks for something an image runtime cannot honour.

    Image benches run a pre-built app image: Python/Node changes rebuild the venv in a mounted
    workspace that does not exist, app grafts edit that workspace, and developer mode would write
    DocType/app files into the ephemeral container layer (silently lost on the next deploy).

    Lives here rather than in a command because ``fm create`` and ``fm update`` must agree on the
    rule. They keep their own messages: the remedy differs (do not ask for it at all, versus bake
    and switch).
    """
    return bool(python_version or node_version or apps or developer_mode_enable)


class BenchConfig(BaseModel):
    # extra="allow": a nested stray (e.g. inside [switch]) already retains and round-trips; this
    # retains a top-level stray (mistyped table header or bare key) the same way, since
    # `import_from_toml` builds `input_data` by hand and never names it otherwise (see the
    # `unknown_keys` handling there) -- fm never deletes a key it does not understand, at any depth.
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str = Field(..., description="The name of the bench")
    developer_mode: bool = Field(..., description="Whether developer mode is enabled")
    admin_tools: bool = Field(..., description="Whether admin tools are enabled")
    flow_server: bool = Field(
        True,
        description="Run frappe's AI agent daemon (`bench flow-server`) under supervisor, "
        "autorestarted, instead of frappe's own unsupervised fork from after_install/after_migrate "
        "(dies with the container, nothing restarts it). Off leaves flow_server_manager untouched "
        "in common_site_config.json, so frappe's own default ('local') applies.",
    )
    environment_type: FMBenchEnvType = Field(..., description="The type of environment")

    # Populated by `collect_from_data` for [ssl]: the one hand-read table with no model of its own to
    # hold a stray key as `model_extra` (unlike `[deployments]`, which retains its remainder
    # directly via `extra="allow"`). A PrivateAttr, not a Field: per-load reader metadata only (the
    # dotted NAMES, for the warning) -- must never appear in `model_fields`, `model_dump()`, or
    # become a recognised TOML key.
    _hand_read_unknown_keys: list[str] = PrivateAttr(default_factory=list)

    # The [ssl] remainder itself (name -> raw value): `export_to_toml` writes this back into
    # `ssl_table` so a stray key survives a save (`ssl_table` is otherwise rebuilt from
    # `ssl_certificates`/`dns_providers` alone). A PrivateAttr, so it survives only on the instance
    # `import_from_toml` returned: a future writer must mutate that instance or `model_copy()` it --
    # reconstructing from `model_dump()` or a fresh `BenchConfig(...)` silently drops it, since
    # `model_dump()` never sees a private attribute at all. Global config's `[schema]` has the
    # identical shape (a private `_raw_config` set only during import).
    _ssl_unknown: dict[str, Any] = PrivateAttr(default_factory=dict)

    def hand_read_unknown_keys(self) -> list[str]:
        """Dotted paths for a stray key inside [ssl], in the same shape `collect_unknown_keys`
        produces (e.g. `"ssl.certificatess"`).

        A caller wanting the complete picture combines this with `collect_unknown_keys(self)`:
        a top-level stray, one inside `[sites."<name>"]` (including its nested `database`/`auth`
        tables) and one inside `[deployments]` are all retained as real `model_extra`
        (extra="allow" all the way down), so `collect_unknown_keys` already finds those on its
        own; only `[ssl]` has no whole-table model to hold its remainder in, so it alone still
        needs this side channel.
        """
        return list(self._hand_read_unknown_keys)

    runtime: BenchRuntime = Field(
        BenchRuntime.mount,
        description="Runtime: 'mount' (live-mounted code) or 'image' (immutable app image). Default 'mount'.",
    )
    image: str | None = Field(None, description="App image repo (image runtime); fmx manages the :tag.")
    switch: SwitchConfig | None = Field(None, description="Switch/migrate pipeline configuration ([switch]).")
    prune: BenchPruneConfig | None = Field(
        None, description="Per-bench disk-hygiene overrides for fmx prune ([prune])."
    )
    workers: WorkersConfig | None = Field(
        None, description="Worker-care configuration for restart and switch ([workers])."
    )
    jobs: JobsConfig | None = Field(
        None, description="Background job pause record, set by 'fmx jobs pause' ([jobs])."
    )
    auth: AuthConfig | None = Field(None, description="HTTP basic auth configuration ([auth]).")
    build: BuildConfig | None = Field(None, description="Image build configuration for bake ([build]).")
    base_image: str | None = Field(
        None,
        description="Mount mode: override the base frappe image (repo:tag) for frappe/socketio/schedule/workers. None = default fmx image.",
    )
    apps_from: str | None = Field(
        None,
        description="Mount runtime: the baked image this workspace's apps were copied from at create "
        "(extracted; no clone/install/build). Provenance record, read once and never run.",
    )
    sites: dict[str, SiteConfig] | None = Field(
        None,
        description='The Frappe sites this bench holds, keyed by site name ([sites."<site>"]). '
        'Several are allowed; `fmx create BENCH/SITE` adds one. Replaces the old [database."<site>"] '
        'table, whose contents now live at [sites."<site>".database].',
    )
    redis: RedisConfig | None = Field(
        None,
        description="External redis for this bench ([redis]). Absent means fmx starts and manages the "
        "per-bench redis containers.",
    )

    # Runtime-only create inputs. NEVER persisted: excluded from export_to_toml below, exactly
    # like admin_pass and mariadb_root_pass. The design forbids passwords in bench_config.toml,
    # and admin credentials are create-time only so no LATER fm run can provision or re-provision
    # on someone's shared server.
    db_admin_user: str | None = Field(
        None, description="Admin user for one-shot schema provisioning. Never written to disk.", exclude=True
    )
    db_admin_password: str | None = Field(
        None, description="Admin password for one-shot schema provisioning. Never written to disk.", exclude=True
    )
    db_password: str | None = Field(
        None,
        description="Site database password, supplied or generated. Lives in site_config.json, never here.",
        exclude=True,
    )
    # Whether fm minted db_password matters to two probe checks and is not derivable from the
    # other fields: a supplied password can legally accompany admin credentials. With a GENERATED
    # password, "a login of this name already exists" is a refusal, because create_user is
    # CREATE USER IF NOT EXISTS and an existing account would keep a password fm does not know.
    db_password_generated: bool = Field(
        False,
        description="fm minted the site password because --db-password was absent. Create-time only.",
        exclude=True,
    )
    attach_existing_site: bool = Field(
        False,
        description="Attach to an existing Frappe schema instead of creating a site. Create-time only.",
        exclude=True,
    )
    set_default_site: bool = Field(
        False,
        description="Make the site being created this bench's default site. Create-time only.",
        exclude=True,
    )
    encryption_key: str | None = Field(
        None,
        description="Frappe encryption_key for an attached site. Lives in site_config.json, never here.",
        exclude=True,
    )

    ssl_certificates: list[SSLCertificate] = Field(default=[], description="List of SSL certificates for this bench")

    dns_providers: dict[str, DNSProviderConfig] | None = Field(
        default=None,
        description="DNS provider credentials for DNS-01 challenge (e.g., {'cloudflare': {...}})",
    )
    ssl_pending: dict[str, SSLOperationRecord] = Field(
        default_factory=dict,
        description="Domains with an SSL add/remove in progress (`[ssl.pending]`), keyed by "
        "domain; see SSLOperationRecord.",
    )

    upload_limit: str = Field(default="50M", description="Maximum upload size (e.g., '50M', '100M', '500M', '1G')")

    # No default: the Administrator password is minted per SITE by whatever creates it and recorded
    # in that site's own site_config.json, never here (this field is in NOT_WRITTEN_TO_DISK). A
    # literal default is what shipped `Administrator / admin` on every site `fm create BENCH/SITE`
    # made, because a caller that forgot to pass one silently got it.
    admin_pass: str | None = Field(None, description="Administrator password supplied for this run, never persisted")
    root_path: Path = Field(..., description="The root path")
    apps_list: list["AppConfig"] = Field(default=[], description="List of apps")
    userid: int = Field(default_factory=os.getuid, description="The user ID of the current process")
    usergroup: int = Field(default_factory=os.getgid, description="The group ID of the current process")

    github_token: str | None = Field(None, description="GitHub personal access token for private repositories")

    use_uv: bool = Field(
        True,
        description="Use UV for faster Python package installation (with automatic fallback to pip)",
    )

    python_version: str | None = Field(
        None,
        description="Python version requirement from frappe app (e.g., '>=3.10,<3.14')",
    )
    node_version: str | None = Field(None, description="Node version requirement from frappe app (e.g., '>=18')")

    db_name: str | None = Field(None, description="Database name for this bench (auto-generated random string)")

    restart_policy: RestartPolicyEnum | None = Field(
        default=None,
        description="Docker Compose restart policy for all services in this bench",
    )

    # Attribute is `schema_state`, TOML table is `[schema]`: a field literally named `schema`
    # shadows pydantic's deprecated `BaseModel.schema()` and makes every import of this module
    # emit a UserWarning. The alias keeps the on-disk name short.
    schema_state: SchemaState | None = Field(
        None,
        alias="schema",
        description="On-disk schema version this bench has been migrated to (managed by fm).",
    )

    deployments: Deployments | None = Field(
        None,
        description="Image deploy state tracking (managed by the deploy orchestrator)",
    )

    site_creation: SiteCreationRecord | None = Field(
        None,
        description="An unfinished site create (`[site_creation]`); present means a kill or a "
        "failure around `new-site` left the site half made. Cleared once the site exists, before apps install.",
    )

    telemetry: TelemetryConfig | None = Field(None, description="Telemetry backends ([telemetry]).")

    @field_validator("environment_type", mode="before")
    @classmethod
    def _coerce_environment_type_repr(cls, v):
        """Accept a pre-1.0.0 tomlkit repr value ("FMBenchEnvType.dev") the same as "dev"."""
        return coerce_enum_repr(v, FMBenchEnvType)

    @field_validator("restart_policy", mode="before")
    @classmethod
    def set_default_restart_policy(cls, v, info):
        # Accept a pre-1.0.0 tomlkit repr value ("RestartPolicyEnum.on_failure") the same as its
        # real value ("on-failure") before the None-default logic below ever sees it.
        v = coerce_enum_repr(v, RestartPolicyEnum)
        if v is None and "environment_type" in info.data:
            env_type = info.data["environment_type"]
            if env_type == FMBenchEnvType.prod:
                return RestartPolicyEnum.unless_stopped
            return RestartPolicyEnum.no
        return v if v is not None else RestartPolicyEnum.no

    def assert_runtime_coherent(self) -> None:
        """The runtime rules, held with the schema so every caller enforces the same ones.

        Deliberately a method and not a ``@model_validator``: an automatic invariant would run on
        every load, so any bench already on disk that violates a rule added here would stop being
        readable by every ``fm`` command at once. Callers that ACCEPT input invoke this; loading does
        not. Raises ``ValueError``, which the CLI layer turns into its own refusal.
        """
        if self.base_image and not ImageRef.parse(self.base_image).is_pinned:
            raise ValueError(
                f"base_image must be pinned to a specific version, e.g. 'ghcr.io/acme/frappe-custom:v15' "
                f"or an '@sha256:...' digest (got {self.base_image!r})."
            )

        if self.apps_from:
            if self.runtime == BenchRuntime.image:
                raise ValueError(
                    "apps_from seeds a MOUNT workspace; an image runtime bench already runs the image it is given (use base_image)."
                )
            if not ImageRef.parse(self.apps_from).is_pinned:
                raise ValueError(
                    f"apps_from must be pinned to a specific version: an explicit ':tag' or an "
                    f"'@sha256:...' digest (got {self.apps_from!r})."
                )

        if self.runtime != BenchRuntime.image:
            return

        current_app_image = self.deployments.current.app_image if self.deployments and self.deployments.current else None
        if not current_app_image:
            raise ValueError(
                "image runtime needs a pre-built image: set app_image <repo:tag>, or top-level image plus [deployments].current.app_image."
            )
        # A version, either spelling. A digest is the stronger one and is now first class: the
        # companion is READ from the recorded pair, so nothing has to derive a second image's
        # reference from this one, which was the only reason a digest could not be used here.
        if not ImageRef.parse(current_app_image).is_pinned:
            raise ValueError(
                f"the image runtime image must name a version, a ':tag' or an '@sha256:...' digest (got {current_app_image!r})."
            )
        if self.developer_mode:
            raise ValueError(
                "developer_mode is not supported with image runtime: DocType authoring writes app files into the ephemeral container layer (lost on the next deploy, never re-derivable from the DB). Use runtime = 'mount'."
            )

    def get_apps_config(self) -> list[AppConfig]:
        """
        Convert apps_list to AppConfig objects.

        Handles conversion from simple format to detailed AppConfig.

        Returns:
            List of AppConfig objects
        """
        return self.apps_list

    def get_site(self, site: str | None = None) -> SiteConfig | None:
        """The `[sites."<site>"]` entry, or None when the bench does not know that site.

        `site` defaults to this config's own `name`, which is the bench name and is also the site
        name for as long as a bench holds one site named after it. The default is what keeps the
        many callers that pass nothing working; it is also the line that changes when the two names
        come apart.
        """
        if not self.sites:
            return None
        # Defaults to the RECORDED site, not to `name`: `name` is the bench, and a bench called
        # `shop` would find no entry for a site called `shop.localhost`.
        return self.sites.get(site or self.primary_site)

    def get_database(self, site: str | None = None) -> DatabaseConfig:
        """The database record for a site: which engine, and whose server.

        Always a record. Every site carries one, and a config written before the table existed
        means the model's default, which is fm's own mariadb.

        Args:
            site: Site name; defaults to this bench's own name.
        """
        site_config = self.get_site(site)
        return site_config.database if site_config else DatabaseConfig()

    def get_database_config(self, site: str | None = None) -> DatabaseConfig | None:
        """The EXTERNAL database endpoint for a site, or None when the server is fm's own.

        Every caller of this asks one question -- "is this site on a server fm does not run, and
        if so, where?" -- so None still answers "fm's own". What changed is where the answer comes
        from: an explicit `host`, not a missing table. Reach for `get_database` instead when the
        ENGINE is what matters, because that question has an answer on a managed server too.

        Args:
            site: Site name; defaults to this bench's own name.
        """
        database = self.get_database(site)
        return database if database.external else None

    def get_primary_certificate(self) -> SSLCertificate:
        """
        Get the primary SSL certificate (certificate for the bench's primary domain).

        Returns the first certificate in ssl_certificates list, which should be
        the certificate for the bench's primary domain, or creates a default
        disabled certificate if the list is empty.

        Note: With individual certificates, each domain has its own entry in
        ssl_certificates. The first entry is conventionally the primary domain.
        """
        if self.ssl_certificates:
            return self.ssl_certificates[0]

        return SSLCertificate(domain=self.name, ssl_type=SUPPORTED_SSL_TYPES.none)

    def certificate_for(self, domain: str) -> SSLCertificate:
        """The certificate covering `domain`, or a disabled one when nothing does.

        Certificates are per hostname, so a caller asking "is THIS name on TLS" cannot use
        :meth:`get_primary_certificate`: on a bench serving several sites the primary having a
        certificate says nothing about the others. `fm auth BENCH/SITE` is exactly that caller --
        answering from the primary would hand out a site's credentials in cleartext.
        """
        for cert in self.ssl_certificates:
            if cert.domain == domain and cert.ssl_type != SUPPORTED_SSL_TYPES.none:
                return cert
        return SSLCertificate(domain=domain, ssl_type=SUPPORTED_SSL_TYPES.none)

    def begin_ssl_operation(self, domain: str, action: str, ssl_type: str = "") -> None:
        """Record `domain`'s add/remove as started (`[ssl.pending."<domain>"]`), BEFORE the
        certificate manager does anything irreversible. See SSLOperationRecord."""
        self.ssl_pending[domain] = SSLOperationRecord(
            domain=domain,
            action=action,
            ssl_type=ssl_type,
            started_at=datetime.now(UTC).isoformat(),
        )

    def end_ssl_operation(self, domain: str) -> None:
        """Clear `domain`'s pending record. Called right before the save that records the
        operation's own outcome, so the two always land in the same write."""
        self.ssl_pending.pop(domain, None)

    def set_primary_certificate(self, certificate: SSLCertificate):
        """
        Set the primary SSL certificate (certificate for the bench's primary domain).

        Updates the first certificate in the list, or creates a new list with this
        certificate. This is typically used when enabling/disabling SSL for the
        primary domain.

        Note: For managing individual domain certificates, use create_individual_certificates()
        or directly manipulate the ssl_certificates list.
        """
        if self.ssl_certificates:
            self.ssl_certificates[0] = certificate
        else:
            self.ssl_certificates = [certificate]

    def create_individual_certificates(self, template_certificate: SSLCertificate) -> None:
        """One certificate entry per hostname this bench serves, from a template.

        Driven by `domains`, so it covers every site and every site's aliases. It used to build the
        primary entry from `self.name` and then walk a bench-level alias list, which on a bench
        whose site is not named after it minted a certificate for a hostname nothing resolves and
        none for the site actually being served.

        Args:
            template_certificate: the configuration (ssl_type, challenge_type, acme_client, ...)
                every entry is built from; only `domain` differs between them.
        """
        from copy import deepcopy

        certificates = []
        for domain in self.domains:
            certificate = deepcopy(template_certificate)
            certificate.domain = domain
            certificates.append(certificate)

        self.ssl_certificates = certificates

    @property
    def container_name_prefix(self):
        return get_container_name_prefix(self.name)

    def export_to_toml(self, path: Path) -> bool:
        """Export to TOML: `environment`, [telemetry], [switch], [build], [ssl],
        [database."<site>"], [redis]. Nested models round-trip through model_dump(exclude_none=True).

        Returns whether the file CHANGED, not whether the write succeeded -- a failure still
        raises. The distinction matters: an earlier `-> bool` meant "succeeded", was discarded by
        every one of its six callers, and `save_bench_config` printed "Saved bench config"
        straight afterwards, so a failed save looked like a successful one. This one is read, to
        keep that message off a start that saved nothing.
        """
        # by_alias: `schema_state` is written as `[schema]`. It is the only aliased field in the
        # package, so this changes exactly that one table name.
        bench_dict = self.model_dump(exclude=NOT_WRITTEN_TO_DISK, exclude_none=True, by_alias=True)

        # Scalars first, then tables, so a bare top-level key cannot fall under a table header. A
        # bare Enum here (e.g. restart_policy) is left as-is: `toml_document.apply` is where it
        # gets unwrapped to its `.value` before tomlkit ever sees it (see `_toml_safe` there).
        desired: dict[str, Any] = {"name": self.name, "environment": self.environment_type.value}
        tables = {}
        for key, value in bench_dict.items():
            if key == "name":
                continue
            if isinstance(value, dict):
                tables[key] = value
            elif isinstance(value, Path):
                desired[key] = str(value.absolute())
            else:
                desired[key] = value
        desired.update(tables)

        ssl_table = tomlkit.table()
        if self.dns_providers:
            dns = tomlkit.table()
            for provider_name, provider_config in self.dns_providers.items():
                # `or provider_config.model_extra`: a label whose only content is a typo has no
                # real credential (`exists` is False), so without this the label was never
                # written and the stray was deleted on the very next save. Mirrors the identical
                # gate in metadata_manager.py so the two readers cannot diverge.
                if provider_config.exists or provider_config.model_extra:
                    dns[provider_name] = provider_config.get_toml_doc()
            if len(dns) > 0:
                ssl_table["dns_providers"] = dns
        if self.ssl_certificates:
            certs_array = ssl_certificates_to_toml_array(self.ssl_certificates)
            if len(certs_array) > 0:
                ssl_table["certificates"] = certs_array
        if self.ssl_pending:
            pending = tomlkit.table()
            for pending_domain, record in self.ssl_pending.items():
                pending[pending_domain] = record.model_dump(exclude_none=True)
            if len(pending) > 0:
                ssl_table["pending"] = pending
        # A stray [ssl] key survives here, not just the warning that reported it: `ssl_table` is
        # rebuilt from `ssl_certificates`/`dns_providers`/`ssl_pending` alone above, which is
        # exactly the prune that would otherwise erase it on the very next save (see
        # `_ssl_unknown`'s own comment).
        for key, value in self._ssl_unknown.items():
            ssl_table[key] = value
        if len(ssl_table) > 0:
            desired["ssl"] = ssl_table

        # Applied onto the document already on disk rather than a fresh one, so a comment the reader
        # wrote survives the save. `apply` prunes keys the model no longer produces, which is what
        # the old whole-file overwrite achieved by accident and what retires a removed key.
        toml_doc = toml_document.load_or_new(path)
        toml_document.apply(toml_doc, desired, keep=READ_ONLY_INPUT_KEYS)

        rendered = tomlkit.dumps(toml_doc)
        # `fm start` saves unconditionally at the end of every run, and on a healthy bench the
        # result is byte-identical: writing anyway made the mtime report the last restart rather
        # than the last config change, and printed "Saved bench config" for a save that did not
        # happen. Same guard, same reason, as `set_frappe_headers_conf`.
        if path.exists() and path.read_text() == rendered:
            return False

        # Atomic, and 0600 from creation: see toml_document.save. A truncating write here left an
        # empty bench_config.toml behind whenever serialisation failed.
        toml_document.save_text(path, rendered)
        return True

    @classmethod
    def collect_from_data(cls, data: Mapping[str, Any]) -> tuple["BenchConfig", list[str]]:
        """Build a BenchConfig from parsed TOML-shaped data (dict-like; no file I/O, no warnings),
        plus every unknown key found in it.

        The one place the top-level table, `[ssl]`, `[deployments]` and `[sites]` are read into
        the model. `import_from_toml` calls this and then applies a version-gated warning for the
        unknown keys (see `version` there). `deploy_config_overlay`'s `--config` refusal check
        calls it on a merged overlay document instead and refuses on a non-empty unknown-key list,
        so a refusal and a warning about the same document can never name a different set of keys.

        A bench still carrying the pre-rename `[deploy_state]` table with no `[deployments]` never
        reaches this method: `import_from_toml` refuses it first (see the guard there).
        """
        domain: str = data.get("name", "")

        # A key or table name fm does not recognise otherwise vanishes here with no signal: the
        # dict built below names every key it wants and ignores everything else, so a typo'd
        # top-level scalar or table header (e.g. `[swithc]`) parses cleanly and is simply never
        # seen.
        unknown_keys = set(data.keys()) - recognised_bench_config_keys()
        # Dotted paths for a stray key inside [ssl], the one hand-read table with no model of its
        # own to hold it as `model_extra`; see `hand_read_unknown_keys()`.
        hand_read_unknown: list[str] = []
        # Retained, not merely warned about: `BenchConfig` is `extra="allow"`, so a top-level
        # stray round-trips the same way a nested one already does (fm never deletes a key it
        # does not understand, at any depth).
        retained_top_level = {key: unwrap_toml_value(data[key]) for key in unknown_keys}

        ssl_data = data.get("ssl") or {}

        # Same hole one level down as the top-level check above: `certificates`/`dns_providers`
        # are read by hand rather than splatted into a model (there is no SSLConfig to forbid an
        # extra key), so a typo inside [ssl] (e.g. `certificatess = []`) parses cleanly and is
        # simply never looked at. Reported by name AND by value: the name for the warning, the
        # value so `export_to_toml` can write it back (see `_ssl_unknown`).
        ssl_unknown_values: dict[str, Any] = {}
        if isinstance(ssl_data, dict):
            unknown_ssl_keys = set(ssl_data.keys()) - recognised_ssl_keys()
            hand_read_unknown.extend(f"ssl.{key}" for key in unknown_ssl_keys)
            ssl_unknown_values = {key: unwrap_toml_value(ssl_data[key]) for key in unknown_ssl_keys}

        ssl_certificates_list: list[SSLCertificate] = []
        for cert_data in ssl_data.get("certificates") or []:
            if isinstance(cert_data, dict):
                # A certificate entry may omit `domain`: an entry for the bench's primary domain is
                # meaningful without one, and that domain is the bench name.
                cert_data = _coerce_certificate_enum_strings(cert_data)
                ssl_certificates_list.append(CERTIFICATE_ADAPTER.validate_python({"domain": domain, **cert_data}))
        dns_providers_dict = {}
        # `dns_challenge_providers` was this key's old spelling. migrate_1_0_0 renames it on disk, so
        # a bench that gets this far already carries the new one and there is nothing to fall back to.
        for provider_name, provider_data in (ssl_data.get("dns_providers") or {}).items():
            if isinstance(provider_data, dict):
                dns_providers_dict[provider_name] = DNSProviderConfig.import_from_toml_doc(provider_data)

        ssl_pending_dict: dict[str, SSLOperationRecord] = {}
        for pending_domain, record_data in (ssl_data.get("pending") or {}).items():
            if isinstance(record_data, dict):
                ssl_pending_dict[pending_domain] = SSLOperationRecord(**dict(record_data))

        # `[migration_state]` is `[schema]`'s pre-1.0.0 spelling, read but never written: the
        # table is loaded under its new name and v1.0.0's migration removes the old one from disk.
        schema_data = data.get("schema", None) or data.get("migration_state", None)
        schema_obj = None
        if schema_data and isinstance(schema_data, dict):
            schema_obj = SchemaState(**schema_data)

        deployments_data = data.get("deployments", None)
        deployments_obj = None
        if deployments_data and isinstance(deployments_data, dict):
            history_data = deployments_data.get("history", []) or []
            history = [Deployment(**dict(entry)) for entry in history_data if isinstance(entry, dict)]
            current_data = deployments_data.get("current")
            current_obj = Deployment(**dict(current_data)) if isinstance(current_data, dict) else None
            previous_data = deployments_data.get("previous")
            previous_obj = Deployment(**dict(previous_data)) if isinstance(previous_data, dict) else None

            # `sites` needs its OWN dict-of-dicts -> dict-of-SiteMigration pass before the spread
            # below: a tomlkit sub-table value is dict-like but not a SiteMigration, so it must be
            # rebuilt the same way `history`/`current`/`previous` are above.
            in_progress_data = deployments_data.get("in_progress")
            in_progress_obj = None
            if isinstance(in_progress_data, dict):
                sites_data = in_progress_data.get("sites", {}) or {}
                sites_obj = {
                    site: SiteMigration(**dict(entry)) for site, entry in sites_data.items() if isinstance(entry, dict)
                }
                in_progress_fields = {k: unwrap_toml_value(v) for k, v in in_progress_data.items() if k != "sites"}
                in_progress_obj = InProgressDeploy(**in_progress_fields, sites=sites_obj)

            # Everything else that is not a real Deployments field is passed straight through as
            # an extra kwarg (`extra="allow"`), the same way a SiteConfig stray is: Deployments is
            # a real BenchConfig field the generic model_dump() pass in export_to_toml already
            # carries, so once it is retained here it survives a save for free and
            # `collect_unknown_keys` finds it structurally, with no separate hand-list to keep in
            # sync the way [ssl] still needs.
            deployments_extra = {
                key: unwrap_toml_value(value)
                for key, value in deployments_data.items()
                if key not in recognised_deployments_keys()
            }
            deployments_obj = Deployments(
                last_at=deployments_data.get("last_at"),
                current=current_obj,
                previous=previous_obj,
                history=history,
                in_progress=in_progress_obj,
                **deployments_extra,
            )

        apps_data = data.get("apps")
        if apps_data is None:
            apps_data = data.get("apps_list", [])
        apps_list = [AppConfig(**dict(app)) for app in (apps_data or []) if isinstance(app, dict)]

        input_data = {
            "name": data.get("name", None),
            "developer_mode": data.get("developer_mode", None),
            "admin_tools": data.get("admin_tools", False),
            "flow_server": data.get("flow_server", True),
            "environment_type": data.get("environment", data.get("environment_type", None)),
            "root_path": data.get("root_path", None),
            "ssl_certificates": ssl_certificates_list,
            "ssl_pending": ssl_pending_dict,
            "dns_providers": dns_providers_dict if dns_providers_dict else None,
            "upload_limit": data.get("upload_limit", "50M"),
            "auth": AuthConfig(**dict(data["auth"])) if data.get("auth") else None,
            "admin_pass": data.get("admin_pass"),
            "apps_list": apps_list,
            "github_token": data.get("github_token", None),
            "python_version": data.get("python_version", None),
            "node_version": data.get("node_version", None),
            "db_name": data.get("db_name"),
            "restart_policy": data.get("restart_policy", None),
            "schema_state": schema_obj,
            "deployments": deployments_obj,
            "runtime": data.get("runtime", "mount"),
            "image": data.get("image", None),
            "base_image": data.get("base_image", None),
            "apps_from": data.get("apps_from", None),
            "switch": SwitchConfig(**dict(data["switch"])) if data.get("switch") else None,
            "prune": BenchPruneConfig(**dict(data["prune"])) if data.get("prune") else None,
            "workers": WorkersConfig(**dict(data["workers"])) if data.get("workers") else None,
            "jobs": JobsConfig(**dict(data["jobs"])) if data.get("jobs") else None,
            "build": BuildConfig(**dict(data["build"])) if data.get("build") else None,
            "telemetry": TelemetryConfig(**dict(data["telemetry"])) if data.get("telemetry") else None,
            # Only the new shape is read. A bench that reaches this line has been migrated, exactly
            # as with the 0.20 `dns_challenge_providers` -> `dns_providers` rename: a compatibility
            # branch would be the departure, and it would land in the one function whose dual paths
            # caused three separate bugs in this cycle.
            # A stray key at the top level of a hand-written `[sites."<name>"]` is retained via
            # SiteConfig's own extra="allow" (splatted below, minus the fields it declares), the
            # same way one inside its nested `[sites."<name>".database]`/`[sites."<name>".auth]`
            # tables already is -- so `collect_unknown_keys(config)` finds all three of them the
            # same way, with no separate hand-list needed here the way [ssl] needs.
            "sites": {
                str(name): SiteConfig(
                    **{
                        key: unwrap_toml_value(value)
                        for key, value in dict(site).items()
                        if key not in SiteConfig.model_fields
                    },
                    database=DatabaseConfig(**dict(site["database"])) if site.get("database") else None,
                    alias_domains=[str(alias) for alias in (site.get("alias_domains") or [])],
                    auth=WebAuthConfig(**dict(site["auth"])) if site.get("auth") else None,
                    serve_admin_tools=site.get("serve_admin_tools"),
                    upload_limit=site.get("upload_limit"),
                )
                for name, site in data["sites"].items()
            }
            if data.get("sites")
            else None,
            "redis": RedisConfig(**dict(data["redis"])) if data.get("redis") else None,
            "site_creation": SiteCreationRecord(**dict(data["site_creation"])) if data.get("site_creation") else None,
        }

        input_data.update(retained_top_level)
        config = cls(**input_data)
        config._hand_read_unknown_keys = sorted(hand_read_unknown)
        config._ssl_unknown = ssl_unknown_values
        combined_unknown = sorted(set(collect_unknown_keys(config)) | set(config.hand_read_unknown_keys()))
        return config, combined_unknown

    @classmethod
    def import_from_toml(cls, path: Path) -> "BenchConfig":
        """Import from TOML (new schema; see export_to_toml)."""
        data = tomlkit.parse(path.read_text())
        data["root_path"] = str(path)

        # `DeployState`/`[deploy_state]` never shipped in a release: every carrier is a dev bench that will re-run the
        # 1.0.0 migration. But `Deployments` is `extra="allow"`, so an unmigrated bench's `[deploy_state]`
        # would otherwise be silently retained as an unrecognised top-level stray and read back as "no
        # deployments" -- losing the rollback target with no signal at all, on exactly the commands
        # (`fm switch`/`fm list`/`fm bake`) that skip the migration gate and would otherwise never notice.
        # Refusing here, once, is the one-line instruction that replaces that silent data loss.
        if "deploy_state" in data and "deployments" not in data:
            from frappe_manager.site_manager.exceptions import BenchException

            raise BenchException(
                str(data.get("name") or path.parent.name),
                "this bench predates the \\[deployments] rename: it still has \\[deploy_state], which fmx "
                "no longer reads. Run 'fmx migrate' to convert it -- until then its deploy history and "
                "rollback target are invisible.",
            )

        config, unknown_keys = cls.collect_from_data(data)

        # Non-raising, deliberately: `config.redis` already survived construction (RedisConfig
        # has no scheme validator of its own), so this warns rather than refusing the load. `fm
        # update` carries no `--redis-*` flag, so a hand edit is the ONLY way this table changes
        # after create, and the CLI's own refusal (`create.py::_refuse_unsupported_redis_scheme`)
        # never sees a hand edit at all -- but raising here instead of warning would take THIS
        # command down over one bench's bad `[redis]` table, the exact incident
        # `certificate.py`/`dns_provider.py`/`schema` already moved away from, and this
        # command may be `fm list`, `fm bake`, `fm switch` or `fm maintenance`, which skip the
        # migration gate for precisely that reason (see the same reasoning at the CLI refusal).
        if config.redis is not None:
            from frappe_manager.site_manager.modules.compose_shape import unsupported_redis_scheme

            # Only the sides the table actually names: an absent key means fm's own container,
            # whose URL fm builds itself and never needs checking.
            scheme_problems = [
                problem
                for problem in (
                    unsupported_redis_scheme(config.redis.cache) if config.redis.cache else None,
                    unsupported_redis_scheme(config.redis.queue) if config.redis.queue else None,
                )
                if problem
            ]
            if scheme_problems:
                from frappe_manager.output_manager import warn_or_log

                warn_or_log(
                    "bench_config",
                    f"Bench '{config.name}': \\[redis] " + " ".join(scheme_problems) + " fmx cannot use this "
                    "until \\[redis] is corrected by hand -- every command against this bench risks the same "
                    "failure a `create` with this URL would hit deep inside `bench build`.",
                )

        # Severity by origin, applied to time: a key read FROM A FILE warns, but a pre-migration
        # bench is warned about NOTHING here -- `fm migrate` is the operator's next instruction,
        # and naming a key that command is about to relocate or strip is noise. `version` at
        # or past fm's own version means the file is current, so any leftover unknown key earns
        # the same warning a genuine typo would. `_should_warn_once` folds the parameter-callback
        # load and the command body's own reload of this same file into one message.
        #
        # A CLEAN load (no unknown keys) takes the other branch regardless of migration state:
        # `_forget_stale_warning` rather than `_should_warn_once`, so the dedup cache never holds
        # an entry for a path that currently has nothing to warn about. Skipping that call here
        # (the old code did) is exactly the bug this guards against -- a fixed-then-re-broken file
        # would find its earlier typo's signature still cached and stay silent the second time.
        if not unknown_keys:
            _forget_stale_warning(path)
        elif _bench_is_at_current_version(data) and _should_warn_once(path, unknown_keys):
            from frappe_manager.output_manager import warn_or_log

            warn_or_log(
                "bench_config",
                f"Bench '{config.name}': bench_config.toml has unrecognised key(s) "
                f"{', '.join(unknown_keys)}; check for a typo, since fmx will not use them.",
            )

        return config

    def get_commmon_site_config_data(self) -> dict[str, Any]:
        """
        Bench-wide `common_site_config.json` payload: no db keys, since the database is per site.

        Redis is per bench, so an external `[redis]` is threaded through here; without it the
        fm-managed per-bench redis containers are addressed as before.
        """
        common_site_config_data = get_bench_connection_config(
            self.container_name_prefix,
            self.redis.cache if self.redis else None,
            self.redis.queue if self.redis else None,
        )
        common_site_config_data.update(
            {
                "install_apps": [],
                "webserver_port": 80,
                "socketio_port": 80,
                "restart_supervisor_on_update": 0,
                "developer_mode": self.developer_mode,
            }
        )
        if self.flow_server:
            # Absent (not False) when off: frappe's own default ("local", an unsupervised fork
            # that dies with the container) must come back untouched, not overwritten with a
            # manager name fmx no longer runs anything for.
            common_site_config_data["flow_server_manager"] = "supervisor"
        return common_site_config_data

    def get_site_config_data(self, site: str | None = None, *, provisioning: bool = False) -> dict[str, Any]:
        """Per-site `sites/<site>/site_config.json` payload for an external database.

        This file is the ONLY per-site config source Frappe reads, and it must exist before
        anything connects, because TLS has no CLI flag. Returns {} for a site on `mariadb`,
        where Frappe's own `make_site_config` writes the file during `new-site`.

        provisioning: True on the schema-absent path, where `rds_db` is meaningful. `rds_db` is
        read in exactly one place, `grant_all_privileges`, which is only reached from
        `setup_database`, so it must NOT appear on the adopt-empty or attach paths where it would
        imply behaviour it does not have.
        """
        # Deferred: modules/__init__ pulls in bench_docker, which imports BenchConfig from this
        # module, so a top-level import here is a cycle.
        from frappe_manager.site_manager.modules import db_tls

        # The recorded site, not the bench name: this path writes `sites/<site>/site_config.json`
        # and picks the TLS material out of `config/tls/<site>/`.
        site = site or self.primary_site
        db_config = self.get_database_config(site)
        if db_config is None:
            return {}

        data: dict[str, Any] = {
            "db_type": db_config.type.value,
            "db_name": db_config.name,
            "db_user": db_config.login_user,
            "db_host": db_config.host,
            "db_port": db_config.resolved_port,
        }
        if self.db_password:
            data["db_password"] = self.db_password
        if db_config.ca:
            # Chain verification only, until db_ssl_check_hostname is set: Frappe passes
            # check_hostname=None, which pymysql lands as False while verify_mode still becomes
            # CERT_REQUIRED. On a managed provider one regional CA signs every tenant, so
            # chain-only verification accepts any instance in that region.
            data["db_ssl_ca"] = db_tls.site_ca_container_path(site)
            data["db_ssl_check_hostname"] = db_config.check_hostname
        if provisioning:
            data["rds_db"] = 1
        if self.encryption_key:
            data["encryption_key"] = self.encryption_key
        return data

    def primary_site_or_none(self) -> str | None:
        """The bench's own site, or None when nothing recorded can be called "the" one.

        Public because callers outside this class legitimately need the non-raising form: `fm
        create` seeds `default_site` from it and must record nothing rather than fail on a bench
        whose primary is ambiguous. `primary_site` raises, which is right for a command that has
        to act on one site and wrong for a caller deciding whether there is one to name.
        """
        # `.parent`: `root_path` is the bench_config.toml FILE, and `read_default_site` wants the
        # bench DIRECTORY the sites tree hangs off.
        root = Path(self.root_path).parent
        return resolve_primary_site(self.name, self.sites, read_default_site(root), read_sites_on_disk(root))

    @property
    def primary_site(self) -> str:
        """The site this bench serves, read from `[sites]`.

        This accessor was deliberately absent until the table existed. The objection then was that
        one returning `self.name` would look authoritative and be wrong the moment a bench is named
        `shop` and serves `shop.localhost`; now the table records the site, so the config can answer
        it truthfully and that objection is spent.

        Falls back to `name` only when nothing is recorded, which is the mid-create state and a
        migration part-way through writing the table, not an old file shape.
        """
        resolved = self.primary_site_or_none()
        if resolved is not None:
            return resolved
        # Several recorded, none named after the bench. Nothing here can choose, and guessing would
        # point a bench-scoped operation at another site's schema.
        raise ValueError(
            f"bench_config.toml for {self.name!r} records {len(self.sites or {})} sites "
            f"({', '.join(sorted(self.sites or {}))}) and none is named after the bench, so fmx cannot "
            f"tell which one a bench-scoped command means."
        )

    @property
    def primary_domain(self) -> str:
        """The hostname the primary site is served on: nginx `VIRTUAL_HOST`, the certificate
        subject, an HTTP `Host:` header.

        The site's name IS its domain: a site is a Frappe schema addressed by hostname, and
        `validate_sitename` is what mints `shop` into `shop.localhost`. So this is the site, NOT
        `name`: a bench called `shop` serves `shop.localhost`, and returning `shop` here would put
        an unroutable host into `VIRTUAL_HOST` and a certificate subject nothing resolves.
        """
        return self.primary_site

    @property
    def site_names(self) -> list[str]:
        """Every site this bench serves, primary first.

        One entry today for a bench created by fm; the list exists because the routing below has to
        cover all of them, and iterating `[sites]` is the only way to know what "all" is.
        """
        if not self.sites:
            return [self.name]
        # Enumeration, not selection: a bench whose primary is ambiguous still has to route all of
        # its sites, so the order falls back to the recorded one rather than failing.
        primary = self.primary_site_or_none()
        if primary is None or primary not in self.sites:
            return list(self.sites)
        return [primary, *(s for s in self.sites if s != primary)]

    @property
    def sites_with_own_auth(self) -> list[str]:
        """Sites carrying their own `[sites."...".auth]`, overriding the bench's.

        One implementation because two commands report it: `fm info` decides whether to print a
        bench-wide auth line, and `fm auth status` lists the overriding sites by name. Worked out
        separately, the two could disagree about what an override means on the same bench.
        """
        return [name for name, entry in (self.sites or {}).items() if entry.auth is not None]

    @property
    def domains(self) -> list[str]:
        """Every hostname this bench serves: each site's own name, then that site's aliases.

        A site's name IS its canonical domain, so every site contributes one, and an alias is an
        alternate for the site it is recorded under.

        Order matters: `export_to_compose_inputs` joins this into `VIRTUAL_HOST` and nginx-proxy
        treats the first host as the canonical one, so the primary site's own domain leads. Each
        site's aliases follow that site rather than being appended in a block at the end, so the
        list reads as the routing table it becomes.
        """
        ordered: list[str] = []
        for site in self.site_names:
            ordered.append(site)
            entry = (self.sites or {}).get(site)
            if entry is not None:
                ordered.extend(entry.alias_domains)
        return ordered

    def auth_for(self, site: str) -> "WebAuthConfig":
        """The basic auth that applies to `site`: its own if it has one, else the bench's.

        One place answers this, because two would disagree. `fm auth BENCH` writes the bench-level
        `[auth]` and every site without an entry of its own follows it, which is what every bench
        did before a per-site value could be expressed at all. `fm auth BENCH/SITE` writes
        `[sites."<site>".auth]`, and from then on that site stops following the bench.

        Never None, so a caller rendering nginx does not have to decide what absent means: an
        `AuthConfig()` with `web=False` is "no prompt on the web surface", which is the default a
        bench with no auth at all has always had.
        """
        entry = (self.sites or {}).get(site)
        if entry is not None and entry.auth is not None:
            return entry.auth
        return self.auth or AuthConfig()

    def serves_admin_tools(self, site: str) -> bool:
        """Whether `/adminer/` and `/mailpit/` are routed from `site`'s hostnames.

        Two levels, and they are NOT the same question. The bench-level `admin_tools` starts and
        stops the container pair, of which there is exactly one per bench; a site's value only
        decides whether its server block carries the two `location` directives. So the bench level
        is a hard floor: nothing can be routed to containers that are not running.

        Removing the locations from a hostname is a real reduction, unlike protecting them per site:
        that would put a different lock on a second door into the same room, while this leaves no
        door at all. What remains reachable stays behind the bench's one password.
        """
        if not self.admin_tools:
            return False
        entry = (self.sites or {}).get(site)
        if entry is not None and entry.serve_admin_tools is not None:
            return entry.serve_admin_tools
        return True

    def effective_upload_limit(self, site: str) -> str:
        """The upload limit that applies to `site`: its own if it set one, else the bench's.

        Raises for a site this bench does not know, instead of silently falling back to the
        bench default: a caller naming a site that is not this bench's asked the wrong question,
        and answering it anyway would hide that instead of surfacing it.
        """
        if site not in self.site_names:
            raise ValueError(f"{site!r} is not a site of bench {self.name!r}")
        entry = (self.sites or {}).get(site)
        if entry is not None and entry.upload_limit is not None:
            return entry.upload_limit
        return self.upload_limit

    def sites_with_own_upload_limit(self) -> list[str]:
        """Site names carrying their own `upload_limit`, sorted.

        For the report `fm update BENCH --upload-limit X` prints: it must not silently overwrite
        a site that set its own, and this is what names the ones it left alone.
        """
        if not self.sites:
            return []
        return sorted(name for name, entry in self.sites.items() if entry.upload_limit is not None)

    def get_site_mappings(self) -> dict[str, str]:
        """domain -> site, for the nginx entrypoint's `SITE_MAPPINGS`.

        nginx hands the value to Frappe as the site to serve, so a domain mapped to the wrong site
        is served the wrong schema. Every domain here resolves to the site it is recorded under, so
        no attribution is inferred: the bench-level list this replaced had to send every alias to
        the primary site, which was the one place an alias could reach a site nobody intended.
        """
        mappings: dict[str, str] = {}
        for site in self.site_names:
            mappings[site] = site
            entry = (self.sites or {}).get(site)
            if entry is not None:
                for alias in entry.alias_domains:
                    mappings[alias] = site
        return mappings

    def get_telemetry_config(self, provider: str = "newrelic") -> NewRelicConfig | None:
        """One provider's `[telemetry.<provider>]` table, or None when it is not configured.

        Keyed by provider rather than one method per backend, so a second one is a member of
        `TelemetryProviderEnum` and a branch here, not another accessor every caller has to
        learn. The return type widens to a union as providers arrive; callers narrow on the
        provider they asked for, which they already know because they passed it.
        """
        if self.telemetry is None:
            return None
        return getattr(self.telemetry, provider, None)

    def export_to_compose_inputs(self):
        domains_string = ",".join(self.domains)
        newrelic = self.get_telemetry_config("newrelic")

        environment = {
            "frappe": {
                "USERID": self.userid,
                "USERGROUP": self.usergroup,
                "SERVICE_NAME": "frappe",
                # "off" MUST be an explicit value, never an omission. Every writer of this compose
                # merges (`set_all_envs` -> `set_envs(append=True)`, compose_file.py), so a key left
                # out is a key KEPT: omitting NEWRELIC_ENABLED on the disabled path left the last
                # `true` on disk, the force-recreate rebuilt the container from it, and
                # fm-web-server.sh (which tests this var at boot) kept running gunicorn under
                # newrelic-admin -- telemetry still flowing after an explicit opt-out.
                # The license key is NOT paired with the false value: it is a credential, so it is
                # popped from the file outright (bench_docker.generate_compose) rather than left
                # sitting inert in a file people paste into bug reports.
                **(
                    {"NEWRELIC_ENABLED": "true", "NEWRELIC_LICENSE_KEY": newrelic.license_key}
                    if newrelic and newrelic.enabled and newrelic.license_key
                    else {"NEWRELIC_ENABLED": "false"}
                ),
            },
            "nginx": {
                "SITE_MAPPINGS": json.dumps(self.get_site_mappings()),
                "VIRTUAL_HOST": domains_string,
                "VIRTUAL_PORT": 80,
                "HTTPS_METHOD": "noredirect",
                "HSTS": self.get_primary_certificate().hsts,
                # No CLIENT_MAX_BODY_SIZE: neither the pinned jwilder/nginx-proxy:1.11 template nor
                # any fm template reads it. The upload limit is enforced by the three files
                # `Bench.update_upload_limit` writes (the proxy's `vhost.d/<domain>` directive, the
                # bench's own `custom/upload-limit.conf`, and `max_file_size` in site_config).
            },
            "schedule": {
                "USERID": self.userid,
                "USERGROUP": self.usergroup,
                "SERVICE_NAME": "schedule",
            },
            "socketio": {
                "USERID": self.userid,
                "USERGROUP": self.usergroup,
                "SERVICE_NAME": "socketio",
            },
        }

        users: dict = {"nginx": {"uid": self.userid, "gid": self.usergroup}}
        template_inputs: dict = {
            "environment": environment,
            "user": users,
            "restart_policy": self.restart_policy.value,
        }
        return template_inputs
