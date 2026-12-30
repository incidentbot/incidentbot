"""Creates a Zoom meeting for each incident."""

import requests

from incidentbot.addons.base import TIMEOUT, Addon, AddonConfig, AddonEnv, Problem
from incidentbot.addons.base import calling


class Env(AddonEnv):
    ZOOM_ACCOUNT_ID: str | None = None
    ZOOM_CLIENT_ID: str | None = None
    ZOOM_CLIENT_SECRET: str | None = None


class Zoom(Addon):
    name = "zoom"
    title = "Zoom"
    Env = Env

    def missing(self) -> list[str]:
        return [name for name, value in self.env if not value]

    def _token(self) -> str:
        with calling(self.title):
            answer = requests.post(
                "https://zoom.us/oauth/token",
                auth=(self.env.ZOOM_CLIENT_ID, self.env.ZOOM_CLIENT_SECRET),
                params={
                    "grant_type": "account_credentials",
                    "account_id": self.env.ZOOM_ACCOUNT_ID,
                },
                timeout=TIMEOUT,
            )
            answer.raise_for_status()
            return answer.json()["access_token"]

    def check(self) -> list[Problem]:
        try:
            self._token()
        except Exception as error:
            return [
                Problem(
                    f"Could not sign in to Zoom: {error}",
                    "Check the ZOOM_ variables against your Server-to-Server OAuth app.",
                )
            ]
        return []

    def meeting_link(self, topic: str) -> str:
        token = self._token()
        with calling(self.title, creates=True):
            answer = requests.post(
                "https://api.zoom.us/v2/users/me/meetings",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "agenda": topic,
                    "default_password": True,
                    "settings": {
                        "audio": "voip",
                        "host_video": False,
                        "jbh_time": 0,
                        "join_before_host": True,
                        "meeting_authentication": True,
                        "mute_upon_entry": True,
                        "participant_video": True,
                        "use_pmi": False,
                        "waiting_room": False,
                    },
                    "topic": topic,
                    "type": 2,
                },
                timeout=TIMEOUT,
            )
            answer.raise_for_status()
            return answer.json()["join_url"]


def addon(section: dict) -> Zoom:
    return Zoom(AddonConfig(**section))
