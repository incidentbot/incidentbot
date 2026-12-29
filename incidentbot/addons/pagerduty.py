"""Pages teams through PagerDuty, and resolves the pages when the incident ends."""

from datetime import UTC, datetime

from pagerduty import RestApiV2Client
from sqlmodel import Session, select

from incidentbot.addons.base import (
    Action,
    Addon,
    AddonConfig,
    AddonEnv,
    Field,
    Permissions,
    Problem,
    calling,
    is_private,
)
from incidentbot.chat.message import Button, Buttons, Message, Text, esc
from incidentbot.core.extensions import OnCall
from incidentbot.core.outbox import Permanent
from incidentbot.models import database as db

PRIORITIES = [("low", "Low"), ("high", "High")]


class Config(AddonConfig):
    # Escalation policies to page, by name or ID, whenever an incident opens.
    auto_page_policies: list[str] = []
    permissions: Permissions | None = None


class Env(AddonEnv):
    PAGERDUTY_API_TOKEN: str | None = None
    PAGERDUTY_API_USERNAME: str | None = None


class PagerDuty(Addon):
    name = "pagerduty"
    title = "PagerDuty"
    Env = Env
    events = frozenset({"incident.ready", "incident.status_changed"})

    def missing(self) -> list[str]:
        return [name for name, value in self.env if not value]

    def _client(self) -> RestApiV2Client:
        return RestApiV2Client(
            self.env.PAGERDUTY_API_TOKEN, default_from=self.env.PAGERDUTY_API_USERNAME
        )

    def _policies(self) -> list[dict]:
        with calling(self.title):
            return list(self._client().iter_all("escalation_policies"))

    def check(self) -> list[Problem]:
        try:
            self._policies()
        except Exception as error:
            return [
                Problem(
                    f"Could not read escalation policies from PagerDuty: {error}",
                    "Check PAGERDUTY_API_TOKEN, and that PAGERDUTY_API_USERNAME is the "
                    "email address of a user in the account.",
                )
            ]
        return []

    def on_call(self) -> list[OnCall]:
        with calling(self.title):
            shifts = list(self._client().iter_all("oncalls"))
        # Someone in two schedules of one team is listed once.
        return list(
            {
                OnCall(
                    shift["escalation_policy"]["summary"],
                    shift["escalation_level"],
                    shift["user"]["summary"],
                )
                for shift in shifts
            }
        )

    def actions(self) -> list[Action]:
        def form(incident) -> list[Field]:
            names = [p["name"] for p in self._policies()] if incident else []
            return [
                Field(
                    "escalation_policy",
                    "Team to page",
                    "choice",
                    choices=[(n, n) for n in names],
                ),
                Field(
                    "priority", "Urgency", "choice", choices=PRIORITIES, initial="low"
                ),
            ]

        return [
            Action(
                "page_policy", "Page On-call", "page a team", run=self._page, form=form
            )
        ]

    def _page(self, incident, params, by: str, delivery) -> None:
        self._page_policy(
            incident, params["escalation_policy"], params["priority"], by, delivery
        )

    def _page_policy(self, incident, wanted, priority, by, delivery) -> None:
        policy = next(
            (p for p in self._policies() if wanted in (p["name"], p["id"])), None
        )
        if policy is None:
            raise Permanent(f"PagerDuty has no escalation policy {wanted}")
        if not policy.get("services"):
            raise Permanent(f"no PagerDuty service uses the policy {wanted}")
        # People outside the channel read this, so a private incident gives no hint.
        name = (
            incident.slug
            if is_private(incident)
            else (incident.channel_name or incident.slug)
        )
        where = f" Link: {incident.link}" if incident.link else ""

        def create() -> str:
            made = self._client().rpost(
                "/incidents",
                json={
                    "incident": {
                        "type": "incident",
                        "title": f"Incident {name} has been started and a page has "
                        "been issued for assistance.",
                        "service": {
                            "id": policy["services"][0]["id"],
                            "type": "service_reference",
                        },
                        "urgency": priority,
                        # The same page is never opened twice, even after a retry.
                        "incident_key": f"{incident.slug}-{delivery.id}-{policy['id']}",
                        "body": {
                            "type": "incident_body",
                            "details": "An incident has been started and this team "
                            f"has been paged as a result. Paged by {by}.{where}",
                        },
                        "escalation_policy": {
                            "id": policy["id"],
                            "type": "escalation_policy_reference",
                        },
                    }
                },
            )
            return made["html_url"]

        url = self.create(delivery, f"page {policy['id']}", create)
        self.save(
            db.PagerDutyIncidentRecord(
                id=self.record_id(url),
                parent=incident.id,
                url=url,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        text = f"The team *{esc(policy['name'])}* has been paged by {esc(by)}."
        message = Message(
            text, [Text(text), Buttons([Button("View", url=url, style="primary")])]
        )
        self.say(delivery, incident, f"told {policy['id']}", message)
        delivery.step(
            f"log {policy['id']}",
            lambda: self.log(incident, f"Paged {policy['name']} in PagerDuty ({by})"),
        )

    def on_incident_ready(self, event, incident, delivery) -> None:
        for policy in dict.fromkeys(self.config.auto_page_policies + self._chosen()):
            with delivery.part(f"page {policy}"):
                self._page_policy(incident, policy, "low", "auto", delivery)

    @staticmethod
    def _chosen() -> list[str]:
        """Teams picked in the web console before v3."""
        a = db.ApplicationData
        with Session(db.engine) as session:
            row = session.exec(select(a).where(a.name == "auto_page_teams")).first()
        teams = (row.json_data or {}).get("teams") if row else None
        return [t for t in teams or [] if isinstance(t, str)]

    def on_incident_status_changed(self, event, incident, delivery) -> None:
        if not event.payload["final"]:
            return
        record = db.PagerDutyIncidentRecord
        with Session(db.engine) as session:
            urls = session.exec(
                select(record.url).where(record.parent == incident.id)
            ).all()
        for url in filter(None, urls):
            delivery.attempt(
                f"resolve {url}",
                lambda id=url.rstrip("/").rsplit("/", 1)[-1]: self._resolve(id),
                repeatable=True,
            )

    def _resolve(self, id: str) -> None:
        with calling(self.title):
            self._client().rput(
                f"/incidents/{id}",
                json={
                    "incident": {
                        "type": "incident",
                        "status": "resolved",
                        "resolution": "This incident has been resolved via the "
                        "incident management process.",
                    }
                },
            )


def addon(section: dict) -> PagerDuty:
    return PagerDuty(Config(**section))
