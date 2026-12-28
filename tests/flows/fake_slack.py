"""A stand-in for the Slack Web API that records every call the bot makes."""

import copy
import json
from collections.abc import Callable
from typing import Any

from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

USERS = {
    "U0OWNER": {"name": "olive", "real_name": "Olive Owner", "is_owner": True},
    "U0ALICE": {"name": "alice", "real_name": "Alice Ash"},
    "U0BOB": {"name": "bob", "real_name": "Bob Birch"},
    "U0CAROL": {"name": "carol", "real_name": "Carol Cole"},
    "U0GUEST": {"name": "gail", "real_name": "Gail Guest", "is_restricted": True},
    "U0EXT": {"name": "ed", "real_name": "Ed External", "team_id": "T0OTHER"},
    "U0GONE": {"name": "gus", "real_name": "Gus Gone", "deleted": True},
    "U0BOT": {"name": "incidentbot", "real_name": "Incident Bot", "is_bot": True},
}


class FakeSlack:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail: dict[str, str] = {}
        self.usergroups: dict[str, dict[str, Any]] = {}
        self.users = copy.deepcopy(USERS)
        self.channels: dict[str, dict[str, Any]] = {
            "C0DIGEST": self._channel("C0DIGEST", "incidents"),
            "C0GENERAL": self._channel("C0GENERAL", "general"),
            "C0REVIEW": self._channel("C0REVIEW", "incident-review", True, ["U0BOT"]),
        }
        self._counter = 0

    @staticmethod
    def _channel(
        id: str, name: str, private: bool = False, members: list[str] | None = None
    ) -> dict[str, Any]:
        return {
            "id": id,
            "name": name,
            "is_private": private,
            "topic": {"value": ""},
            "members": members or [],
            "messages": [],
        }

    def next_id(self) -> int:
        self._counter += 1
        return self._counter

    # ── The one entry point every WebClient method goes through ───────────────

    def api_call(self, client, api_method: str, **kwargs) -> SlackResponse:
        args = self._args(kwargs)
        if api_method not in {"auth.test"}:
            self.calls.append({"method": api_method, "args": copy.deepcopy(args)})

        error = self.fail.get(api_method)
        handler: Callable | None = getattr(self, api_method.replace(".", "_"), None)
        data = {"ok": False, "error": error} if error else {"ok": True}
        if not error and handler:
            data |= handler(args) or {}

        response = SlackResponse(
            client=client,
            http_verb="POST",
            api_url=f"https://slack.test/api/{api_method}",
            req_args=kwargs,
            data=data,
            headers={},
            status_code=200,
        )
        if not data["ok"]:
            raise SlackApiError(f"{api_method} failed", response)
        return response

    @staticmethod
    def _args(kwargs: dict[str, Any]) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for key in ("params", "data", "json"):
            if isinstance(kwargs.get(key), dict):
                merged |= kwargs[key]
        for key in ("blocks", "view"):
            if isinstance(merged.get(key), str):
                merged[key] = json.loads(merged[key])
        merged.pop("token", None)
        return {k: v for k, v in merged.items() if v is not None}

    # ── Methods whose answers the bot relies on ───────────────────────────────

    def auth_test(self, args):
        return {
            "url": "https://example.slack.com/",
            "team": "Example",
            "team_id": "T0EXAMPLE",
            "user": "incidentbot",
            "user_id": "U0BOT",
            "bot_id": "B0BOT",
        }

    def chat_postMessage(self, args):
        ts = f"1700000000.{self.next_id():06d}"
        if channel := self.channels.get(args["channel"]):
            channel["messages"].append(
                {"ts": ts, "user": "U0BOT"}
                | {k: v for k, v in args.items() if k in {"text", "blocks"}}
            )
        return {"ts": ts, "channel": args["channel"]}

    def chat_update(self, args):
        return {"ts": args.get("ts")}

    def conversations_create(self, args):
        id = f"C0NEW{self.next_id():03d}"
        self.channels[id] = self._channel(
            id,
            args["name"],
            str(args.get("is_private")).lower() in {"true", "1"},
            ["U0BOT"],
        )
        return {"channel": self._public(self.channels[id])}

    def conversations_history(self, args):
        messages = self.channels[args["channel"]]["messages"]
        if oldest := args.get("oldest"):
            messages = [m for m in messages if m["ts"] == oldest]
        return {"messages": list(reversed(messages)), "has_more": False}

    def conversations_info(self, args):
        return {"channel": self._public(self.channels[args["channel"]])}

    def conversations_invite(self, args):
        self.channels[args["channel"]]["members"] += args["users"].split(",")

    def conversations_list(self, args):
        return {"channels": [self._public(c) for c in self.channels.values()]}

    def conversations_members(self, args):
        return {"members": list(self.channels[args["channel"]]["members"])}

    def conversations_open(self, args):
        return {"channel": {"id": f"D0{args['users']}"}}

    def conversations_join(self, args):
        self.channels[args["channel"]]["members"].append("U0BOT")

    def conversations_rename(self, args):
        self.channels[args["channel"]]["name"] = args["name"]

    def conversations_setTopic(self, args):
        self.channels[args["channel"]]["topic"] = {"value": args["topic"]}

    def files_getUploadURLExternal(self, args):
        return {"upload_url": "https://slack.test/upload", "file_id": "F0FILE"}

    def files_completeUploadExternal(self, args):
        return {"files": [{"id": "F0FILE"}]}

    def usergroups_list(self, args):
        return {
            "usergroups": [
                {"id": id, "handle": g["handle"], "name": g["handle"]}
                for id, g in self.usergroups.items()
            ]
        }

    def usergroups_users_list(self, args):
        return {"users": self.usergroups[args["usergroup"]]["users"]}

    def users_info(self, args):
        return {"user": self._user(args["user"])}

    def users_list(self, args):
        return {"members": [self._user(id) for id in self.users]}

    def views_open(self, args):
        return {"view": {"id": f"V{self.next_id():03d}", "hash": "h"}}

    views_push = views_open

    def views_update(self, args):
        return {"view": {"id": args.get("view_id"), "hash": "h"}}

    def _user(self, id: str) -> dict[str, Any]:
        user = self.users[id]
        return {
            "id": id,
            "team_id": "T0EXAMPLE",
            "deleted": False,
            "is_bot": False,
            "profile": {
                "real_name": user["real_name"],
                "email": f"{user['name']}@example.com",
            },
        } | user

    @staticmethod
    def _public(channel: dict[str, Any]) -> dict[str, Any]:
        shown = {k: v for k, v in channel.items() if k not in {"members", "messages"}}
        return shown | {"is_member": "U0BOT" in channel["members"]}

    # ── What tests ask about ──────────────────────────────────────────────────

    def take(self) -> list[dict[str, Any]]:
        """Return the calls made since last asked."""
        calls, self.calls = self.calls, []
        return calls
