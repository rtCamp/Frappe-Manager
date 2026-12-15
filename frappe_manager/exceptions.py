"""
Frappe Manager exception hierarchy.

All custom exceptions inherit from FrappeManagerException to allow
catching all FM-specific errors in one place. This enables consistent
error handling across different interfaces (CLI, API, WebSocket, etc.).
"""

from typing import Any


class FrappeManagerException(Exception):
    """
    Base exception for all Frappe Manager errors.

    All custom exceptions should inherit from this to enable:
    - Consistent error handling across different interfaces
    - Easy differentiation from third-party exceptions
    - Structured error information for API responses
    """

    def __init__(
        self,
        message: str,
        details: dict[str, Any] | None = None,
        suggestions: list[str] | None = None,
    ):
        """
        Initialize exception with message and optional details.

        Args:
            message: Human-readable error message
            details: Optional dictionary with additional context (for logging/API)
            suggestions: What the operator can do next, rendered by main.py's handler
        """
        self.message = message
        self.details = details or {}
        # On the BASE, not on one subclass: `NonInteractiveError` grew its own `Solutions:` block
        # and was for a long time the only error in fm that said what to do next, so the harder
        # cases -- a bench name that is wrong rather than absent -- had no help at all.
        self.suggestions = suggestions or []
        super().__init__(self.message)

    # Click exits 2 on a usage error and fm's handler exits 1, so the same mistake answered
    # differently depending on which half caught it (`fm create` 2, `fm info` 1). A subclass
    # sets 2 to mean "the command line was wrong"; see docs/commands/index.md.
    exit_code = 1

    def to_dict(self) -> dict[str, Any]:
        """
        Convert exception to dictionary for API responses.

        Returns:
            Dictionary with error_type, message, and details
        """
        return {"error_type": self.__class__.__name__, "message": self.message, "details": self.details}


class ConfigurationError(FrappeManagerException):
    """Raised when configuration is invalid or missing."""


class NonInteractiveError(FrappeManagerException):
    """Raised when interactive input required but CLI is non-interactive."""

    def __init__(self, message: str, suggestions: list[str] | None = None):
        """
        Initialize with error message and optional suggestions.

        Args:
            message: Human-readable error description
            suggestions: List of suggested solutions for the user
        """
        # NOT formatted into the message: the top-level handler in main.py renders `suggestions`
        # as bullets, so a "Solutions:" block baked in here printed every suggestion twice, at
        # two different indents, on every non-interactive refusal fm makes.
        if not suggestions:
            suggestions = [
                "Provide required arguments explicitly",
                "Run without --non-interactive for prompts",
                "Use --help for available options",
            ]
        # `--json` reports them as `next`, and a program should not parse bullets back out of
        # an error string.
        super().__init__(message, suggestions=suggestions)


class MissingArgumentError(NonInteractiveError):
    """A required argument was not given and could not be asked for.

    Exits 2, the code the parser already uses for the same mistake. Deliberately narrower than
    its parent: `NonInteractiveError` also covers refusals like "pass --yes", where fm understood
    the command line and declined to act, which is a 1.
    """

    exit_code = 2


class InvalidBenchNameError(FrappeManagerException):
    """A bench or site name that is not a legal hostname.

    Exit 2: the name came off the command line, so this is a wrong command line, the same class of
    mistake as an unknown flag.
    """

    exit_code = 2


class DockerUnreachableError(FrappeManagerException):
    """The docker daemon did not answer on the socket this host points at.

    Typed rather than a bare message so the `--events json` stream carries `exception` and `next`
    for it the way it does for a wrong command line. Automation watching the stream could not
    otherwise tell "the daemon is still starting, retry" from "docker is not installed here"
    without matching on free text, and this is the single most common way an fmx run fails.
    """

    exit_code = 1



class AddressRefusalError(FrappeManagerException):
    """A `BENCH[/SITE]`/`BENCH[/DOMAIN]` address shaped wrong for what the command accepts: an
    unknown separator, a site where only a bench is taken, a name the bench does not serve, or an
    address missing the half a command needs. Replaces `typer.BadParameter` at these call sites
    because that class renders through click's usage box, which cannot carry `suggestions`.

    Exit 2: the address came off the command line, the same class of mistake as an unknown flag.
    """

    exit_code = 2


class MigrationRequiredError(FrappeManagerException):
    """A bench whose on-disk version is behind fm's, refused before it is touched.

    Exit 1, matching the human path: the command line was right, fm declined to act on it. The
    `--json` form of this refusal is the ONLY thing a machine caller gets, so it carries the
    recovery command rather than leaving stdout empty.
    """

    exit_code = 1


class VersionUnusableByApps(FrappeManagerException):
    """An explicitly requested Python or Node version that the bench's apps reject.

    Exit 2: the version came off the command line. Raised as soon as the app's own requirement is
    known, because the alternative is discovering it from a dependency resolver minutes and
    gigabytes later.
    """

    exit_code = 2
