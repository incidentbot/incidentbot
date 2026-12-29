"""
The API. Each write is one core command, so the core decides what happens to it:
some are done at once, and the rest wait for a person to approve them in chat.
"""

import inspect
from collections.abc import Iterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request, Response
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from sqlmodel import Session

from incidentbot.api import views as v
from incidentbot.api.door import API
from incidentbot.api.errors import RESPONSES
from incidentbot.configuration.settings import settings
from incidentbot.core import commands as c
from incidentbot.core import queries
from incidentbot.core.actor import Actor
from incidentbot.core.errors import Invalid
from incidentbot.core.proposals import explain
from incidentbot.core.service import execute
from incidentbot.models import database as db


def _caller(request: Request) -> Actor:
    return request.scope["actor"]


def _session() -> Iterator[Session]:
    with Session(db.engine) as session:
        yield session


Caller = Annotated[Actor, Depends(_caller)]
Reading = Annotated[Session, Depends(_session)]

# The door has checked the token already. This only tells the API's description.
router = APIRouter(
    prefix=API,
    dependencies=[Depends(HTTPBearer(auto_error=False))],
    responses=RESPONSES,
    generate_unique_id_function=lambda route: route.name,
)


# ── Reading ───────────────────────────────────────────────────────────────────


@router.get("/me", tags=["Me"], summary="Who this token acts for")
def me(actor: Caller, session: Reading) -> v.Me:
    return v.Me.of(session, actor)


class Options(BaseModel):
    statuses: list[str]
    severities: list[str]
    roles: list[str]


@router.get("/options", tags=["Me"], summary="Statuses, severities and roles in use")
def options() -> Options:
    return Options(
        statuses=list(settings.statuses),
        severities=list(settings.severities),
        roles=list(settings.roles),
    )


