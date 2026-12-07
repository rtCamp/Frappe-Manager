from frappe_manager.exceptions import FrappeManagerException


class MigrationExceptionInBench(FrappeManagerException):
    def __init__(
        self,
        error_msg: str,
    ):
        super().__init__(error_msg)


class TerminalRollbackFailure(FrappeManagerException):
    """A rollback rung has exhausted every recovery path and the operator must act by hand.

    Raised instead of printing and exiting on the spot: the rest of the unwind (restarting
    the stack, the per-migration report, any OLDER migration still on the undo stack, the
    ledger rewind) still has to run, and its own output must not scroll past the one message
    the operator is meant to read last. Each catcher along that chain keeps unwinding and lets
    this propagate outward; only the outermost one (`_rollback_all`) displays it and exits.

    `messages` holds one already-FORMATTED string per terminal failure folded in via
    `combine` -- never replaced, so a SECOND failure during the same unwind (e.g. the restored
    stack itself refusing to start) is reported alongside the first, not instead of it.
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.messages = [message]

    def combine(self, other: "TerminalRollbackFailure") -> "TerminalRollbackFailure":
        self.messages.extend(other.messages)
        return self
