# Add-ons

An add-on connects Incident Bot to another service. (To run the bot on Matrix instead of Slack, see [Matrix](matrix.md).) Turn it on in `config.yaml` and put its secrets in the environment:

```yaml
addons:
  jira:
    enabled: true
    project: OPS
```

An add-on that is off loads nothing and needs nothing. One that fails never holds up an incident: the change is saved first, and the add-on retries by itself. `python -m incidentbot check` tries the connection of each one.

[`config.yaml.sample`](../config.yaml.sample) lists every setting.

| Add-on | What it does | Environment |
| --- | --- | --- |
| `confluence` | Writes postmortems from a template | `ATLASSIAN_…`, see below |
| `context_lookup` | Shows what a knowledge base knows when an incident opens | `CONTEXT_LOOKUP_TOKEN` |
| `gitlab` | Creates issues, keeps them in step, writes postmortems | `GITLAB_URL`, `GITLAB_API_TOKEN` (scope `api`) |
| `jira` | Creates issues and moves them along | `ATLASSIAN_…`, see below |
| `pagerduty` | Pages teams, shows who is on call, and resolves the page with the incident | `PAGERDUTY_API_TOKEN`, `PAGERDUTY_API_USERNAME` (email address) |
| `phare` | Manages Phare Uptime incidents | `PHARE_API_KEY`, and `PHARE_PROJECT_ID` for an organization's key |
| `statuspage` | Manages Statuspage incidents | `STATUSPAGE_API_KEY`, `STATUSPAGE_PAGE_ID` |
| `webhooks` | Sends signed events to your own systems | `WEBHOOK_SECRET` |
| `zoom` | Creates a meeting for each incident | `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET` |

`permissions.groups` limits an add-on that has buttons to some Slack groups. Leave it out to let everyone who manages incidents use it.

**Private and security incidents** get no automatic issue or postmortem, because the other service may show it to more people. Set `include_private_incidents: true` to change that. People can still ask for one with a button.

## Jira and Confluence

Set `ATLASSIAN_API_URL` to your site, such as `https://example.atlassian.net`. Then use one of these:

- **An account:** `ATLASSIAN_API_USERNAME` and `ATLASSIAN_API_TOKEN`. For a token with scopes, also set `ATLASSIAN_CLOUD_ID`, found at `https://<site>.atlassian.net/_edge/tenant_info`.
- **A service account's OAuth client:** `ATLASSIAN_CLIENT_ID`, `ATLASSIAN_CLIENT_SECRET` and `ATLASSIAN_CLOUD_ID`. This wins if both are set. The bot gets and renews access tokens itself. See [Atlassian's guide](https://support.atlassian.com/user-management/docs/create-oauth-2-0-credential-for-service-accounts/). To change scopes, create a new credential, replace both values, restart, and only then revoke the old one.

Confluence needs `read:space:confluence`, `read:page:confluence` and `write:page:confluence`, plus permission to read templates and add attachments. The account must be able to see the project or space.

A Confluence template can use these tags, each replaced once:

`!ib-inject-description`, `!ib-inject-components`, `!ib-inject-impact`, `!ib-inject-severity`, `!ib-inject-workaround`, `!ib-inject-duration`, `!ib-inject-created-at`, `!ib-inject-updated-at`, `!ib-inject-participants`, `!ib-inject-confirmed`, `!ib-inject-suspected`, `!ib-inject-timeline`

## Webhooks

Two switches: the endpoints in the config, and *Settings* in App Home, where an owner turns sending on. Private incidents and security incidents are left out unless an owner includes each kind.

```json
{
  "type": "incident.status_changed",
  "timestamp": "2026-01-01T12:00:00+00:00",
  "actor": {"kind": "person", "user_id": "U0ALICE", "name": "Alice Ash"},
  "data": {
    "incident": {"id": 12, "slug": "inc-12", "status": "resolved"},
    "change": {"from": "monitoring", "to": "resolved", "final": true}
  }
}
```

`incident` has the same fields as in the API, as they are when the event is sent. Every request carries the `webhook-id`, `webhook-timestamp` and `webhook-signature` headers of [Standard Webhooks](https://www.standardwebhooks.com), so you can check it with one of their libraries. Without a `whsec_` prefix, the secret is used as it is written. A failed request is sent again for about 35 minutes with the same `webhook-id`, so ignore an ID you already have. Redirects are not followed.

## Context lookup

When an incident opens, the bot sends its description to a service you choose, and posts what comes back as *possibly related, not checked*. It is off until an owner turns it on. Private and security incidents are never sent.

- `type: http` sends `POST {"query": "…", "limit": 3}` with the token as a bearer token, and expects `{"results": [{"title", "url", "text", "date"}]}`.
- `type: mcp` calls one tool on an MCP server. Name it in `tool`. If its search argument is not called `query`, set `query_argument`. `arguments` adds fixed ones.

The token decides what can turn up in an incident channel. Use one that only sees what everyone who manages incidents may see.

## Writing your own

Put a module in `incidentbot/addons`, name it in `registry.MODULES`, and add sample settings to `tests/addons/samples.py`. The shared tests then check it like all the others.

```python
from incidentbot.addons.base import Addon, AddonConfig, AddonEnv, Problem, calling


class Config(AddonConfig):  # its section in the config
    room: str


class Env(AddonEnv):  # its secrets
    CHIME_TOKEN: str | None = None


class Chime(Addon):
    name = "chime"
    title = "Chime"
    Env = Env
    events = frozenset({"incident.ready"})

    def missing(self) -> list[str]:
        return [] if self.env.CHIME_TOKEN else ["CHIME_TOKEN"]

    def check(self) -> list[Problem]:
        return []  # try the connection here

    def on_incident_ready(self, event, incident, delivery) -> None:
        delivery.step("ring", lambda: self._ring(incident.slug))

    def _ring(self, name: str) -> None:
        with calling(self.title, creates=True):
            ...


def addon(section: dict) -> Chime:
    return Chime(Config(**section))
```

- `delivery.step` runs a call once, even when the rest is retried. Its result has to fit in JSON.
- `calling` sorts errors into those worth another try and those not. With `creates=True`, a request that may have gone through is not repeated.
- `actions()` offers buttons with a form. They work the same from chat, the API and MCP.
- An `on_call()` method answers who is on call, and `meeting_link(name)` creates a meeting for each incident.
- Decide what to do about private incidents with `is_private(incident)`.
- Pass text that people wrote through `esc` before posting it.
