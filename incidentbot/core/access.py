"""Who may do what, before any question of which command it is."""

from enum import IntEnum

from sqlmodel import Session, select

from incidentbot.configuration.settings import settings
from incidentbot.core import directory, preferences
from incidentbot.core.actor import Actor, Kind
from incidentbot.logging import logger
from incidentbot.models import database as db


class Level(IntEnum):
    NONE = 0
    REPORTER = 1  # may report a problem, and sees nothing
    MANAGER = 2  # sees and manages incidents
    OWNER = 3  # also decides who manages, and changes settings


def level_of(session: Session, user_id: str | None) -> Level:
    """
    Work out someone's access from scratch.

    Nothing is remembered between calls, so removing someone takes effect as soon
    as the platform's directory reports it. Any doubt means no access.
    """
    if not user_id:
        return Level.NONE
    try:
        person = directory.current().person(user_id)
        if person is None or person.is_bot or person.is_deactivated:
            return Level.NONE
        if person.is_external:
            return Level.NONE
        return _level(session, person)
    except Exception as error:
        logger.exception("could not check access, refusing", user=user_id, error=error)
        return Level.NONE


def _level(session: Session, person: directory.Person) -> Level:
    if person.id in settings.owner_user_ids:
        return Level.OWNER

    grants = session.exec(select(db.AccessGrant)).all()
    named = {
        g.level
        for g in grants
        if g.subject_type == "user" and g.subject_id == person.id
    }
    if "owner" in named:
        return Level.OWNER
    if "manager" in named:
        return Level.MANAGER

    if person.is_guest:
        # A guest inside a chosen group is not enough: groups get edited by people
        # who are not thinking about incident access.
        allowed = preferences.load(session).guests_can_report
        return Level.REPORTER if allowed else Level.NONE

    groups = [
        g.subject_id
        for g in grants
        if g.subject_type == "group" and g.level == "manager"
    ]
    if any(_in_group(person.id, group) for group in groups):
        return Level.MANAGER
    return Level.REPORTER


def _in_group(user_id: str, group_id: str) -> bool:
    try:
        return user_id in directory.current().group_members(group_id)
    except Exception as error:
        # Gives nobody access, but must not keep everyone from reporting problems.
        logger.exception("could not read a group", group=group_id, error=error)
        return False


def owners(session: Session) -> set[str]:
    """Owners who can still act. Deactivated people do not count."""
    ids = set(settings.owner_user_ids) | set(
        session.exec(
            select(db.AccessGrant.subject_id).where(db.AccessGrant.level == "owner")
        )
    )
    return {id for id in ids if level_of(session, id) is Level.OWNER}


def has_owner(session: Session) -> bool:
    """
    Whether anyone can still act as an owner. If in doubt, yes.

    ``owners`` leaves out people it cannot look up, which is right for giving access
    but would let someone take over while the platform's directory is failing.
    """
    ids = set(settings.owner_user_ids) | set(
        session.exec(
            select(db.AccessGrant.subject_id).where(db.AccessGrant.level == "owner")
        )
    )
    for id in ids:
        try:
            person = directory.current().person(id, fresh=True)
        except Exception as error:
            logger.exception("could not look up an owner", user=id, error=error)
            return True
        if person and not (
            person.is_bot or person.is_deactivated or person.is_external
        ):
            return True
    return False


def can_see(
    session: Session,
    actor: Actor,
    incident: db.IncidentRecord,
    level: Level | None = None,
) -> bool:
    """Pass ``level`` when checking many incidents for one person."""
    if actor.kind is Kind.SYSTEM:
        return True
    if level is None:
        level = level_of(session, actor.user_id)
    if level < Level.MANAGER:
        return False
    if not (incident.restricted or incident.is_security_incident):
        return True
    if level is Level.OWNER or incident.created_by == actor.user_id:
        return True

    holds_role = session.exec(
        select(db.IncidentParticipant).where(
            db.IncidentParticipant.parent == incident.id,
            db.IncidentParticipant.user_id == actor.user_id,
        )
    ).first()
    if holds_role:
        return True
    if not incident.channel_id:
        return False
    try:
        members = directory.current().channel_members(incident.channel_id)
        return actor.user_id in members
    except Exception as error:
        logger.exception(
            "could not read channel members, hiding a private incident",
            incident=incident.slug,
            error=error,
        )
        return False
