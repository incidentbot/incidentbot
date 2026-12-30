"""Making channels, when the name is already taken."""

import pytest
from incidentbot.core.outbox import Permanent

from incidentbot.slack.directory import SlackDirectory
from incidentbot.slack.port import SlackPort


@pytest.fixture
def taken(workspace, monkeypatch):
    """Slack refuses a name that another channel has."""
    create = workspace.conversations_create

    def refuse(args):
        if args["name"] in {c["name"] for c in workspace.channels.values()}:
            return {"ok": False, "error": "name_taken"}
        return create(args)

    monkeypatch.setattr(workspace, "conversations_create", refuse)

    def add(name, creator):
        id = f"C0OLD{len(workspace.channels)}"
        workspace.channels[id] = workspace._channel(id, name, True) | {
            "creator": creator
        }
        return id

    return add


def test_someone_elses_channel_is_never_used(taken):
    theirs = taken("inc-1-slow", "U0BOB")
    made = SlackPort(SlackDirectory()).create_channel("inc-1-slow", private=True)
    assert made["name"] == "inc-1-slow-2" and made["id"] != theirs


def test_a_channel_left_from_an_earlier_try_is_used(taken):
    ours = taken("inc-1-slow", "U0BOT")
    assert (
        SlackPort(SlackDirectory()).create_channel("inc-1-slow", private=True)["id"]
        == ours
    )


def test_a_channel_of_another_incident_is_not_used_again(taken, workspace, incident):
    _, channel = incident()
    used = workspace.channels[channel]
    used["creator"] = "U0BOT"
    made = SlackPort(SlackDirectory()).create_channel(used["name"], private=True)
    assert made["id"] != channel


def test_other_refusals_are_not_hidden(workspace):
    workspace.fail["conversations.create"] = "restricted_action"
    with pytest.raises(Permanent, match="restricted_action"):
        SlackPort(SlackDirectory()).create_channel("inc-1-slow", private=True)


def test_inviting_someone_who_is_already_there(workspace):
    workspace.fail["conversations.invite"] = "already_in_channel"
    SlackPort(SlackDirectory()).invite("C0REVIEW", ["U0BOB"])
    workspace.fail["conversations.invite"] = "cant_invite"
    with pytest.raises(Permanent, match="cant_invite"):
        SlackPort(SlackDirectory()).invite("C0REVIEW", ["U0BOB"])
