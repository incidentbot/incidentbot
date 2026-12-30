"""Signs in to Atlassian, for Jira and Confluence."""

from functools import lru_cache
from math import isfinite
from re import fullmatch
from threading import Lock
from time import monotonic
from urllib.parse import urlparse
from uuid import UUID

import requests
from requests.auth import AuthBase

from atlassian.rest_client import AtlassianRestAPI

from incidentbot.addons.base import AddonEnv


class AtlassianOAuth(AuthBase):
    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = Lock()

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        url = urlparse(request.url)
        if url.scheme != "https" or url.netloc != "api.atlassian.com":
            raise ValueError("Atlassian OAuth requires the API gateway")

        with self._lock:
            now = monotonic()
            if self._token is None or now >= self._expires_at:
                try:
                    response = requests.post(
                        "https://auth.atlassian.com/oauth/token",
                        data={
                            "grant_type": "client_credentials",
                            "client_id": self.client_id,
                            "client_secret": self.client_secret,
                        },
                        timeout=10,
                        allow_redirects=False,
                    )
                    if response.status_code != 200:
                        raise RuntimeError(
                            f"Atlassian OAuth token request failed (HTTP {response.status_code})"
                        )
                    payload = response.json()
                except (requests.RequestException, ValueError):
                    raise RuntimeError(
                        "Unable to obtain Atlassian OAuth access token"
                    ) from None

                token = (
                    payload.get("access_token") if isinstance(payload, dict) else None
                )
                expires = (
                    payload.get("expires_in") if isinstance(payload, dict) else None
                )
                token_type = (
                    payload.get("token_type") if isinstance(payload, dict) else None
                )
                if (
                    not isinstance(token, str)
                    or not fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
                    or not isinstance(token_type, str)
                    or token_type.lower() != "bearer"
                    or isinstance(expires, bool)
                    or not isinstance(expires, (int, float))
                    or not isfinite(expires)
                    or expires <= 0
                ):
                    raise RuntimeError("Invalid Atlassian OAuth token response")

                self._token = token
                self._expires_at = now + expires - min(30, expires / 10)
            request.headers["Authorization"] = f"Bearer {self._token}"
        return request


@lru_cache(maxsize=1)
def _oauth_auth(client_id: str, client_secret: str) -> AtlassianOAuth:
    return AtlassianOAuth(client_id, client_secret)


class AtlassianEnv(AddonEnv):
    ATLASSIAN_API_URL: str | None = None
    ATLASSIAN_API_USERNAME: str | None = None
    ATLASSIAN_API_TOKEN: str | None = None
    ATLASSIAN_CLOUD_ID: UUID | None = None
    ATLASSIAN_CLIENT_ID: str | None = None
    ATLASSIAN_CLIENT_SECRET: str | None = None

    def missing(self) -> list[str]:
        needed = ["ATLASSIAN_API_URL"]
        if self.ATLASSIAN_CLIENT_ID or self.ATLASSIAN_CLIENT_SECRET:
            needed += [
                "ATLASSIAN_CLIENT_ID",
                "ATLASSIAN_CLIENT_SECRET",
                "ATLASSIAN_CLOUD_ID",
            ]
        else:
            needed += ["ATLASSIAN_API_USERNAME", "ATLASSIAN_API_TOKEN"]
        return [name for name in needed if not getattr(self, name)]

    @property
    def site(self) -> str:
        """Where people read it, without the /wiki some set for Confluence."""
        return self.ATLASSIAN_API_URL.rstrip("/").removesuffix("/wiki")

    def client(self, product: str, path: str = "") -> AtlassianRestAPI:
        """
        The plain client. The product classes choose an implementation from the URL,
        and the one for the API gateway lacks some of what is used here.
        """
        base = (
            f"https://api.atlassian.com/ex/{product}/{self.ATLASSIAN_CLOUD_ID}"
            if self.ATLASSIAN_CLOUD_ID
            else self.site
        )
        if self.ATLASSIAN_CLIENT_ID:
            session = requests.Session()
            session.auth = _oauth_auth(
                self.ATLASSIAN_CLIENT_ID, self.ATLASSIAN_CLIENT_SECRET
            )
            auth = {"session": session}
        else:
            auth = {
                "username": self.ATLASSIAN_API_USERNAME,
                "password": self.ATLASSIAN_API_TOKEN,
            }
        return AtlassianRestAPI(url=base + path, cloud=True, **auth)
