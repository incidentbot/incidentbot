"""Writes postmortems as Confluence pages, from a template."""

import re
from html import escape
from urllib.parse import urlparse

from sqlmodel import Session, select

from incidentbot.addons.atlassian import AtlassianEnv
from incidentbot.addons.base import (
    Addon,
    AddonConfig,
    Problem,
    calling,
    is_private,
)
from incidentbot.addons.document import Facts, collect_pins, when
from incidentbot.chat.message import Message
from incidentbot.core.outbox import Permanent
from incidentbot.logging import logger
from incidentbot.models import database as db

# The last row of the timeline table. New rows go in front of it.
MORE_ROW = "<tr><td><p>&hellip;</p></td><td><p>&hellip;</p></td></tr>"
MORE_ROW_PATTERN = re.compile(
    r"<tr[^>]*>\s*<td[^>]*>\s*<p[^>]*>\s*(?:&hellip;|…)\s*</p>\s*</td>\s*"
    r"<td[^>]*>\s*<p[^>]*>\s*(?:&hellip;|…)\s*</p>\s*</td>\s*</tr>"
)
TABLE = '<table data-table-width="760" data-layout="default"><tbody>'


class Config(AddonConfig):
    space: str
    parent: str
    template_id: int
    auto_create_postmortem: bool = False
    # Also write one, unasked, for private and security incidents.
    include_private_incidents: bool = False


