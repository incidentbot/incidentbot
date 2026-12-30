"""Saving marked messages, and which images the bot fetches for that."""

import pytest
import requests
import requests_mock
from sqlmodel import Session, select

from incidentbot.configuration.settings import settings
from incidentbot.models import database as db
from incidentbot.slack import pins
from incidentbot.slack.directory import SlackDirectory
from tests.slack.conftest import ALICE, BOB

IMAGE = {
    "id": "F1",
    "name": "graph.png",
    "mimetype": "image/png",
    "url_private": "https://files.slack.com/files-pri/T0-F1/graph.png",
}
TS = "1700000099.000001"


@pytest.fixture
def web():
    with requests_mock.Mocker() as mocker:
        yield mocker


@pytest.fixture
def pin(bot, workspace, incident, web, monkeypatch):
    monkeypatch.setattr(settings, "SLACK_BOT_TOKEN", "xoxb-test")
    _, channel = incident()

    def mark(user=ALICE, reaction="pushpin", **message):
        workspace.channels[channel]["messages"].append(
            {"ts": TS, "user": BOB, "text": ""} | message
        )
        workspace.take()
        item = {"type": "message", "channel": channel, "ts": TS}
        bot.event(
            {
                "type": "reaction_added",
                "user": user,
                "reaction": reaction,
                "item": item,
            }
        )
        return workspace.take()

    return mark


def saved() -> list[db.IncidentEvent]:
    with Session(db.engine) as session:
        return [e for e in session.exec(select(db.IncidentEvent)) if e.source == "pin"]


def methods(calls) -> list[str]:
    return [c["method"] for c in calls]


def test_an_image_is_saved_once(pin, web):
    web.get(IMAGE["url_private"], content=b"png")
    assert "reactions.add" in methods(pin(files=[IMAGE], text="See this"))
    pin()  # someone else marks the same message
    assert [(e.title, e.image, e.text) for e in saved()] == [
        ("graph.png", b"png", None),
        (None, None, "See this"),
    ]
    assert web.request_history[0].headers["Authorization"] == "Bearer xoxb-test"


@pytest.mark.parametrize(
    "url",
    [
        "https://files.example.com/graph.png",
        "https://files.slack.com.example.com/graph.png",
        "http://files.slack.com/graph.png",
        None,
    ],
)
def test_only_slack_ever_gets_the_token(pin, web, url):
    calls = pin(files=[IMAGE | {"url_private": url}])
    assert web.request_history == []
    assert "unable to pin image graph.png" in str(calls)
    assert saved() == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"size": pins.MAX_IMAGE_BYTES + 1}, "unable to pin image"),
        ({"mimetype": "application/pdf"}, "not an image"),
    ],
)
def test_other_files_are_refused(pin, web, change, why):
    assert why in str(pin(files=[IMAGE | change]))
    assert web.request_history == [] and saved() == []


def test_images_can_be_turned_off(pin, web, monkeypatch):
    monkeypatch.setattr(settings, "enable_pinned_images", False)
    assert "currently disabled" in str(pin(files=[IMAGE]))


def test_a_failed_download_says_so_and_keeps_the_text(pin, web):
    web.get(IMAGE["url_private"], exc=requests.ConnectTimeout)
    assert "unable to pin image" in str(pin(files=[IMAGE], text="See this"))
    assert [e.text for e in saved()] == ["See this"]


def test_other_emoji_do_nothing(pin):
    assert pin(reaction="eyes", text="Hello") == []
    assert saved() == []


def test_people_without_access_cannot_pin(pin):
    pin(user="U0CAROL", text="Hello")
    assert saved() == []


def test_marked_messages_the_bot_missed_are_found(workspace, incident):
    number, channel = incident()
    marked = [{"name": settings.pin_content_reacji}]
    workspace.channels[channel]["messages"] += [
        {"ts": "1700000099.1", "user": BOB, "text": "Ignore me"},
        {"ts": "1700000099.2", "user": BOB, "text": "By emoji", "reactions": marked},
        {"ts": "1700000099.3", "user": BOB, "text": "Pinned", "pinned_to": [channel]},
        {"ts": "1700000099.4", "user": "U0BOT", "text": "Me", "pinned_to": [channel]},
    ]
    with Session(db.engine) as session:
        record = session.get(db.IncidentRecord, number)
        assert pins.collect(record, SlackDirectory()) == 2
        assert pins.collect(record, SlackDirectory()) == 0
    assert {e.text for e in saved()} == {"By emoji", "Pinned"}
