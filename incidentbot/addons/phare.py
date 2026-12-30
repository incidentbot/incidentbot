"""Manages Phare Uptime incidents from an incident's channel."""

from datetime import UTC, datetime

import requests

from incidentbot.addons.base import (
    TIMEOUT,
    AddonConfig,
    AddonEnv,
    Field,
    Permissions,
    Problem,
    calling,
)
from incidentbot.addons.statuspages import STATES, StatusPages
from incidentbot.models.database import PhareIncidentRecord

IMPACTS = [
    ("operational", "Operational"),
    ("degraded_performance", "Degraded Performance"),
    ("partial_outage", "Partial Outage"),
    ("major_outage", "Major Outage"),
]


class Config(AddonConfig):
    permissions: Permissions | None = None


class Env(AddonEnv):
    PHARE_API_KEY: str | None = None
    PHARE_PROJECT_ID: int | None = None  # only for organization-wide keys


class Phare(StatusPages):
    name = "phare"
    title = "Phare Uptime"
    Env = Env
    Record = PhareIncidentRecord

    def missing(self) -> list[str]:
        return [] if self.env.PHARE_API_KEY else ["PHARE_API_KEY"]

    def _call(self, method: str, path: str, *, creates: bool = False, **options):
        headers = {"Authorization": f"Bearer {self.env.PHARE_API_KEY}"}
        if self.env.PHARE_PROJECT_ID:
            headers["X-Phare-Project-Id"] = str(self.env.PHARE_PROJECT_ID)
        with calling(self.title, creates=creates):
            answer = requests.request(
                method,
                f"https://api.phare.io/uptime/{path}",
                headers=headers,
                timeout=TIMEOUT,
                **options,
            )
            answer.raise_for_status()
            return answer.json() if answer.content else {}

    def _monitors(self) -> dict[str, int]:
        found, page = {}, 1
        while True:
            body = self._call("GET", "monitors", params={"page": page, "per_page": 100})
            found |= {m["name"]: m["id"] for m in body.get("data", [])}
            if not (body.get("links") or {}).get("next"):
                return found
            page += 1

    def check(self) -> list[Problem]:
        try:
            self._monitors()
        except Exception as error:
            return [
                Problem(
                    f"Could not read monitors from Phare: {error}",
                    "Check PHARE_API_KEY. A key for a whole organization also needs "
                    "PHARE_PROJECT_ID.",
                )
            ]
        return []

    def home(self) -> str:
        return "https://app.phare.io"

    def state(self, record) -> str:
        return record.state or ""

    def link(self, record) -> str | None:
        return record.url

    def history(self, record) -> list[tuple[str, str, str]]:
        return [
            (u.get("content") or "", u.get("state") or "", u.get("time") or "")
            for u in record.updates or []
        ]

    def _create_form(self, incident) -> list[Field]:
        names = self._monitors() if incident else {}
        return [
            Field("title", "Title for the incident"),
            Field("description", "Description of the incident", "long"),
            Field("impact", "Impact", "choice", choices=IMPACTS),
            Field(
                "monitors",
                "Impacted monitors",
                "choices",
                required=False,
                choices=[(n, n) for n in names],
            ),
            Field(
                "exclude_from_downtime",
                "Exclude from downtime calculations",
                "yes",
                required=False,
            ),
        ]

    def _create(self, incident, params, by, delivery) -> None:
        self.need_none(incident, delivery)
        names = params.get("monitors")
        chosen = self.pick(self._monitors(), names, "monitor") if names else []
        made = self.create(
            delivery,
            "incident",
            lambda: self._call(
                "POST",
                "incidents",
                creates=True,
                json={
                    "title": params["title"],
                    "description": params["description"],
                    "impact": params["impact"],
                    "monitors": chosen,
                    "exclude_from_downtime": params["exclude_from_downtime"],
                },
            ),
        )
        # Saved before the first update, so that a failure there cannot lose it.
        self.save(
            PhareIncidentRecord(
                id=self.record_id(f"phare:{made['id']}"),
                channel_id=incident.channel_id,
                name=made["title"],
                parent=incident.id,
                state=made.get("state") or "investigating",
                updates=[],
                upstream_id=made["id"],
                url=made.get("url"),
            )
        )
        delivery.attempt(
            "investigating",
            lambda: self._say_upstream(
                made["id"], "investigating", "Incident is being investigated."
            ),
        )
        self.show(incident, delivery)

    def _say_upstream(self, id: int, state: str, content: str) -> bool:
        self._call(
            "POST",
            f"incidents/{id}/updates",
            creates=True,
            json={"state": state, "content": content},
        )
        return True

    def _update_form(self, incident) -> list[Field]:
        record = self.record(incident) if incident else None
        return [
            Field("message", "Message to include with this update", "long"),
            Field(
                "status",
                "State",
                "choice",
                choices=STATES,
                initial=record and record.state,
            ),
            Field(
                "impact",
                "Impact",
                "choice",
                required=False,
                choices=[
                    *IMPACTS,
                    ("maintenance", "Maintenance"),
                    ("unknown", "Unknown"),
                ],
                hint="Leave empty to keep it as it is.",
            ),
        ]

    def _update(self, incident, params, by, delivery) -> None:
        record = self.need_record(incident)
        state, content = params["status"], params["message"]
        path = f"incidents/{record.upstream_id}"
        if state == "resolved":
            # Phare takes no message here, so the words stay in this record.
            self.create(
                delivery,
                "update",
                lambda: (
                    bool(self._call("POST", f"{path}/recover", creates=True)) or True
                ),
            )
        else:
            self.create(
                delivery,
                "update",
                lambda: self._say_upstream(record.upstream_id, state, content),
            )
        when = delivery.step("when", lambda: datetime.now(UTC).isoformat())
        update = {"content": content, "state": state, "time": when}
        record.state = state
        if update not in (record.updates or []):
            record.updates = [*(record.updates or []), update]
        self.save(record)
        if impact := params.get("impact"):
            delivery.attempt(
                "impact",
                lambda: bool(self._call("POST", path, json={"impact": impact})),
                repeatable=True,
            )
        self.show(incident, delivery)


def addon(section: dict) -> Phare:
    return Phare(Config(**section))
