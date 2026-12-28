"""Creates Jira issues for incidents and keeps their status in step."""

from typing import Any

from pydantic import BaseModel, ConfigDict

from incidentbot.addons.atlassian import AtlassianEnv
from incidentbot.addons.base import (
    Action,
    Addon,
    AddonConfig,
    Field,
    Permissions,
    Problem,
    calling,
    ticket_label,
    ticket_labels,
    is_private,
)
from incidentbot.chat.message import Button, Buttons, Header, Message, Text, esc
from incidentbot.core.outbox import Permanent
from incidentbot.logging import logger
from incidentbot.models.database import JiraIssueRecord


class StatusMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    incident_status: str
    jira_status: str


class Config(AddonConfig):
    project: str
    auto_create_issue: bool = False
    # Used for automatic issues. Defaults to the first of issue_types.
    auto_create_issue_type: str | None = None
    # Also create issues, unasked, for private and security incidents.
    include_private_incidents: bool = False
    issue_types: list[str] | None = None
    labels: list[str] = []
    # Offered in the form when set. Not every Jira project allows them.
    priorities: list[str] | None = None
    permissions: Permissions | None = None
    status_mapping: list[StatusMapping] = []


class Jira(Addon):
    name = "jira"
    title = "Jira"
    Env = AtlassianEnv
    events = frozenset({"incident.ready", "incident.status_changed"})

    def missing(self) -> list[str]:
        return self.env.missing()

    @property
    def _api(self):
        return self.env.client("jira")

    def _types(self) -> list[str]:
        if self.config.issue_types:
            return self.config.issue_types
        with calling(self.title):
            project = self._api.get(f"rest/api/2/project/{self.config.project}")
        return [t["name"] for t in project["issueTypes"] if not t.get("subtask")]

    def check(self) -> list[Problem]:
        try:
            self._api.get(f"rest/api/2/project/{self.config.project}")
        except Exception as error:
            return [
                Problem(
                    f"Could not open the Jira project {self.config.project}: {error}",
                    "Check addons.jira.project, the ATLASSIAN_ variables, and that "
                    "the account can see the project.",
                )
            ]
        return []

    # ── Creating ──────────────────────────────────────────────────────────────

    def _form(self, incident) -> list[Field]:
        types = self.config.issue_types or (self._types() if incident else [])
        fields = [
            Field(
                "summary",
                "Issue summary",
                initial=incident and incident.description,
            ),
            Field("description", "Issue description", "long"),
            Field(
                "issue_type",
                "Issue type",
                "choice",
                choices=[(t, t) for t in types],
                initial=types[0] if types else None,
            ),
        ]
        if self.config.priorities:
            choices = [(p, p) for p in self.config.priorities]
            fields.append(
                Field("priority", "Priority", "choice", required=False, choices=choices)
            )
        return fields

    def actions(self) -> list[Action]:
        return [
            Action(
                "create_issue",
                "Create Jira Issue",
                "create a Jira issue",
                run=self._create,
                form=self._form,
            )
        ]

    def _create(self, incident, params: dict[str, Any], by: str, delivery) -> None:
        fields = {
            "project": {"key": self.config.project},
            "summary": " ".join(params["summary"].split())[:255],
            "description": params["description"],
            "issuetype": {"name": params["issue_type"]},
            "labels": [*self.config.labels, ticket_label(incident)],
        }
        if params.get("priority"):
            fields["priority"] = {"name": params["priority"]}
        key = self.create(
            delivery,
            "issue",
            lambda: self._api.post("rest/api/2/issue", data={"fields": fields})["key"],
        )
        url = f"{self.env.site}/browse/{key}"
        self.save(JiraIssueRecord(key=key, parent=incident.id, url=url))
        summary = esc(params["summary"])
        message = Message(
            f"A Jira issue has been created for this incident: {url}",
            [
                Header("A Jira issue has been created for this incident."),
                Text(
                    f"*Key:* {key}\n*Summary:* {summary}\n*Type:* {fields['issuetype']['name']}"
                ),
                Buttons([Button("View Issue", url=url, style="primary")]),
            ],
        )
        self.say(delivery, incident, "message", message, pin=True)

    # ── Events ────────────────────────────────────────────────────────────────

    def on_incident_ready(self, event, incident, delivery) -> None:
        if not self.config.auto_create_issue:
            return
        if is_private(incident) and not self.config.include_private_incidents:
            return
        params = {
            "summary": incident.description,
            "description": incident.link or incident.slug,
            "issue_type": self.config.auto_create_issue_type or self._types()[0],
        }
        self._create(incident, params, "auto", delivery)

    def on_incident_status_changed(self, event, incident, delivery) -> None:
        wanted = next(
            (
                m.jira_status
                for m in self.config.status_mapping
                if m.incident_status.lower() == event.payload["to"].lower()
            ),
            None,
        )
        if wanted is None:
            return
        marks = ", ".join(f'"{mark}"' for mark in ticket_labels(incident))
        jql = f'project = "{self.config.project}" AND labels IN ({marks})'
        with calling(self.title):
            found = self._api.get(
                "rest/api/2/search/jql",
                params={"jql": jql, "fields": "status", "maxResults": 100},
            )
        for issue in found.get("issues", []):
            now = ((issue.get("fields") or {}).get("status") or {}).get("name", "")
            if now.lower() != wanted.lower():
                delivery.attempt(
                    f"move {issue['key']}",
                    lambda key=issue["key"]: self._move(key, wanted),
                    repeatable=True,
                )

    def _move(self, key: str, wanted: str) -> None:
        path = f"rest/api/2/issue/{key}/transitions"
        with calling(self.title):
            for step in self._api.get(path)["transitions"]:
                names = {step["name"].lower(), step["to"]["name"].lower()}
                if wanted.lower() in names:
                    self._api.post(path, data={"transition": {"id": step["id"]}})
                    logger.info("moved a jira issue", key=key, status=wanted)
                    return
        raise Permanent(f"{key} cannot move to {wanted} from where it is")


def addon(section: dict) -> Jira:
    return Jira(Config(**section))
