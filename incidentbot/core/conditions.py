"""When a reminder or automation from the config applies."""

from sqlmodel import Session, select

from incidentbot.configuration.schema import Conditions
from incidentbot.core.handlers import is_final
from incidentbot.models.database import IncidentParticipant, IncidentRecord


def met(
    session: Session, conditions: Conditions | None, incident: IncidentRecord
) -> bool:
    """All of the conditions must hold. No conditions means always."""
    if conditions is None:
        return True
    if conditions.severity_is and incident.severity not in conditions.severity_is:
        return False
    if conditions.status_is and incident.status not in conditions.status_is:
        return False
    if conditions.status_is_final and not is_final(incident.status):
        return False
    wanted = conditions.is_security_incident
    if wanted is not None and bool(incident.is_security_incident) != wanted:
        return False
    if conditions.no_roles_claimed:
        claimed = session.exec(
            select(IncidentParticipant.id).where(
                IncidentParticipant.parent == incident.id
            )
        ).first()
        return claimed is None
    return True
