from frappe_manager.exceptions import FrappeManagerException


def dump_tool_reason(error: Exception, limit: int = 3) -> str:
    """The dump tool's own last words, pulled off a `DockerException` for an operator to read.

    TRAP: `SubprocessOutput.stdout`/`stderr` are lists of lines WITHOUT newlines, so they join
    with "\n" and never "". Lines are taken from the END because a refusal names itself on the
    last line while everything above it is progress chatter.
    """
    output = getattr(error, "output", None)
    if output is None:
        return ""
    lines = [line.strip() for line in (output.stderr or output.combined or []) if line.strip()]
    return "\n".join(lines[-limit:])


class ServicesComposeNotExist(FrappeManagerException):
    """Exception raised when services Docker Compose file does not exist."""

    def __init__(self, message):
        message = message
        super().__init__(message)


class ServicesException(FrappeManagerException):
    """Base exception for all services-related errors."""

    def __init__(self, message):
        message = message
        super().__init__(message)


class ServicesNotCreated(ServicesException):
    """Exception raised when services compose file generation fails."""

    def __init__(self, message: str = "Not able to generate services compose file."):
        message = message
        super().__init__(message)


class DatabaseServiceException(FrappeManagerException):
    """Base exception for database service operations."""

    def __init__(self, service_name: str, message: str):
        self.message: str = f"Service {service_name} db server : {message}"
        super().__init__(self.message)


class DatabaseServiceQueryAccessDenied(FrappeManagerException):
    """Exception raised when database query access is denied."""

    def __init__(self, query: str, message="Access denied for query {}") -> None:
        self.query = query
        self.message = message.format(query)
        super().__init__(self.message)


class DatabaseServicePasswordNotFound(DatabaseServiceException):
    """Exception raised when database root password cannot be determined."""

    def __init__(self, service_name: str, message="Failed to determine root password.") -> None:
        self.service_name = service_name
        self.message = message.format(self.service_name)
        super().__init__(self.service_name, self.message)


class DatabaseServiceDBNotFoundError(DatabaseServiceException):
    """Exception raised when database is not found."""

    def __init__(self, db_name: str, service_name: str, message="DB not found {}.") -> None:
        self.service_name = service_name
        self.db_name = db_name
        self.message = message.format(db_name)
        super().__init__(self.service_name, self.message)


class DatabaseServiceStartTimeout(DatabaseServiceException):
    """Exception raised when database fails to start within timeout period."""

    def __init__(self, timeout: int, service_name: str, message="DB failed to start, waited for {}s.") -> None:
        self.service_name = service_name
        self.message = message.format(timeout)
        super().__init__(self.service_name, self.message)


class DatabaseServiceDBExportFailed(DatabaseServiceException):
    """Exception raised when database export fails.

    `reason` is the dump tool's OWN stderr. Without it this reads "DB export failed for db name
    --all-databases" and names nothing an operator can act on, while the line that explains it --
    a refused version, a missing table, a full disk -- sits in the debug log nobody reads during
    a failed migration.
    """

    def __init__(
        self, service_name: str, db_name: str, reason: str = "", message="DB export failed for db name {}."
    ) -> None:
        self.service_name = service_name
        self.db_name = db_name
        self.reason = reason
        self.message = message.format(db_name)
        if reason:
            self.message = f"{self.message[:-1]}: {reason}"
        super().__init__(self.service_name, self.message)


class DatabaseServiceDBImportFailed(DatabaseServiceException):
    """Exception raised when database import fails."""

    def __init__(self, service_name: str, db_dump_path: str, message="DB import failed for db dump {}.") -> None:
        self.service_name = service_name
        self.message = message.format(db_dump_path)
        super().__init__(self.service_name, self.message)


class DatabaseServiceUserRemoveFailError(DatabaseServiceException):
    """Exception raised when database user removal fails."""

    def __init__(self, username: str, service_name: str, message="Failed to remove user {}.") -> None:
        self.service_name = service_name
        self.username = username
        self.message = message.format(self.username)
        super().__init__(self.service_name, self.message)


class DatabaseServiceDBRemoveFailError(DatabaseServiceException):
    """Exception raised when database removal fails."""

    def __init__(self, db_name: str, service_name: str, message="Failed to remove db {}.") -> None:
        self.service_name = service_name
        self.db_name = db_name
        self.message = message.format(db_name)
        super().__init__(self.service_name, self.message)


class DatabaseServiceDBCreateFailed(DatabaseServiceException):
    """Exception raised when database creation fails."""

    def __init__(self, service_name: str, db_name: str, message="DB create failed for db name {}.") -> None:
        self.service_name = service_name
        self.message = message.format(db_name)
        super().__init__(self.service_name, self.message)
