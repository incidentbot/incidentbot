"""Builds modals and reads what people filled in."""

import json
from collections.abc import Iterable
from typing import Any

from incidentbot.slack.render import Block, mrkdwn, plain

Choices = Iterable[tuple[str, str]]  # (value, label)


def option(value: str, label: str) -> Block:
    return {"text": plain(label, 75), "value": value}


def _options(options: list[Block]) -> Block:
    """Slack shows at most 100 choices in a list, but allows 100 groups of them."""
    if len(options) <= 100:
        return {"options": options}
    groups = [options[start : start + 100] for start in range(0, len(options), 100)]
    return {
        "option_groups": [
            {
                "label": plain(
                    f"{group[0]['text']['text'][:30]} to {group[-1]['text']['text'][:30]}",
                    75,
                ),
                "options": group,
            }
            for group in groups[:100]
        ]
    }


def _input(name: str, label: str, element: Block, optional: bool, hint: str | None):
    # The block carries the field's name too, so an error can point at it.
    block: Block = {
        "type": "input",
        "block_id": name,
        "label": plain(label, 2000),
        "element": element | {"action_id": name},
        "optional": optional,
    }
    if hint:
        block["hint"] = plain(hint, 2000)
    return block


def text(
    name: str,
    label: str,
    *,
    initial: str | None = None,
    placeholder: str | None = None,
    long: bool = False,
    optional: bool = False,
    limit: int | None = None,
    hint: str | None = None,
) -> Block:
    element: Block = {"type": "plain_text_input", "multiline": long}
    if initial:
        element["initial_value"] = initial[: limit or 3000]
    if placeholder:
        element["placeholder"] = plain(placeholder)
    if limit:
        element["max_length"] = min(limit, 3000)
    return _input(name, label, element, optional, hint)


def number(
    name: str, label: str, *, low: int, high: int, initial: int | None = None
) -> Block:
    element: Block = {
        "type": "number_input",
        "is_decimal_allowed": False,
        "min_value": str(low),
        "max_value": str(high),
    }
    if initial is not None:
        element["initial_value"] = str(initial)
    return _input(name, label, element, False, None)


def select(
    name: str,
    label: str,
    choices: Choices,
    *,
    initial: str | None = None,
    optional: bool = False,
    hint: str | None = None,
) -> Block:
    options = [option(v, text) for v, text in choices]
    element: Block = {"type": "static_select", **_options(options)}
    if chosen := next((o for o in options if o["value"] == initial), None):
        element["initial_option"] = chosen
    return _input(name, label, element, optional, hint)


def multi_select(
    name: str, label: str, choices: Choices, *, initial: Iterable[str] = ()
) -> Block:
    options = [option(v, text) for v, text in choices]
    element: Block = {"type": "multi_static_select", **_options(options)}
    if chosen := [o for o in options if o["value"] in set(initial)]:
        element["initial_options"] = chosen
    return _input(name, label, element, True, None)


def checks(
    name: str, label: str, choices: Choices, *, initial: Iterable[str] = ()
) -> Block:
    options = [option(v, text) for v, text in choices][:10]
    element: Block = {"type": "checkboxes", "options": options}
    if chosen := [o for o in options if o["value"] in set(initial)]:
        element["initial_options"] = chosen
    return _input(name, label, element, True, None)


def person(name: str, label: str, *, initial: str | None = None) -> Block:
    element: Block = {"type": "users_select"}
    if initial:
        element["initial_user"] = initial
    return _input(name, label, element, False, None)


def people(name: str, label: str, *, initial: Iterable[str] = ()) -> Block:
    element: Block = {"type": "multi_users_select"}
    if chosen := list(initial):
        element["initial_users"] = chosen
    return _input(name, label, element, True, None)


def channel(
    name: str,
    label: str,
    *,
    kinds: list[str],
    initial: str | None = None,
    optional: bool = True,
    hint: str | None = None,
) -> Block:
    element: Block = {
        "type": "conversations_select",
        "filter": {
            "include": kinds,
            "exclude_bot_users": True,
            "exclude_external_shared_channels": True,
        },
    }
    if initial:
        element["initial_conversation"] = initial
    return _input(name, label, element, optional, hint)


def date(name: str, label: str, *, initial: str | None = None) -> Block:
    element: Block = {"type": "datepicker"}
    if initial:
        element["initial_date"] = initial
    return _input(name, label, element, False, None)


def time(name: str, label: str, *, initial: str | None = None) -> Block:
    element: Block = {"type": "timepicker"}
    if initial:
        element["initial_time"] = initial
    return _input(name, label, element, False, None)


def words(content: str) -> Block:
    return {"type": "section", "text": mrkdwn(content)}


def modal(
    callback: str,
    title: str,
    blocks: list[Block],
    *,
    submit: str | None = "Save",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "type": "modal",
        "callback_id": callback,
        "title": plain(title, 24),
        "close": plain("Cancel" if submit else "Close", 24),
        "blocks": blocks[:100],
        "private_metadata": json.dumps(meta or {}),
    }
    if submit:
        view["submit"] = plain(submit, 24)
    return view


def _value(content: dict[str, Any]) -> Any:
    match content.get("type"):
        case "static_select" | "external_select" | "radio_buttons":
            return (content.get("selected_option") or {}).get("value")
        case "multi_static_select" | "checkboxes":
            return [o["value"] for o in content.get("selected_options") or []]
        case "users_select":
            return content.get("selected_user")
        case "multi_users_select":
            return content.get("selected_users")
        case "conversations_select":
            return content.get("selected_conversation")
        case "datepicker":
            return content.get("selected_date")
        case "timepicker":
            return content.get("selected_time")
        case _:
            value = content.get("value")
            return value.strip() if isinstance(value, str) else value


def values(view: dict[str, Any]) -> dict[str, Any]:
    """What was filled in, by field name. Fields left empty are None."""
    state = (view.get("state") or {}).get("values") or {}
    return {
        name: _value(content) or None
        for block in state.values()
        for name, content in block.items()
    }


def initial(view: dict[str, Any]) -> dict[str, list[str]]:
    """What the lists in a form held when it was opened."""
    found = {}
    for block in view.get("blocks", []):
        element = block.get("element") or {}
        found[block.get("block_id")] = element.get("initial_users") or [
            o["value"] for o in element.get("initial_options") or []
        ]
    return found


def first_input(view: dict[str, Any]) -> str | None:
    return next(
        (b["block_id"] for b in view.get("blocks", []) if b["type"] == "input"), None
    )
