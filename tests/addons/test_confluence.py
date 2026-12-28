import pytest
from sqlmodel import Session

from incidentbot.core import commands as c
from incidentbot.core.service import execute
from incidentbot.models import database as db
from tests.addons.samples import ATLASSIAN
from tests.chat.conftest import delivery_to, retry, rows
from tests.core.conftest import ALICE

WIKI = "https://example.atlassian.net/wiki"
TEMPLATE = (
    "<h1>!ib-inject-description</h1><p>!ib-inject-duration</p>"
    "!ib-inject-confirmed!ib-inject-suspected!ib-inject-timeline"
)


class Wiki:
    """Just enough of Confluence to hold one page."""

    def __init__(self, mock) -> None:
        self.mock = mock
        self.body, self.version, self.uploads = None, 1, []
        mock.get(f"{WIKI}/api/v2/spaces?keys=ENG", json={"results": [{"id": "9"}]})
        mock.get(
            f"{WIKI}/api/v2/pages?space-id=9&title=Reviews&status=current",
            json={"results": [{"id": "5"}]},
        )
        mock.get(
            f"{WIKI}/rest/api/template/7",
            json={"body": {"storage": {"value": TEMPLATE}}},
        )
        mock.get(f"{WIKI}/api/v2/pages/5", json={"id": "5", "spaceId": "9"})
        self.created = mock.post(f"{WIKI}/api/v2/pages", json=self._create)
        mock.get(f"{WIKI}/api/v2/pages/11", json=self._read)
        self.updated = mock.put(f"{WIKI}/api/v2/pages/11", json=self._update)
        mock.put(f"{WIKI}/rest/api/content/11/child/attachment", json=self._attach)

    def _create(self, request, _):
        self.body = request.json()["body"]["value"]
        return {"id": "11", "_links": {"webui": "/spaces/ENG/pages/11/Slow"}}

    def _read(self, request, _):
        storage = {"storage": {"value": self.body}}
        number = {"number": self.version}
        return {"id": "11", "title": "Slow", "version": number, "body": storage}

    def _update(self, request, _):
        sent = request.json()
        assert sent["version"]["number"] == self.version + 1
        self.body, self.version = sent["body"]["value"], self.version + 1
        return {}

    def _attach(self, request, _):
        self.uploads.append(request.body)
        return {}


@pytest.fixture
def wiki(turn_on, requests_mock):
    section = {
        "space": "ENG",
        "parent": "Reviews",
        "template_id": 7,
        "auto_create_postmortem": True,
    }
    turn_on({"confluence": section}, ATLASSIAN)
    return Wiki(requests_mock)


def note(incident, text, **options):
    entry = {"incident_id": incident.id, "kind": "note", "text": text} | options
    execute(c.AddTimelineEntry(**entry), ALICE)


def resolve(incident):
    execute(c.SetStatus(incident_id=incident.id, status="resolved"), ALICE)


def pin(incident, **fields):
    with Session(db.engine) as session:
        session.add(db.IncidentEvent(parent=incident.id, source="pin", **fields))
        session.commit()


def test_the_check_reads_the_page_and_template(wiki):
    from incidentbot.addons import registry

    addon = registry.current().addons["confluence"]
    assert addon.check() == []
    wiki.mock.get(f"{WIKI}/api/v2/spaces?keys=ENG", json={"results": []})
    assert "no Confluence space ENG" in addon.check()[0].what


def test_a_postmortem_page(wiki, chat, open_incident):
    incident = open_incident(description="Slow <b>checkout</b> !ib-inject-timeline")
    note(incident, "Pool was full", kind="finding", certainty="confirmed")
    note(incident, "A <script>")
    pin(incident, image=b"png", mimetype="image/png", title="image.png")
    resolve(incident)
    sent = wiki.created.last_request.json()
    assert (sent["spaceId"], sent["parentId"]) == ("9", "5")
    assert "Slow &lt;b&gt;checkout&lt;/b&gt;" in wiki.body
    assert "<ul><li><p>Pool was full</p></li></ul>" in wiki.body
    assert "A &lt;script&gt;" in wiki.body
    assert "<ri:attachment" in wiki.body
    assert len(wiki.uploads) == 1
    url = f"{WIKI}/spaces/ENG/pages/11/Slow"
    assert rows(db.PostmortemRecord)[0].url == url
    assert url in "".join(chat.said_in(incident.channel_id))


def test_a_retry_finishes_the_same_page(wiki, open_incident, requests_mock):
    incident = open_incident()
    note(incident, "Restarted")
    broken = requests_mock.put(f"{WIKI}/api/v2/pages/11", status_code=503)
    resolve(incident)
    assert broken.called and delivery_to("confluence").status == "pending"
    requests_mock.put(f"{WIKI}/api/v2/pages/11", json=wiki._update)
    retry()
    assert wiki.created.call_count == 1
    assert "Restarted" in wiki.body
    assert len(rows(db.PostmortemRecord)) == 1


def test_private_incidents_are_not_written_up_unasked(wiki, open_incident):
    incident = open_incident(is_security_incident=True)
    resolve(incident)
    assert not wiki.created.called
    execute(c.CreatePostmortem(incident_id=incident.id), ALICE)
    assert wiki.created.called


def test_pins_added_later_reach_the_page_once(wiki, chat, open_incident):
    incident = open_incident()
    pin(incident, text="First")
    resolve(incident)
    pin(incident, text="Second & last")
    sync = c.SyncPostmortem(incident_id=incident.id)
    execute(sync, ALICE)
    assert wiki.body.count("First") == 1
    assert wiki.body.count("Second &amp; last") == 1
    assert "Added 1 pinned messages" in chat.said_in(incident.channel_id)[-1]
    execute(sync, ALICE)
    assert wiki.body.count("Second &amp; last") == 1
    assert "already has every" in chat.said_in(incident.channel_id)[-1]


def test_a_page_from_before_v3_is_compared_by_its_text(wiki, open_incident):
    incident = open_incident()
    pin(incident, text="Known")
    pin(incident, text="New")
    wiki.body = "<table><tbody><tr><td><p>Known</p></td></tr></tbody></table>"
    link = f"{WIKI}/spaces/ENG/pages/11/Old"
    with Session(db.engine) as session:
        session.add(db.PostmortemRecord(parent=incident.id, url=link))
        session.commit()
    execute(c.SyncPostmortem(incident_id=incident.id), ALICE)
    assert wiki.body.count("Known") == 1
    assert "<h2>Added later</h2>" in wiki.body and "New" in wiki.body


def test_only_pages_on_this_site_are_touched(wiki, open_incident):
    incident = open_incident()
    with Session(db.engine) as session:
        link = "https://evil.example/wiki/pages/11"
        session.add(db.PostmortemRecord(parent=incident.id, url=link))
        session.commit()
    execute(c.SyncPostmortem(incident_id=incident.id), ALICE)
    assert delivery_to("confluence").status == "failed"
    assert not wiki.updated.called
