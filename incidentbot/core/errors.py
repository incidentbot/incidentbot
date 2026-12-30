class CoreError(Exception):
    """A refusal that is safe to show to the person who asked."""

    code = "error"


class Denied(CoreError):
    code = "denied"


class NotFound(CoreError):
    """Also used for things the caller may not know exist."""

    code = "not_found"


class Invalid(CoreError):
    code = "invalid"

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field  # which part of a form it is about, if any


class Conflict(CoreError):
    code = "conflict"


class Unavailable(CoreError):
    """Another service did not answer. Asking again later may work."""

    code = "unavailable"


class Changed(Conflict):
    """Something moved on since the approver looked. Shows what changed."""

    code = "changed"

    def __init__(
        self,
        revision: int | None,
        changes: list[str],
        message: str = "The incident has changed since this was written.",
    ) -> None:
        super().__init__(message)
        self.revision = revision
        self.changes = changes
