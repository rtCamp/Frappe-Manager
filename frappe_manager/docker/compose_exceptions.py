from frappe_manager.exceptions import FrappeManagerException


class ComposeFileException(FrappeManagerException):
    """Exception raised for Docker Compose file errors."""

    def __init__(self, error_msg: str, exception: Exception | None = None):
        error_msg = f"{error_msg}"
        if exception:
            error_msg = f"{error_msg}\nException : {exception}"
        super().__init__(error_msg)


class ComposeServiceNotFound(FrappeManagerException):
    """A service the command needs is absent from the bench's compose file.

    The bare symptom ("nginx Compose service not found.") left an operator with nowhere to go:
    the cause is always the same, a bench whose files are incomplete or were written by an older
    fmx, and so is the fix.
    """

    def __init__(self, service_name: str, message: str = "Compose service not found.") -> None:
        self.msg = service_name + " " + message
        super().__init__(
            self.msg,
            suggestions=[
                "This bench's compose file is incomplete or was written by an older fmx",
                "Run 'fmx migrate BENCH' to rewrite it, or recreate the bench",
            ],
        )


class ComposeSecretNotFoundError(FrappeManagerException):
    """Exception raised when a Docker Compose secret value is not found."""

    def __init__(self, secret_name, compose_file_path: str, message="Docker Compose at {} secret value not found"):
        self.secret_name = secret_name
        self.compose_file_path = compose_file_path
        self.message = f"{message.format(self.compose_file_path)}: {secret_name}"
        super().__init__(self.message)
