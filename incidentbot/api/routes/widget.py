"""The pages behind Matrix widgets. See ``incidentbot.matrix.widgets``."""

from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ValidationError
from sqlmodel import Session

from incidentbot.chat.port import current
from incidentbot.configuration.settings import settings
from incidentbot.core import access, queries
from incidentbot.core import commands as c
from incidentbot.core.access import Level
from incidentbot.core.errors import CoreError, Denied, Invalid, NotFound
from incidentbot.core.handlers import is_final, title
from incidentbot.core.proposals import explain
from incidentbot.core.service import execute
from incidentbot.matrix import widgets
from incidentbot.matrix.widgets import Visitor
from incidentbot.models import database as db

FILES = Path(__file__).parent.parent.parent / "templates"
HEADERS = {
    # The page holds no data and runs only its own script.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
_CODES = {"denied": 403, "not_found": 404, "conflict": 409, "changed": 409}


def _turned_on() -> None:
    if not widgets.available():
        raise HTTPException(404, "Not found")


router = APIRouter(
    prefix="/widget", dependencies=[Depends(_turned_on)], include_in_schema=False
)


def _refused(error: Exception) -> HTTPException:
    if isinstance(error, ValidationError):
        return HTTPException(422, explain(error))
    return HTTPException(_CODES.get(error.code, 422), str(error))


@router.get("")
def page() -> FileResponse:
    return FileResponse(FILES / "widget.html", headers=HEADERS)


@router.get("/{name}")
def asset(name: Literal["widget.js", "widget.css"]) -> FileResponse:
    return FileResponse(FILES / name, headers=HEADERS)


class SignIn(BaseModel):
    token: str
    openid_token: str
    server_name: str


@router.post("/session")
def sign_in(body: SignIn) -> dict[str, str]:
    try:
        return {
            "session": widgets.sign_in(body.token, body.openid_token, body.server_name)
        }
    except CoreError as error:
        raise _refused(error) from error


def _visitor(x_widget_session: Annotated[str, Header()] = "") -> Visitor:
    try:
        return widgets.visitor(x_widget_session)
    except CoreError as error:
        raise HTTPException(401, str(error)) from error


Who = Annotated[Visitor, Depends(_visitor)]


def _place(session: Session, who: Visitor) -> db.IncidentRecord | None:
    """The incident of the page's room, or None in the room for announcements."""
    if who.room_id == current().digest_room():
        return None
    found = queries.incident_in(session, who.room_id)
    if found is None:
        raise NotFound("There is no such incident, or you do not have access to it.")
    return queries.incident(session, who.actor, found.id)


@router.get("/api/state")
def state(who: Who) -> dict[str, Any]:
    """What this person may see and do on this page."""
    options = {
        "severities": [{"value": s, "label": s.upper()} for s in settings.severities],
        "statuses": [{"value": s, "label": s.title()} for s in settings.statuses],
        "roles": [{"value": r, "label": title(r)} for r in settings.roles],
    }
    with Session(db.engine) as session:
        level = access.level_of(session, who.actor.user_id)
        if level is Level.NONE:
            raise _refused(Denied("You cannot use Incident Bot in this workspace."))
        try:
            incident = _place(session, who)
            if incident is None:
                if level < Level.MANAGER:
                    return {"page": "report"}
                return {"page": "open", "options": options}
            people = queries.participants(session, who.actor, incident.id)
        except CoreError as error:
            raise _refused(error) from error
        return {
            "page": "incident",
            "options": options,
            "incident": {
                "slug": incident.slug.upper(),
                "description": incident.description,
                "severity": incident.severity,
                "status": incident.status,
                "resolved": is_final(incident.status),
                "workaround": incident.workaround,
                "roles": [
                    {
                        "role": p.role,
                        "name": p.user_name,
                        "me": p.user_id == who.actor.user_id,
                    }
                    for p in people
                ],
            },
        }


class Request(BaseModel):
    action: Literal[
        "report", "open", "join", "leave", "severity", "status", "workaround"
    ]
    fields: dict[str, Any] = {}


def _command(request: Request, who: Visitor, incident_id: int | None) -> c.Command:
    fields = request.fields
    if request.action in {"report", "open"}:
        if incident_id is not None:
            raise Invalid("Do that in the room for announcements.")
        kind = c.SubmitReport if request.action == "report" else c.OpenIncident
        return kind(**fields)
    if incident_id is None:
        raise Invalid("Do that in the incident's own room.")
    match request.action:
        case "join":
            kind, extra = c.AssignRole, {"user_id": who.actor.user_id}
        case "leave":
            kind, extra = c.RemoveRole, {"user_id": who.actor.user_id}
        case "severity":
            kind, extra = c.SetSeverity, {}
        case "status":
            kind, extra = c.SetStatus, {}
        case "workaround":
            kind, extra = c.RecordWorkaround, {}
    # Last, so that the page cannot name another incident or person.
    return kind(**(fields | extra | {"incident_id": incident_id}))


@router.post("/api/action")
def act(
    request: Request, who: Who, idempotency_key: Annotated[str, Header(min_length=8)]
) -> dict[str, str]:
    try:
        with Session(db.engine) as session:
            incident = _place(session, who)
            incident_id = incident.id if incident else None
        done = execute(
            _command(request, who, incident_id),
            who.actor,
            idempotency_key=idempotency_key,
        )
    except (CoreError, ValidationError) as error:
        raise _refused(error) from error
    messages = {
        "report": "Thank you. The team has your report.",
        "open": f"{done.data.get('slug', '').upper()} is open. You will be invited to "
        "its room in a moment.",
    }
    return {"message": messages.get(request.action, "Done.")}
