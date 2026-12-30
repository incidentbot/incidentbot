"""Manages an Atlassian Statuspage from an incident's channel."""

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
from incidentbot.models.database import StatuspageIncidentRecord


class Config(AddonConfig):
    url: str
    permissions: Permissions | None = None


class Env(AddonEnv):
    STATUSPAGE_API_KEY: str | None = None
    STATUSPAGE_PAGE_ID: str | None = None


class Statuspage(StatusPages):
    name = "statuspage"
    title = "Statuspage"
    Env = Env
    Record = StatuspageIncidentRecord

    def missing(self) -> list[str]:
        return [name for name, value in self.env if not value]

    def _call(self, method: str, path: str, *, creates: bool = False, **options):
        page = f"https://api.statuspage.io/v1/pages/{self.env.STATUSPAGE_PAGE_ID}"
        with calling(self.title, creates=creates):
            answer = requests.request(
                method,
                f"{page}/{path}",
                headers={"Authorization": f"OAuth {self.env.STATUSPAGE_API_KEY}"},
                timeout=TIMEOUT,
                **options,
            )
            answer.raise_for_status()
            return answer.json()

    def _components(self) -> dict[str, str]:
        found, page = {}, 1
        while batch := self._call(
            "GET", "components", params={"page": page, "per_page": 100}
        ):
            found |= {c["name"]: c["id"] for c in batch}
            if len(batch) < 100:
                break
            page += 1
        return found

    def check(self) -> list[Problem]:
        try:
            self._components()
        except Exception as error:
            return [
                Problem(
                    f"Could not read the status page: {error}",
                    "Check STATUSPAGE_API_KEY and STATUSPAGE_PAGE_ID.",
                )
            ]
        return []

    def home(self) -> str:
        return self.config.url

    def state(self, record) -> str:
        return record.status or ""

    def link(self, record) -> str | None:
        return record.shortlink

    def history(self, record) -> list[tuple[str, str, str]]:
        # Statuspage lists the newest first.
        return [
            (u.get("body") or "", u.get("status") or "", u.get("updated_at") or "")
            for u in reversed(record.updates or [])
        ]

    def _create_form(self, incident) -> list[Field]:
        names = self._components() if incident else {}
        return [
            Field("name", "Name for the incident"),
            Field("body", "Message describing the incident", "long"),
            Field(
                "impact",
                "Impact",
                "choice",
                choices=[
                    ("minor", "Minor"),
                    ("major", "Major"),
                    ("critical", "Critical"),
                ],
            ),
            Field(
                "component_status",
                "Status of the components",
                "choice",
                required=False,
                choices=[
                    ("degraded_performance", "Degraded Performance"),
                    ("partial_outage", "Partial Outage"),
                    ("major_outage", "Major Outage"),
                ],
            ),
            Field(
                "components",
                "Impacted components",
                "choices",
                required=False,
                choices=[(n, n) for n in names],
            ),
        ]

    def _create(self, incident, params, by, delivery) -> None:
        self.need_none(incident, delivery)
        status = params.get("component_status") or "degraded_performance"
        names = params.get("components")
        chosen = self.pick(self._components(), names, "component") if names else []
        made = self.create(
            delivery,
            "incident",
            lambda: self._call(
                "POST",
                "incidents",
                creates=True,
                json={
                    "incident": {
                        "name": params["name"],
                        "status": "investigating",
                        "body": params["body"],
                        "impact_override": params["impact"],
                        "components": dict.fromkeys(chosen, status),
                        "component_ids": chosen,
                    }
                },
            ),
        )
        self.save(
            StatuspageIncidentRecord(
                id=self.record_id(f"statuspage:{made['id']}"),
                channel_id=incident.channel_id,
                name=made["name"],
                parent=incident.id,
                shortlink=made.get("shortlink"),
                status=made["status"],
                updates=made.get("incident_updates") or [],
                upstream_id=made["id"],
            )
        )
        self.show(incident, delivery)

    def _update_form(self, incident) -> list[Field]:
        record = self.record(incident) if incident else None
        return [
            Field("message", "Message to include with this update", "long"),
            Field(
                "status",
                "Status",
                "choice",
                choices=STATES,
                initial=record and record.status,
            ),
        ]

    def _update(self, incident, params, by, delivery) -> None:
        record = self.need_record(incident)
        update = {"status": params["status"], "body": params["message"]}
        affected = (record.updates or [{}])[0].get("affected_components") or []
        if affected:
            # Only the components this incident touched. Others may be down for
            # another reason.
            done = params["status"] == "resolved"
            update["components"] = {
                c["code"]: "operational" if done else c["new_status"] for c in affected
            }
        made = self.create(
            delivery,
            "update",
            lambda: self._call(
                "PATCH",
                f"incidents/{record.upstream_id}",
                creates=True,
                json={"incident": update},
            ),
        )
        record.status = params["status"]
        record.updates = made.get("incident_updates") or []
        self.save(record)
        self.show(incident, delivery)


def addon(section: dict) -> Statuspage:
    return Statuspage(Config(**section))
