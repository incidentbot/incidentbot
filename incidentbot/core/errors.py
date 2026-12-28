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


class Changed(Conflict):
    """The incident moved on after a proposal was written. Shows what changed."""

    code = "changed"

    def __init__(self, revision: int, changes: list[str]) -> None:
        super().__init__("The incident has changed since this was written.")
        self.revision = revision
        self.changes = changes
