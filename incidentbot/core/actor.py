from dataclasses import dataclass
from enum import StrEnum


class Kind(StrEnum):
    PERSON = "person"  # verified by the chat platform, in this very interaction
    CLIENT = "client"  # anything holding a token, acting for a named person
    SYSTEM = "system"  # the bot itself: reminders, automations, add-ons


@dataclass(frozen=True)
class Actor:
    kind: Kind
    via: str
    user_id: str | None = None
    name: str | None = None
    client: str | None = None
    token_id: str | None = None
    scopes: frozenset[str] = frozenset()

    @classmethod
    def person(cls, user_id: str, name: str | None, via: str) -> "Actor":
        """Only for a click, command or message the chat platform vouches for."""
        return cls(Kind.PERSON, via, user_id, name or user_id)

    @classmethod
    def for_client(
        cls,
        client: str,
        user_id: str,
        name: str | None,
        via: str,
        scopes: frozenset[str],
        token_id: str | None = None,
    ) -> "Actor":
        return cls(
            Kind.CLIENT, via, user_id, name or user_id, client, token_id, scopes
        )

    @classmethod
    def system(cls, name: str) -> "Actor":
        return cls(Kind.SYSTEM, "system", None, name)

    @property
    def label(self) -> str:
        if self.kind is Kind.CLIENT:
            return f"{self.client} for {self.name}"
        return self.name or "Incident Bot"

    def as_dict(self) -> dict:
        """What is stored with an event. Leaves out scopes and token."""
        return {
            "kind": self.kind.value,
            "via": self.via,
            "user_id": self.user_id,
            "name": self.name,
            "client": self.client,
        }
