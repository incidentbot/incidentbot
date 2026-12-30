import pytest
import requests

from tests.addons.samples import SAMPLES

TOKENS = "https://zoom.us/oauth/token"
MEETINGS = "https://api.zoom.us/v2/users/me/meetings"


@pytest.fixture
def zoom(turn_on, requests_mock):
    requests_mock.post(TOKENS, json={"access_token": "t"})
    turn_on({"zoom": {}}, SAMPLES["zoom"][1])


def test_every_incident_gets_a_meeting(zoom, chat, open_incident, requests_mock):
    requests_mock.post(MEETINGS, json={"join_url": "https://zoom.us/j/1"})
    incident = open_incident()
    assert incident.meeting_link == "https://zoom.us/j/1"
    assert chat.bookmarks == [
        (incident.channel_id, "Zoom Meeting", "https://zoom.us/j/1")
    ]
    assert requests_mock.last_request.json()["topic"] == incident.channel_name


def test_zoom_does_not_learn_what_a_private_incident_is_about(
    zoom, open_incident, requests_mock
):
    requests_mock.post(MEETINGS, json={"join_url": "https://zoom.us/j/1"})
    incident = open_incident(restricted=True)
    assert requests_mock.last_request.json()["topic"] == incident.slug


@pytest.mark.parametrize(
    "answer",
    [{"status_code": 500}, {"status_code": 401}, {"exc": requests.ReadTimeout}],
)
def test_an_incident_opens_without_a_meeting(
    zoom, chat, open_incident, requests_mock, answer
):
    requests_mock.post(MEETINGS, **answer)
    incident = open_incident()
    assert incident.meeting_link is None
    assert incident.boilerplate_message_ts  # the rest went on
