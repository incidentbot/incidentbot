"""Creates GitLab incidents or issues, keeps them in step, and writes postmortems."""

import re
from typing import Any, Literal

import gitlab
from pydantic import BaseModel, ConfigDict

from incidentbot.addons.base import (
    Action,
    Addon,
    AddonConfig,
    AddonEnv,
    Field,
    Permissions,
    Problem,
    calling,
    ticket_label,
    ticket_labels,
    is_private,
)
from incidentbot.addons.document import Facts, collect_pins, when
from incidentbot.chat.message import Button, Buttons, Header, Message, Text, esc
from incidentbot.core.outbox import Permanent
from incidentbot.logging import logger
from incidentbot.models.database import GitlabIssueRecord

SEVERITIES = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]


class StatusMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_status: str
    # What to do with the issue: close or reopen.
    gitlab_status: Literal["close", "reopen"] | None = None
    gitlab_labels: list[str] = []


class SeverityMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_severity: str
    gitlab_severity: SEVERITIES | None = None
    gitlab_labels: list[str] = []


class Config(AddonConfig):
    project_id: int
    issue_type: Literal["incident", "issue"] = "incident"
    auto_create_incident: bool = False
    auto_create_postmortem: bool = False
    # Also act, unasked, on private and security incidents. Their issues are always
    # confidential.
    include_private_incidents: bool = False
    incident_confidential: bool = False
    labels: list[str] = []
    security_labels: list[str] = []
    # How the label that ties an issue to its channel looks.
    label_template: str = "{channel_name}"
    permissions: Permissions | None = None
    status_mapping: list[StatusMapping] = []
    severity_mapping: list[SeverityMapping] = []


class Env(AddonEnv):
    GITLAB_URL: str | None = None
    GITLAB_API_TOKEN: str | None = None


SET_SEVERITY = """
mutation($projectPath: ID!, $severity: IssuableSeverity!, $iid: String!) {
    issueSetSeverity(input: {iid: $iid, severity: $severity, projectPath: $projectPath}) {
        errors
    }
}
"""
ADD_LINK = """
mutation($input: IssuableResourceLinkCreateInput!) {
    issuableResourceLinkCreate(input: $input) { errors }
}
"""


def relabel(current: list[str], new: list[str]) -> list[str]:
    """Add labels. A scoped one (status::x) replaces others in its scope."""
    scopes = {label.rsplit("::", 1)[0] for label in new if "::" in label}
    kept = [
        label
        for label in current
        if "::" not in label or label.rsplit("::", 1)[0] not in scopes
    ]
    return list(dict.fromkeys(kept + new))


def _cell(text: str | None) -> str:
    """Text people wrote, kept inside its table cell and free of commands."""
    flat = " ".join((text or "").split()).replace("|", "\\|")
    # GitLab runs quick actions such as /close, and pings on @all.
    return flat.replace("@", "@\u200b").lstrip("/")


