"""Drives the real Bolt app the way Slack does: commands, clicks and modals."""

import json
from concurrent.futures import Future
from typing import Any

from slack_bolt import BoltRequest

from tests.flows.fake_slack import FakeSlack


class InlineExecutor:
    """Runs listeners at once, so a step has finished when it returns."""

    def submit(self, fn, *args, **kwargs) -> Future:
        future: Future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future


def blocks_with_inputs(blocks: list[dict]) -> dict[str, tuple[str, dict]]:
    """Map action_id to (block_id, element) for everything a person can fill in."""
    found = {}
    for block in blocks:
        elements = [block.get("element"), block.get("accessory")]
        elements += block.get("elements", [])
        for element in elements:
            if isinstance(element, dict) and element.get("action_id"):
                found[element["action_id"]] = (
                    block.get("block_id", element["action_id"]),
                    element,
                )
    return found


def element_state(element: dict, value: Any) -> dict[str, Any]:
    kind = element["type"]
    match kind:
        case "plain_text_input" | "email_text_input" | "url_text_input":
            return {"type": kind, "value": value}
        case "static_select" | "radio_buttons" | "external_select":
            return {"type": kind, "selected_option": value and {"value": value}}
        case "multi_static_select" | "checkboxes":
            return {
                "type": kind,
                "selected_options": [{"value": v} for v in value or []],
            }
        case "users_select":
            return {"type": kind, "selected_user": value}
        case "multi_users_select":
            return {"type": kind, "selected_users": value or []}
        case "conversations_select":
            return {"type": kind, "selected_conversation": value}
        case "channels_select":
            return {"type": kind, "selected_channel": value}
        case "datepicker":
            return {"type": kind, "selected_date": value}
        case "timepicker":
            return {"type": kind, "selected_time": value}
        case _:
            return {"type": kind, "value": value}


def initial_value(element: dict) -> Any:
    if option := element.get("initial_option"):
        return option["value"]
    if options := element.get("initial_options"):
        return [o["value"] for o in options]
    for key in (
        "initial_value",
        "initial_user",
        "initial_users",
        "initial_conversation",
        "initial_channel",
    ):
        if key in element:
            return element[key]
    return None


class Driver:
    def __init__(self, app, slack: FakeSlack) -> None:
        self.app = app
        self.slack = slack
        self._sequence = 0
        self._submissions = 0
        app.listener_runner.listener_executor = InlineExecutor()

    def _send(self, body: dict[str, Any]):
        self._sequence += 1
        request = BoltRequest(body=body, mode="socket_mode")
        return self.app.dispatch(request)

    def _envelope(self, user: str, **extra) -> dict[str, Any]:
        name = self.slack.users[user]["name"]
        return {
            "team": {"id": "T0EXAMPLE", "domain": "example"},
            "user": {
                "id": user,
                "username": name,
                "name": name,
                "team_id": "T0EXAMPLE",
            },
            "api_app_id": "A0BOT",
            "token": "x",
            "trigger_id": f"trigger-{self._sequence}",
            "is_enterprise_install": False,
            "enterprise": None,
        } | extra

    def command(self, text: str, user: str, channel: str = "C0GENERAL", **extra):
        return self._send(
            {
                "command": "/incidentbot",
                "text": text,
                "user_id": user,
                "user_name": self.slack.users[user]["name"],
                "team_id": "T0EXAMPLE",
                "team_domain": "example",
                "channel_id": channel,
                "channel_name": self.slack.channels[channel]["name"],
                "trigger_id": f"trigger-{self._sequence}",
                "api_app_id": "A0BOT",
                "is_enterprise_install": "false",
            }
            | extra
        )

    def click(
        self,
        action_id: str,
        user: str,
        channel: str = "C0GENERAL",
        value: str | None = None,
        selected: str | None = None,
        ts: str = "1700000000.000001",
        block: str = "b",
        **extra,
    ):
        action: dict[str, Any] = {
            "type": "button",
            "action_id": action_id,
            "block_id": block,
            "action_ts": f"17000001{self._sequence:02d}.000000",
        }
        if value is not None:
            action["value"] = value
        if selected is not None:
            action |= {"type": "static_select", "selected_option": {"value": selected}}
        return self._send(
            self._envelope(
                user,
                type="block_actions",
                container={"type": "message", "message_ts": ts, "channel_id": channel},
                channel={"id": channel, "name": self.slack.channels[channel]["name"]},
                message={"type": "message", "ts": ts, "text": ""},
                actions=[action],
            )
            | extra
        )

    def opened_modal(self) -> dict[str, Any]:
        """The view the bot opened most recently."""
        for call in reversed(self.slack.calls):
            if call["method"] in {"views.open", "views.push", "views.update"}:
                return call["args"]["view"]
        raise AssertionError("the bot did not open a modal")

    def submit(
        self,
        view: dict,
        user: str,
        values: dict[str, Any],
        repeat: bool = False,
        **extra,
    ):
        """
        Fill in a modal the bot opened. Unknown fields fail the test. ``repeat`` sends
        it as Slack does when it did not hear back.
        """
        inputs = blocks_with_inputs(view["blocks"])
        unknown = set(values) - set(inputs)
        assert not unknown, f"the modal has no field {sorted(unknown)}"

        state: dict[str, dict] = {}
        for action_id, (block_id, element) in inputs.items():
            value = values.get(action_id, initial_value(element))
            if element["type"] == "button":
                continue
            if value is None and block_id_is_accessory(view["blocks"], block_id):
                # Slack leaves untouched section accessories out of the state.
                continue
            state.setdefault(block_id, {})[action_id] = element_state(element, value)

        self._submissions += not repeat
        return self._send(
            self._envelope(
                user,
                type="view_submission",
                view=view
                | {
                    "id": f"V-submit-{self._submissions}",
                    "team_id": "T0EXAMPLE",
                    "hash": "h",
                    "state": {"values": state},
                },
            )
            | extra
        )

    def submit_raw(self, callback_id: str, user: str, meta: dict[str, Any]):
        """A submission that nobody was shown a form for, as a forger would send."""
        view = {
            "type": "modal",
            "callback_id": callback_id,
            "private_metadata": json.dumps(meta),
            "blocks": [],
        }
        return self.submit(view, user, {})

    def shortcut(self, callback_id: str, user: str):
        return self._send(
            self._envelope(user, type="shortcut", callback_id=callback_id)
        )

    def event(self, event: dict[str, Any], **extra):
        return self._send(
            {
                "type": "event_callback",
                "team_id": "T0EXAMPLE",
                "api_app_id": "A0BOT",
                "event_id": f"Ev{self._sequence}",
                "authorizations": [{"team_id": "T0EXAMPLE", "user_id": "U0BOT"}],
                "event": event,
            }
            | extra
        )


def block_id_is_accessory(blocks: list[dict], block_id: str) -> bool:
    return any(b.get("block_id") == block_id and "accessory" in b for b in blocks)
