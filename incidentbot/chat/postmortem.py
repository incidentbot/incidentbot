"""A plain postmortem draft, for when no add-on writes one."""

from datetime import UTC

from sqlmodel import Session

from incidentbot.configuration.settings import settings
from incidentbot.core import queries
from incidentbot.core.actor import Actor
from incidentbot.core.handlers import title
from incidentbot.models.database import IncidentRecord


def _line(text: str | None) -> str:
    """Keep what people wrote on one line, and out of the document's structure."""
    return " ".join((text or "").split()).replace("|", "\\|")


def markdown(session: Session, incident_id: int) -> str:
    system = Actor.system("Incident Bot")
    incident = session.get(IncidentRecord, incident_id)
    people = queries.participants(session, system, incident_id)
    entries = queries.timeline(session, system, incident_id)
    findings = [e for e in entries if e.kind == "finding"]

    def listed(certainty: str) -> list[str]:
        found = [f"- {_line(f.text)}" for f in findings if f.certainty == certainty]
        return found or ["- None recorded"]

    opened = incident.created_at.replace(tzinfo=UTC)
    lines = [
        f"# {incident.slug.upper()}: {_line(incident.description)}",
        "",
        f"- Severity: {incident.severity.upper()}",
        f"- Status: {incident.status.title()}",
        f"- Components: {_line(incident.components)}",
        f"- Impact: {_line(incident.impact) or 'Not recorded'}",
        f"- Opened: {opened:%Y-%m-%d %H:%M} UTC",
    ]
    if incident.resolved_at:
        took = incident.resolved_at - incident.created_at
        minutes = round(took.total_seconds() / 60)
        lines.append(f"- Resolved: {incident.resolved_at:%Y-%m-%d %H:%M} UTC")
        lines.append(f"- Time to resolve: {minutes // 60}h {minutes % 60}m")
    lines += ["", "## People", ""]
    lines += [f"- {title(p.role)}: {_line(p.user_name)}" for p in people] or [
        "- Nobody took a role"
    ]
    lines += ["", "## Workaround", "", _line(incident.workaround) or "None recorded"]
    lines += ["", "## What we confirmed", "", *listed("confirmed")]
    lines += ["", "## What we suspected", "", *listed("suspected")]
    lines += ["", "## What we ruled out", "", *listed("ruled_out")]
    lines += ["", f"## Timeline (UTC, {settings.options.timezone} in chat)", ""]
    lines += [
        f"- {queries.happened_at(e):%Y-%m-%d %H:%M} {_line(e.text or e.title)}"
        for e in entries
    ]
    lines += [
        "",
        "## Root cause",
        "",
        "_To be written._",
        "",
        "## Follow-up actions",
        "",
        "- [ ] _To be written._",
        "",
    ]
    return "\n".join(lines)