class GitLab(Addon):
    name = "gitlab"
    title = "GitLab"
    Env = Env
    writes_postmortems = True
    events = frozenset(
        {
            "incident.ready",
            "incident.severity_changed",
            "incident.status_changed",
        }
    )

    def missing(self) -> list[str]:
        return [name for name, value in self.env if not value]

    def _project(self):
        client = gitlab.Gitlab(
            url=self.env.GITLAB_URL, private_token=self.env.GITLAB_API_TOKEN, timeout=30
        )
        with calling(self.title):
            return client.projects.get(self.config.project_id)

    def _graphql(self, query: str, variables: dict[str, Any], field: str) -> None:
        with calling(self.title):
            client = gitlab.GraphQL(
                url=self.env.GITLAB_URL, token=self.env.GITLAB_API_TOKEN, timeout=30
            )
            answer = client.execute(query, variable_values=variables)
        if errors := (answer.get(field) or {}).get("errors"):
            raise Permanent(f"GitLab refused: {errors}")

    def check(self) -> list[Problem]:
        try:
            self._project()
        except Exception as error:
            return [
                Problem(
                    f"Could not open GitLab project {self.config.project_id}: {error}",
                    "Check addons.gitlab.project_id, GITLAB_URL, and that "
                    "GITLAB_API_TOKEN has the api scope and access to the project.",
                )
            ]
        return []

    def _label(self, name: str) -> str:
        return self.config.label_template.format(channel_name=name)

    def _issues(self, project, incident) -> list:
        with calling(self.title):
            return [
                issue
                for mark in ticket_labels(incident)
                for issue in project.issues.list(
                    labels=[self._label(mark)], get_all=True
                )
            ]

    def _status(self, status: str) -> StatusMapping | None:
        found = (
            m
            for m in self.config.status_mapping
            if m.incident_status.lower() == status.lower()
        )
        return next(found, None)

    def _severity(self, severity: str) -> SeverityMapping | None:
        found = (
            m
            for m in self.config.severity_mapping
            if m.incident_severity.lower() == severity.lower()
        )
        return next(found, None)

    # ── Creating ──────────────────────────────────────────────────────────────

    def actions(self) -> list[Action]:
        kind = self.config.issue_type
        return [
            Action(
                "create_issue",
                f"Create GitLab {kind.title()}",
                f"create a GitLab {kind}",
                run=self._create,
                form=lambda incident: [
                    Field(
                        "summary",
                        "Issue summary",
                        initial=incident and (incident.channel_name or incident.slug),
                    ),
                    Field(
                        "description",
                        "Issue description",
                        "long",
                        initial=incident and incident.description,
                    ),
                ],
            )
        ]

    def _create(self, incident, params: dict[str, Any], by: str, delivery) -> None:
        project = self._project()
        severity, status = (
            self._severity(incident.severity),
            self._status(incident.status),
        )
        labels = [
            *self.config.labels,
            self._label(ticket_label(incident)),
            *(severity.gitlab_labels if severity else []),
            *(status.gitlab_labels if status else []),
            *(self.config.security_labels if incident.is_security_incident else []),
        ]

        def create() -> dict[str, Any]:
            made = project.issues.create(
                {
                    "title": " ".join(params["summary"].split())[:255],
                    "description": params["description"],
                    "labels": labels,
                    "issue_type": self.config.issue_type,
                    "confidential": self.config.incident_confidential
                    or is_private(incident),
                }
            )
            return {"id": made.id, "iid": made.iid, "url": made.web_url}

        made = self.create(delivery, "issue", create)
        self.save(
            GitlabIssueRecord(
                id=str(made["id"]),
                iid=str(made["iid"]),
                parent=incident.id,
                url=made["url"],
            )
        )
        message = Message(
            f"A GitLab issue has been created for this incident: {made['url']}",
            [
                Header(
                    f"A GitLab {self.config.issue_type} has been created for this "
                    "incident."
                ),
                Text(f"*Summary:* {esc(params['summary'])}"),
                Buttons([Button("View Issue", url=made["url"], style="primary")]),
            ],
        )
        self.say(delivery, incident, "message", message, pin=True)
        if self.config.issue_type != "incident":
            return
        if severity and severity.gitlab_severity:
            self._set_severity(
                delivery, project, str(made["iid"]), severity.gitlab_severity
            )
        links = {
            "Incident Channel": incident.link,
            "Additional Comms Channel": incident.additional_comms_channel_link,
        }
        for label, url in links.items():
            if url:
                delivery.attempt(
                    f"link {label}",
                    lambda label=label, url=url: self._graphql(
                        ADD_LINK,
                        {
                            "input": {
                                "id": f"gid://gitlab/Issue/{made['id']}",
                                "link": url,
                                "linkText": label,
                                "linkType": "general",
                            }
                        },
                        "issuableResourceLinkCreate",
                    ),
                )

    def _set_severity(self, delivery, project, iid: str, severity: str) -> None:
        delivery.attempt(
            f"severity {iid}",
            lambda: self._graphql(
                SET_SEVERITY,
                {
                    "iid": iid,
                    "severity": severity,
                    "projectPath": project.path_with_namespace,
                },
                "issueSetSeverity",
            ),
            repeatable=True,
        )

    # ── Events ────────────────────────────────────────────────────────────────

    def _unasked(self, incident) -> bool:
        return self.config.include_private_incidents or not is_private(incident)

    def on_incident_ready(self, event, incident, delivery) -> None:
        if self.config.auto_create_incident and self._unasked(incident):
            params = {
                "summary": incident.description,
                "description": incident.link or incident.slug,
            }
            self._create(incident, params, "auto", delivery)

    def _change(self, delivery, incident, labels: list[str], state=None) -> list:
        """Change every issue that carries the incident's label."""
        project = self._project()
        issues = self._issues(project, incident)

        def save(issue) -> None:
            with calling(self.title):
                issue.labels = relabel(issue.labels, labels)
                if state:
                    issue.state_event = state
                issue.save()

        for issue in issues:
            delivery.attempt(
                f"issue {issue.iid}", lambda i=issue: save(i), repeatable=True
            )
        logger.info("updated gitlab issues", count=len(issues), incident=incident.slug)
        return [(project, issue) for issue in issues]

    def on_incident_status_changed(self, event, incident, delivery) -> None:
        mapping = self._status(event.payload["to"])
        if mapping and (mapping.gitlab_labels or mapping.gitlab_status):
            self._change(
                delivery, incident, mapping.gitlab_labels, mapping.gitlab_status
            )

    def on_incident_severity_changed(self, event, incident, delivery) -> None:
        mapping = self._severity(event.payload["to"])
        if not mapping or not (mapping.gitlab_labels or mapping.gitlab_severity):
            return
        for project, issue in self._change(delivery, incident, mapping.gitlab_labels):
            if mapping.gitlab_severity and self.config.issue_type == "incident":
                self._set_severity(
                    delivery, project, str(issue.iid), mapping.gitlab_severity
                )

    # ── Postmortem ────────────────────────────────────────────────────────────

    def writes_unasked(self, incident) -> bool:
        return self.config.auto_create_postmortem and self._unasked(incident)

    def on_postmortem_requested(self, event, incident, delivery) -> None:
        collect_pins(incident)
        project = self._project()
        issues = self._issues(project, incident)
        if not issues:
            raise Permanent(
                f"no issue carries the label {self._label(ticket_label(incident))}; create one first"
            )
        issue = issues[0]
        facts = Facts.gather(incident, *self.people_and_timeline(incident))
        images = {}
        for entry in facts.timeline:
            if entry.image:
                images[entry.id] = delivery.attempt(
                    f"image {entry.id}", lambda e=entry: self._upload(project, e)
                )
        body = self._postmortem(facts, images)

        def create() -> str:
            note = issue.notes.create({"body": body})
            return f"{issue.web_url}#note_{note.id}"

        self.postmortem_done(incident, self.create(delivery, "note", create))

    def _upload(self, project, entry) -> str:
        name = re.sub(r"[^\w.\-]+", "_", entry.title or "image")
        name = name if "." in name else f"{name}.png"
        with calling(self.title, creates=True):
            answer = project.manager.gitlab.http_post(
                f"/projects/{project.id}/uploads",
                files={"file": (name, entry.image, entry.mimetype)},
            )
        return answer["markdown"]

    @staticmethod
    def _postmortem(facts: Facts, images: dict) -> str:
        i = facts.incident

        def listed(certainty: str) -> str:
            found = facts.findings(certainty)
            return "\n".join(f"- {_cell(f)}" for f in found) or "*None recorded.*"

        people = "\n".join(f"| {role} | {_cell(name)} |" for role, name in facts.people)
        rows = "\n".join(
            f"| {when(e)} | {images.get(e.id) or _cell(e.text or e.title)} |"
            for e in facts.timeline
        )
        return "\n\n".join(
            [
                f"## 📋 Post-Mortem: {_cell(facts.heading)}",
                "### Incident Overview",
                f"Description: {_cell(i.description)}",
                f"Severity: {i.severity}",
                f"Duration: {facts.duration}",
                f"Impact: {_cell(i.impact) or 'N/A'}",
                f"Components: {_cell(i.components) or 'N/A'}",
                f"Workaround: {_cell(i.workaround) or 'None recorded'}",
                "### 👥 Participants",
                f"| Role | User |\n|------|------|\n{people}"
                if people
                else "*No participants recorded.*",
                "### ✅ Confirmed",
                listed("confirmed"),
                "### ❔ Suspected",
                listed("suspected"),
                "### ⏱️ Timeline",
                f"| Timestamp | Event |\n|-----------|-------|\n{rows}"
                if rows
                else "*No timeline events recorded.*",
                "### 📝 Action Items",
                "*To be filled in by the team*",
                "### 🔍 Root Cause Analysis",
                "*To be filled in by the team*",
                "### 🛠️ Preventive Measures",
                "*To be filled in by the team*",
            ]
        )


def addon(section: dict) -> GitLab:
    return GitLab(Config(**section))