class Confluence(Addon):
    name = "confluence"
    title = "Confluence"
    Env = AtlassianEnv
    writes_postmortems = True
    syncs_postmortems = True

    def missing(self) -> list[str]:
        return self.env.missing()

    @property
    def _api(self):
        return self.env.client("confluence", "/wiki")

    def _parent_id(self) -> str:
        with calling(self.title):
            api, space = self._api, self.config.space
            spaces = api.get("api/v2/spaces", params={"keys": space})["results"]
            if not spaces:
                raise Permanent(f"there is no Confluence space {space}")
            pages = api.get(
                "api/v2/pages",
                params={
                    "space-id": spaces[0]["id"],
                    "title": self.config.parent,
                    "status": "current",
                },
            )["results"]
        if not pages:
            raise Permanent(f"there is no page {self.config.parent} in space {space}")
        return pages[0]["id"]

    def _template(self) -> str:
        with calling(self.title):
            found = self._api.get(f"rest/api/template/{self.config.template_id}")
        return found["body"]["storage"]["value"]

    def _page(self, page_id: str) -> dict:
        with calling(self.title):
            return self._api.get(
                f"api/v2/pages/{page_id}", params={"body-format": "storage"}
            )

    def check(self) -> list[Problem]:
        problems = []
        for attempt, fix in (
            (
                self._parent_id,
                "Check addons.confluence.space and parent, the ATLASSIAN_ variables, "
                "and that the account can see the page.",
            ),
            (self._template, "Check addons.confluence.template_id."),
        ):
            try:
                attempt()
            except Exception as error:
                problems.append(Problem(f"Confluence is not ready: {error}", fix))
        return problems

    # ── Writing ───────────────────────────────────────────────────────────────

    def writes_unasked(self, incident) -> bool:
        wanted = self.config.include_private_incidents or not is_private(incident)
        return self.config.auto_create_postmortem and wanted

    def on_postmortem_requested(self, event, incident, delivery) -> None:
        collect_pins(incident)
        facts = Facts.gather(incident, *self.people_and_timeline(incident))
        body = self._fill(self._template(), facts)
        parent = self._page(self._parent_id())

        def create() -> dict[str, str]:
            page = self._api.post(
                "api/v2/pages",
                data={
                    "spaceId": parent["spaceId"],
                    "parentId": parent["id"],
                    "status": "current",
                    "title": facts.heading[:255],
                    "body": {"representation": "storage", "value": body},
                },
            )
            path = page["_links"]["webui"].removeprefix("/wiki/").lstrip("/")
            return {"id": page["id"], "url": f"{self.env.site}/wiki/{path}"}

        page = self.create(delivery, "page", create)
        # Images have to be attached to a page that exists, so the timeline goes in
        # second.
        delivery.step(
            "timeline",
            lambda: self._put_timeline(page["id"], facts.timeline),
            repeatable=True,
        )
        self.postmortem_done(incident, page["url"])
        self._mark_added(incident, [str(e.id) for e in facts.timeline])

    @staticmethod
    def _fill(template: str, facts: Facts) -> str:
        i = facts.incident

        def listed(certainty: str) -> str:
            found = facts.findings(certainty)
            items = "".join(f"<li><p>{escape(f)}</p></li>" for f in found)
            return f"<ul>{items}</ul>" if items else "<p>None recorded</p>"

        people = "".join(
            f"<tr><td><p>{escape(role)}</p></td><td><p>{escape(name)}</p></td></tr>"
            for role, name in facts.people
        )
        values = {
            "description": escape(i.description or ""),
            "duration": facts.duration,
            "impact": escape(i.impact or ""),
            "components": escape(i.components or ""),
            "severity": escape(i.severity or ""),
            "created-at": str(i.created_at),
            "updated-at": str(i.updated_at or i.created_at),
            "workaround": escape(i.workaround or "None recorded"),
            "confirmed": listed("confirmed"),
            "suspected": listed("suspected"),
            "participants": (
                f"{TABLE}<tr><th><p><strong>Role</strong></p></th>"
                f"<th><p><strong>User</strong></p></th></tr>{people}</tbody></table>"
            ),
        }
        # In one pass, so that a tag inside someone's text is left alone.
        names = "|".join(map(re.escape, values))
        return re.sub(
            f"!ib-inject-({names})", lambda found: values[found.group(1)], template
        )

    def _put_timeline(self, page_id: str, entries) -> bool:
        page = self._page(page_id)
        body = page["body"]["storage"]["value"]
        if "!ib-inject-timeline" not in body:
            return True
        rows = self._rows(page_id, entries)
        table = (
            f"{TABLE}<tr><th><p><strong>Timestamp</strong></p></th>"
            f"<th><p><strong>Event</strong></p></th></tr>{rows}{MORE_ROW}"
            "</tbody></table>"
        )
        self._update(page, body.replace("!ib-inject-timeline", table))
        return True

    def _rows(self, page_id: str, entries) -> str:
        rows = []
        for entry in entries:
            if entry.image:
                cell = self._image(page_id, entry)
            else:
                cell = f"<p>{escape(entry.text or '')}</p>"
            rows.append(f"<tr><td><p>{when(entry)}</p></td><td>{cell}</td></tr>")
        return "".join(rows)

    def _image(self, page_id: str, entry) -> str:
        # Two screenshots are often both called image.png.
        name = f"{str(entry.id)[:8]}-{entry.title or 'image'}"
        try:
            with calling(self.title):
                self._api.put(
                    f"rest/api/content/{page_id}/child/attachment",
                    data={"comment": entry.title or "", "minorEdit": "true"},
                    headers={
                        "X-Atlassian-Token": "nocheck",
                        "Accept": "application/json",
                    },
                    files={"file": (name, entry.image, entry.mimetype)},
                )
        except Exception as error:
            logger.exception("could not attach an image", title=name, error=error)
            return f"<p>{escape(entry.title or 'An image')} (could not be attached)</p>"
        shown = escape(name, quote=True)
        return (
            f'<ac:image ac:align="center" ac:layout="center" ac:alt="{shown}">'
            f'<ri:attachment ri:filename="{shown}" /></ac:image>'
        )

    def _update(self, page: dict, body: str) -> None:
        with calling(self.title):
            self._api.put(
                f"api/v2/pages/{page['id']}",
                data={
                    "id": page["id"],
                    "status": "current",
                    "title": page["title"],
                    "body": {"representation": "storage", "value": body},
                    "version": {"number": page["version"]["number"] + 1},
                },
            )

    # ── Adding pinned messages later ──────────────────────────────────────────

    @staticmethod
    def _added_name(incident) -> str:
        return f"confluence_added_{incident.id}"

    def _added(self, incident) -> set[str] | None:
        a = db.ApplicationData
        with Session(db.engine) as session:
            row = session.exec(
                select(a).where(a.name == self._added_name(incident))
            ).first()
            return set((row.json_data or {}).get("entries", [])) if row else None

    def _mark_added(self, incident, ids: list[str]) -> None:
        a = db.ApplicationData
        with Session(db.engine) as session:
            name = self._added_name(incident)
            row = session.exec(select(a).where(a.name == name)).first() or a(name=name)
            known = (row.json_data or {}).get("entries", [])
            row.json_data = {"entries": sorted({*known, *ids})}
            session.add(row)
            session.commit()

    def on_postmortem_sync_requested(self, event, incident, delivery) -> None:
        url = urlparse(event.payload["url"])
        page_id = re.search(r"/pages/(\d+)|pageId=(\d+)", event.payload["url"])
        if url.netloc != urlparse(self.env.site).netloc or not page_id:
            raise Permanent("the postmortem is not a page on this Confluence site")
        collect_pins(incident)
        _, timeline = self.people_and_timeline(incident)
        added = self._added(incident)
        # Pages from before v3 have no list of what they contain, so compare text.
        page = self._page(page_id.group(1) or page_id.group(2))
        body = page["body"]["storage"]["value"]
        new = [
            e
            for e in timeline
            if e.source == "pin"
            and (
                str(e.id) not in added
                if added is not None
                else escape(e.text or e.title or "") not in body
            )
        ]
        if new:
            rows = self._rows(page["id"], new)
            if MORE_ROW_PATTERN.search(body):
                body = MORE_ROW_PATTERN.sub(
                    lambda last: rows + last.group(0), body, count=1
                )
            else:
                body += f"<h2>Added later</h2>{TABLE}{rows}</tbody></table>"
            delivery.step(
                "page", lambda: self._update(page, body) or True, repeatable=True
            )
            self._mark_added(incident, [str(e.id) for e in new])
        text = (
            f"Added {len(new)} pinned messages to the postmortem."
            if new
            else "The postmortem already has every pinned message."
        )
        self.say(delivery, incident, "done", Message(text))


def addon(section: dict) -> Confluence:
    return Confluence(Config(**section))
