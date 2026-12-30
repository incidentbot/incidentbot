"""What the core needs to know about people. Each chat platform provides it."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    is_guest: bool = False
    is_external: bool = False  # from another workspace, through Slack Connect
    is_bot: bool = False
    is_deactivated: bool = False
    is_workspace_owner: bool = False


class Directory(Protocol):
    def person(self, user_id: str, *, fresh: bool = False) -> Person | None:
        """Look someone up. ``fresh`` skips any cache."""

    def group_members(self, group_id: str) -> frozenset[str]: ...

    def channel_members(self, channel_id: str) -> frozenset[str]: ...


class EmptyDirectory:
    """Knows nobody, so everyone is refused until a platform is connected."""

    def person(self, user_id: str, *, fresh: bool = False) -> Person | None:
        return None

    def group_members(self, group_id: str) -> frozenset[str]:
        return frozenset()

    def channel_members(self, channel_id: str) -> frozenset[str]:
        return frozenset()


_directory: Directory = EmptyDirectory()


def use(directory: Directory) -> None:
    global _directory
    _directory = directory


def current() -> Directory:
    return _directory