@router.get("/incidents", tags=["Incidents"], summary="Find incidents, newest first")
def list_incidents(
    actor: Caller,
    session: Reading,
    state: Literal["open", "resolved", "all"] = "all",
    search: Annotated[str | None, Query(max_length=200)] = None,
    severity: str | None = None,
    service_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> v.IncidentPage:
    page = queries.incidents(
        session,
        actor,
        open={"open": True, "resolved": False}.get(state),
        search=search,
        severity=severity,
        service_id=service_id,
        limit=limit,
        cursor=cursor,
    )
    return v.IncidentPage(
        incidents=[v.Incident.of(row) for row in page.items],
        next_cursor=page.next_cursor,
    )


@router.get("/incidents/{incident_id}", tags=["Incidents"], summary="Get an incident")
def get_incident(actor: Caller, session: Reading, incident_id: int) -> v.IncidentDetail:
    return v.IncidentDetail.load(session, actor, incident_id)


@router.get(
    "/incidents/{incident_id}/timeline",
    tags=["Timeline"],
    summary="Get the timeline, oldest first",
)
def get_timeline(actor: Caller, session: Reading, incident_id: int) -> list[v.Entry]:
    return [v.Entry.of(e) for e in queries.timeline(session, actor, incident_id)]


@router.get(
    "/incidents/{incident_id}/roles", tags=["Roles"], summary="Who holds which role"
)
def get_roles(actor: Caller, session: Reading, incident_id: int) -> list[v.Role]:
    return [v.Role.of(p) for p in queries.participants(session, actor, incident_id)]


@router.get(
    "/incidents/{incident_id}/reminders",
    tags=["Reminders"],
    summary="List active reminders",
)
def get_reminders(
    actor: Caller, session: Reading, incident_id: int
) -> list[v.Reminder]:
    return [v.Reminder.of(r) for r in queries.reminders(session, actor, incident_id)]


@router.get(
    "/incidents/{incident_id}/actions",
    tags=["Add-ons"],
    summary="What add-ons can do for this incident",
)
def get_actions(
    actor: Caller, session: Reading, incident_id: int
) -> list[v.AddonAction]:
    return v.addon_actions(queries.incident(session, actor, incident_id))


@router.get(
    "/incidents/{incident_id}/actions/{addon}/{action}",
    tags=["Add-ons"],
    summary="What to fill in for one action, with its choices",
)
def get_action_form(
    actor: Caller, session: Reading, incident_id: int, addon: str, action: str
) -> v.AddonAction:
    return v.addon_form(session, actor, incident_id, addon, action)


@router.get("/reports", tags=["Reports"], summary="List reports, newest first")
def list_reports(
    actor: Caller,
    session: Reading,
    status: Literal["new", "opened", "closed", "all"] = "new",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[v.Report]:
    wanted = None if status == "all" else status
    rows = queries.reports(session, actor, status=wanted, limit=limit)
    return [v.Report.of(session, actor, row) for row in rows]


@router.get("/reports/{report_id}", tags=["Reports"], summary="Get a report")
def get_report(actor: Caller, session: Reading, report_id: int) -> v.Report:
    return v.Report.of(session, actor, queries.report(session, actor, report_id))


@router.get(
    "/proposals",
    tags=["Proposals"],
    summary="List what waits for a person. They decide in chat",
)
def list_proposals(
    actor: Caller, session: Reading, incident_id: int | None = None
) -> list[v.Proposal]:
    rows = queries.pending_proposals(session, actor, incident_id=incident_id)
    return [v.Proposal.of(session, actor, row) for row in rows]


@router.get(
    "/proposals/{proposal_id}", tags=["Proposals"], summary="See what was decided"
)
def get_proposal(actor: Caller, session: Reading, proposal_id: int) -> v.Proposal:
    row = queries.proposal(session, actor, proposal_id)
    return v.Proposal.of(session, actor, row)


@router.get("/services", tags=["Services"], summary="List service profiles")
def list_services(actor: Caller, session: Reading) -> list[v.Service]:
    return [v.Service.of(row) for row in queries.services(session, actor)]


@router.get("/on-call", tags=["Services"], summary="Who is on call now")
def get_on_call(actor: Caller, session: Reading) -> list[v.OnCall]:
    return [v.OnCall.of(one) for one in queries.on_call(session, actor)]


@router.get("/metrics", tags=["Metrics"], summary="Counts and time to resolve")
def get_metrics(
    actor: Caller,
    session: Reading,
    days: Annotated[int | None, Query(ge=1, le=3650)] = None,
) -> v.Metrics:
    return v.Metrics.of(queries.metrics(session, actor, days))


# ── Writing ───────────────────────────────────────────────────────────────────


class Waiting(BaseModel):
    proposal_id: int
    summary: str


class Done(BaseModel):
    status: Literal["done"] = "done"
    result: dict[str, Any]


class Proposed(BaseModel):
    """A person has to approve it in chat first."""

    status: Literal["proposed"] = "proposed"
    proposal: Waiting


_INCIDENT = "/incidents/{incident_id}"
# method, path, command, tag, and the status when it is done at once
WRITES: list[tuple[str, str, type[c.Command], str, int]] = [
    ("POST", "/incidents", c.OpenIncident, "Incidents", 201),
    ("PATCH", _INCIDENT, c.UpdateDetails, "Incidents", 200),
    ("PUT", f"{_INCIDENT}/status", c.SetStatus, "Incidents", 200),
    ("PUT", f"{_INCIDENT}/severity", c.SetSeverity, "Incidents", 200),
    ("PUT", f"{_INCIDENT}/workaround", c.RecordWorkaround, "Incidents", 200),
    ("PATCH", f"{_INCIDENT}/contacts", c.SetReleaseContacts, "Incidents", 200),
    ("POST", f"{_INCIDENT}/updates", c.PostUpdate, "Incidents", 201),
    ("POST", f"{_INCIDENT}/timeline", c.AddTimelineEntry, "Timeline", 201),
    (
        "PUT",
        f"{_INCIDENT}/timeline/{{entry_id}}/certainty",
        c.SetCertainty,
        "Timeline",
        200,
    ),
    (
        "DELETE",
        f"{_INCIDENT}/timeline/{{entry_id}}",
        c.RemoveTimelineEntry,
        "Timeline",
        200,
    ),
    ("POST", f"{_INCIDENT}/roles", c.AssignRole, "Roles", 201),
    ("DELETE", f"{_INCIDENT}/roles/{{role}}/{{user_id}}", c.RemoveRole, "Roles", 200),
    ("POST", f"{_INCIDENT}/reminders", c.SetReminder, "Reminders", 201),
    (
        "POST",
        f"{_INCIDENT}/reminders/{{key}}/snooze",
        c.SnoozeReminder,
        "Reminders",
        200,
    ),
    ("DELETE", f"{_INCIDENT}/reminders/{{key}}", c.StopReminder, "Reminders", 200),
    ("POST", f"{_INCIDENT}/postmortem", c.CreatePostmortem, "Postmortem", 200),
    ("POST", f"{_INCIDENT}/postmortem/sync", c.SyncPostmortem, "Postmortem", 200),
    ("POST", f"{_INCIDENT}/channel/export", c.ExportChannel, "Channel", 200),
    ("POST", f"{_INCIDENT}/channel/archive", c.ArchiveChannel, "Channel", 200),
    (
        "POST",
        f"{_INCIDENT}/actions/{{addon}}/{{action}}",
        c.RunAddonAction,
        "Add-ons",
        200,
    ),
    ("POST", "/reports", c.SubmitReport, "Reports", 201),
    ("POST", "/reports/{report_id}/close", c.CloseReport, "Reports", 200),
]

Reason = Annotated[
    str | None,
    Field(max_length=2000, description="Shown to whoever approves this."),
]


def _body(command: type[c.Command], in_path: set[str]) -> type[BaseModel]:
    """The command's own fields, less the ones in the path."""
    fields = {
        name: (field.annotation, field)
        for name, field in command.model_fields.items()
        if name not in in_path
    }
    return create_model(
        command.__name__,
        __config__=ConfigDict(extra="forbid"),
        reason=(Reason, None),
        **fields,
    )


def _add_write(
    method: str, path: str, command: type[c.Command], tag: str, done: int
) -> None:
    in_path = [
        name for name in command.model_fields if f"{{{name}}}" in path.split("/")
    ]
    body_type = _body(command, set(in_path))
    needs_body = any(f.is_required() for f in body_type.model_fields.values())

    def write(actor: Actor, response: Response, idempotency_key, body, **ids):
        sent = body.model_dump(exclude_unset=True) if body else {}
        reason = sent.pop("reason", None)
        try:
            wanted = command(**ids, **sent)
        except ValidationError as error:
            raise Invalid(explain(error)) from error
        result = execute(
            wanted,
            actor,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        if result.replayed:
            response.headers["Idempotent-Replayed"] = "true"
        if result.proposed:
            response.status_code = 202
            return Proposed(proposal=Waiting(**result.data))
        response.status_code = done
        return Done(result=result.data)

    # FastAPI reads a route's parameters from its signature.
    P = inspect.Parameter
    key_type = Annotated[
        str | None,
        Header(max_length=200, description="Sending it again changes nothing."),
    ]
    named = {
        "actor": (Caller, P.empty),
        "response": (Response, P.empty),
        "body": (body_type, P.empty)
        if needs_body
        else (Annotated[body_type | None, Body()], None),
        "idempotency_key": (key_type, None),
    } | {
        name: (Annotated[command.model_fields[name].annotation, Path()], P.empty)
        for name in in_path
    }
    write.__signature__ = inspect.Signature(
        [
            P(name, P.KEYWORD_ONLY, annotation=kind, default=default)
            for name, (kind, default) in named.items()
        ]
    )
    write.__name__ = command.__name__
    router.add_api_route(
        path,
        write,
        methods=[method],
        tags=[tag],
        summary=command.summary.capitalize(),
        response_model=Done | Proposed,
        responses={202: {"model": Proposed, "description": "Waits for approval"}},
        status_code=done,
    )


for _write in WRITES:
    _add_write(*_write)
