"""The forms that add-ons ask for, and what they are sent back."""

import pytest

from incidentbot.addons import registry
from incidentbot.addons.base import Action, Addon, AddonConfig, Field
from incidentbot.core import outbox
from incidentbot.core.extensions import OnCall
from tests.slack.conftest import ALICE, CAROL
from tests.slack.test_flows import said


class Pager(Addon):
    """Stands in for PagerDuty, whose buttons v2 already had."""

    name = "pagerduty"
    title = "Pager"

    def __init__(self) -> None:
        super().__init__(AddonConfig(enabled=True))
        self.ran = []
        self.teams = [("ops", "Ops"), ("web", "Web")]
        self.down = False

    def on_call(self):
        if self.down:
            raise ConnectionError("pager.example.com timed out")
        return [OnCall("Ops <1>", 1, "Dana")]

    def actions(self):
        def form(incident):
            if incident and self.down:
                raise ConnectionError("pager.example.com timed out")
            teams = self.teams if incident else []
            return [
                Field("team", "Team", "choice", choices=teams),
                Field("tags", "Tags", "choices", choices=teams, required=False),
                Field("note", "Note", "long", required=False),
                Field("loud", "Wake people up", "yes", required=False),
            ]

        def run(incident, params, by, delivery):
            self.ran.append((incident.id, params))

        return [Action("page_policy", "Page", "page a team", run=run, form=form)]


@pytest.fixture
def pager(workspace):
    addon = Pager()
    registry.current().addons["pagerduty"] = addon
    outbox.subscribe(addon)
    return addon


def test_a_form_is_filled_in_and_run(bot, pager, incident):
    number, channel = incident()
    bot.click("addon.open.pagerduty.page_policy", ALICE, channel)
    bot.submit(bot.opened_modal(), ALICE, {"team": "web", "loud": ["yes"]})
    ((ran, params),) = pager.ran
    assert ran == number
    assert params["team"] == "web" and params["loud"] is True


def test_buttons_from_v2_still_work(bot, pager, incident):
    _, channel = incident()
    bot.click("pager", ALICE, channel)
    assert "Team" in str(bot.opened_modal())


def test_outside_a_channel_the_form_asks_which_incident(bot, pager, incident):
    incident()
    second, _ = incident(description="Search is down")
    bot.shortcut("pager", ALICE)
    form = {"incident_id": str(second), "team": "ops"}
    bot.submit(bot.opened_modal(), ALICE, form)
    assert [ran for ran, _ in pager.ran] == [second]


def test_without_incidents_there_is_nothing_to_page_about(bot, pager):
    bot.shortcut("pager", ALICE)
    assert "There are no open incidents." in str(bot.opened_modal())


def test_a_service_that_is_down_is_explained(bot, pager, incident):
    _, channel = incident()
    pager.down = True
    bot.click("addon.open.pagerduty.page_policy", ALICE, channel)
    page = str(bot.opened_modal())
    assert "Pager did not answer" in page and "pager.example.com" not in page


def test_a_form_with_nothing_to_choose_is_not_shown(bot, pager, incident):
    _, channel = incident()
    pager.teams = []
    bot.click("addon.open.pagerduty.page_policy", ALICE, channel)
    assert "Pager has nothing to choose from." in str(bot.opened_modal())


def test_people_without_access_cannot_page(bot, pager, incident, workspace):
    _, channel = incident()
    bot.click("addon.open.pagerduty.page_policy", CAROL, channel)
    assert "do not have access" in said(workspace)[-1]
    assert pager.ran == []


def _texts(call) -> list[str]:
    return [b["text"]["text"] for b in call["args"]["blocks"]]


def _mention(bot, user):
    bot.event(
        {
            "type": "app_mention",
            "user": user,
            "channel": "C0GENERAL",
            "text": "<@U0BOT> pager",
            "ts": "1.1",
        }
    )


def test_who_is_on_call(bot, workspace, pager):
    bot.command("oncall", ALICE)
    [answer] = workspace.take()
    assert "*Ops &lt;1&gt;*\n1. Dana" in _texts(answer)
    _mention(bot, ALICE)  # as in v2
    [answer] = workspace.take()
    assert "Dana" in str(answer)
    # Only to the person who asked, because others in the channel may lack access.
    assert (answer["method"], answer["args"]["user"]) == ("chat.postEphemeral", ALICE)


def test_who_is_on_call_is_not_for_everyone(bot, workspace, pager):
    bot.command("oncall", CAROL)
    _mention(bot, CAROL)
    assert "Dana" not in str(workspace.calls)
    assert "You do not have access" in str(workspace.calls)


def test_a_pager_that_is_down_says_so(bot, workspace, pager):
    pager.down = True
    bot.command("oncall", ALICE)
    assert "Pager did not say who is on call" in str(workspace.calls)
