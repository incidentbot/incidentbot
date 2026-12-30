"""What the postmortem writers share: the facts, before any format."""

from dataclasses import dataclass
from datetime import UTC, datetime

from incidentbot.chat.port import current
from incidentbot.chat.subscriber import clock, local_time
from incidentbot.core import queries
from incidentbot.core.handlers import title
from incidentbot.logging import logger
from incidentbot.models.database import IncidentEvent, IncidentRecord


@dataclass(frozen=True)
class Facts:
    incident: IncidentRecord
    people: list[tuple[str, str]]  # role, name
    timeline: list[IncidentEvent]

    @classmethod
    def gather(cls, incident, people, timeline) -> "Facts":
        return cls(incident, [(title(p.role), p.user_name) for p in people], timeline)

    @property
    def heading(self) -> str:
        i = self.incident
        return f"{local_time():%Y-%m-%d} - {i.slug.upper()} - {i.description}"

    @property
    def duration(self) -> str:
        """From opening until it was resolved, or until now."""
        end = self.incident.resolved_at or datetime.now(UTC).replace(tzinfo=None)
        minutes = int((end - self.incident.created_at).total_seconds()) // 60
        return f"{minutes // 60}h{minutes % 60}m"

    def findings(self, certainty: str) -> list[str]:
        return [
            e.text
            for e in self.timeline
            if e.kind == "finding" and e.certainty == certainty
        ]


def when(entry: IncidentEvent) -> str:
    return clock(queries.happened_at(entry))


def collect_pins(incident: IncidentRecord) -> None:
    """Save pinned messages the bot missed, so the document has them."""
    try:
        current().collect_pins(incident)
    except Exception as error:
        logger.exception("could not collect pinned messages", error=error)
