"""The refusals of an issue-description write, split by whether trying the same write again can ever succeed."""


class IssueWriteConflictError(Exception):
    """Raised when a description append could not be confirmed on the live issue.

    Retryable by the caller. Never swallowed into a success: an append that the
    forge did not keep means the requirement is not where the lane will look.
    """


class DeferralRefusedError(IssueWriteConflictError):
    """Raised when a close text defers work without an open obligation; the same text is refused every time."""
