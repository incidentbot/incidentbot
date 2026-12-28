"""Asks Slack who people are. The core decides what that allows."""

from slack_sdk.errors import SlackApiError

from incidentbot.core.directory import Person
from incidentbot.cache import Cache
from incidentbot.slack.client import client, error_code, identity, pages


class SlackDirectory:
    def __init__(self) -> None:
        # Short, so that leaving a group or the company takes effect within a minute.
        self._people = Cache(60)
        self._groups = Cache(60)
        self._channels = Cache(30)

    def person(self, user_id: str, *, fresh: bool = False) -> Person | None:
        return self._people.get(user_id, lambda: self._load(user_id), fresh)

    @staticmethod
    def _load(user_id: str) -> Person | None:
        try:
            user = client.users_info(user=user_id)["user"]
        except SlackApiError as error:
            if error_code(error) in {"user_not_found", "user_not_visible"}:
                return None
            raise
        ours = identity()["team_id"]
        teams = {user.get("team_id")}
        teams |= set((user.get("enterprise_user") or {}).get("teams") or [])
        profile = user.get("profile") or {}
        name = profile.get("real_name") or user.get("real_name") or user.get("name")
        return Person(
            id=user_id,
            name=name or user_id,
            is_guest=bool(user.get("is_restricted") or user.get("is_ultra_restricted")),
            is_external=bool(user.get("is_stranger")) or ours not in teams,
            is_bot=bool(user.get("is_bot")) or user_id == "USLACKBOT",
            is_deactivated=bool(user.get("deleted")),
            is_workspace_owner=bool(
                user.get("is_owner") or user.get("is_primary_owner")
            ),
        )

    def group_members(self, group_id: str) -> frozenset[str]:
        return self._groups.get(
            group_id,
            lambda: frozenset(
                client.usergroups_users_list(usergroup=group_id).get("users") or []
            ),
        )

    def channel_members(self, channel_id: str) -> frozenset[str]:
        return self._channels.get(
            channel_id,
            lambda: frozenset(
                pages(
                    client.conversations_members,
                    "members",
                    channel=channel_id,
                    limit=1000,
                )
            ),
        )

    def name(self, user_id: str) -> str:
        """For showing only, so a failed lookup is not worth stopping for."""
        try:
            person = self.person(user_id)
        except Exception:
            return user_id
        return person.name if person else user_id
