# Incident Bot v3 design

v3 makes the bot equally useful to people who work through an AI client and people who only use Slack. The bot holds the shared record, permissions, approvals, reminders and history. It contains no AI model, model key or AI cost, and every feature works without AI.

## Goals

- One set of rules, enforced in one place, whichever way a request comes in.
- Private by default, with an owner whose identity the chat platform confirms.
- Ask early for a workaround and for who can release and roll back.
- Keep confirmed facts apart from suspected ones.
- A person approves anything that opens an incident, changes its state or reaches other people.
- Existing incidents carry over.

## Core

`incidentbot/core` knows nothing about Slack, Matrix, HTTP or MCP.

| Piece | What it does |
| --- | --- |
| Actor | Who is acting: a **person**, a **client** acting for a named person, or the **system**. Also records the way in. |
| Command | A typed request keyed by incident ID, such as `OpenIncident` or `SetStatus`. |
| Policy | Maps (actor, command, incident) to allow, propose or deny. Anything not listed is denied. |
| Service | Checks policy, applies the command and writes the timeline in one transaction. |
| Event | What happened. Stored in an outbox in that same transaction. |
| Dispatcher | Delivers events to the chat platform, add-ons, automations and webhooks after the commit. |

**Save first, then notify.** Each subscriber's delivery is tracked on its own. A failure is logged, retried with backoff, and never affects the saved change or other subscribers.

**Safe retries.** A command can carry an idempotency key, stored under a unique constraint in the command's transaction. A repeat returns the first result. Reusing a key for a different request is refused. Slack submissions use the Slack view or action ID as the key. A delivery is claimed before it is sent; one interrupted midway is reported instead of being sent twice.

**New data.** Resolved time, workaround, release and rollback contacts, a revision number, and for timeline entries the kind (note, finding, status change and so on), certainty (confirmed, suspected, ruled out) and actor. Mean time to resolve uses the resolved time only.

**Reminders** move from memory to the database, so a restart no longer drops them.

## Permissions

| | Report a problem | See and manage incidents | Owner settings |
| --- | --- | --- | --- |
| Workspace member | yes | no | no |
| Manager (picked by an owner, by person or Slack group) | yes | yes | no |
| Owner | yes | yes | yes |
| Guest | off by default | only if picked by name | no |
| Slack Connect user, bot, deactivated user | no | no | no |

- Security and private incidents are limited to owners, the opener, role holders and managers already in the channel.
- Incident channels are private by default. If the digest channel is public, posts there leave out the details unless an owner allows them. Security incidents are never posted to the digest.
- Every request re-reads current access, so removing someone from a group takes effect without revoking anything.

**What an AI client may do**

| Action | Result |
| --- | --- |
| Read incidents its person can see | allowed |
| Add notes, events and suspected findings | allowed |
| Call a finding confirmed or ruled out | becomes a proposal |
| Report a problem | allowed. It only reaches the people who review reports, as a proposal would. |
| Open an incident; change status, severity or details; assign roles; record a workaround; post an update; page; create tickets or postmortems | becomes a proposal |
| Approve, edit or discard a proposal; owner settings; tokens | refused |

Every bearer token is a client, whoever holds it. Only a verified Slack or Matrix interaction counts as a person. So a client cannot approve its own proposal, even with its user's access.

**Proposals** appear in the incident channel with Approve, Edit and Discard. The proposal records who proposed, edited and approved it. It also stores the incident's revision. If the incident has changed since, approving shows what changed and asks again. People can save drafts the same way.

**First owner.** Either a user ID in `OWNER_USER_IDS`, set by whoever deploys the bot, or a Slack workspace owner who chooses "Set up Incident Bot" in App Home and is checked live with `users.info`. Nobody becomes owner by clicking first.

**Recovery.** `OWNER_USER_IDS` always grants ownership, so whoever controls the deployment can recover it. A workspace owner can also take over when no active owner is left. Matrix has no workspace owner, so it uses `OWNER_USER_IDS` with full Matrix IDs.

## Reports

Anyone eligible can run `/incidentbot report` or use App Home. They get a confirmation and see nothing else. The team sees the report in a private review channel and either opens an incident from it or closes it with a reply, which the bot sends to the reporter.

## API and MCP

Both are off until an owner turns them on, and both call the core.

- `/api/v3`: `incidents`, `incidents/{id}/timeline`, `incidents/{id}/roles`, `reports`, `proposals`, `services`, `me`. One error shape, cursor pagination, and an `Idempotency-Key` header on writes. A write that needs approval returns `202` with the proposal.
- MCP at `/mcp`, with task-shaped tools instead of one per endpoint. Together they read all that the API does, which a test checks. See [API and AI clients](api-and-mcp.md).
- Text written by people is returned in marked fields as untrusted data, with a note not to follow instructions in it.
- **Sign-in:** OAuth with PKCE, using Sign in with Slack to identify the person. This needs a public URL. Without one, a person can create a personal token from App Home. Owners can create scoped, expiring automation tokens. Tokens are stored hashed and can be revoked.
- CORS allows no origin unless one is configured. The sign-in endpoints of the MCP SDK answer any origin, which is harmless, since they use no cookies. `API_KEY` is removed, because a shared key cannot show who acted.

## Add-ons

```python
class Addon(Subscriber):
    name: str
    title: str
    Env: type[AddonEnv]            # secrets, read only when it is on
    events: frozenset[str]         # handled by on_<event>(event, incident, delivery)

    def missing(self) -> list[str]: ...       # secrets that are not set
    def check(self) -> list[Problem]: ...     # tries the connection
    def actions(self) -> list[Action]: ...    # forms and buttons, for chat, API and MCP
```

Each module has an `addon(section)` function that checks its own part of the config. [Add-ons](addons.md) shows how to write one.

Some optional abilities are separate: writing postmortems, providing a meeting link and saying who is on call. An action describes its form without any chat platform's format, so every way in can offer it. The registry imports an add-on's module only when it is enabled. Matrix is not one: it takes the place of Slack, so it has its own section in the config. Jira, Confluence, GitLab, PagerDuty, Statuspage, Phare and Zoom all move onto this, and each runs the same contract tests. Third-party client libraries become optional extras; the official image includes them all.

## Outgoing events and context lookup

Two generic add-ons. `webhooks` sends events as JSON, signed as in Standard Webhooks (HMAC-SHA256 over ID, timestamp and body), with an ID that stays the same when it is sent again. `context_lookup` asks another system for related context when an incident opens, over HTTP or by calling one tool on an MCP server. A shared-memory service needs no code here: it is a configuration of these two.

Sending is off until an owner turns it on. Security incidents and private channels are excluded unless an owner includes them. Since channels are private by default in v3, "private" here means an incident someone marked private.

## Onboarding

App Home walks an owner through: confirm ownership, choose who manages incidents, choose the digest and review channels, run the check, open a test incident. Choices are stored in the database; `config.yaml` becomes optional. `python -m incidentbot check` reports each problem with its fix.

## Migration

- One Alembic revision adds columns and tables and removes nothing. It restores the foreign keys an earlier migration dropped, without validating old rows, so nothing is lost.
- Resolved time is backfilled from the timeline entry that recorded the final status. Where there is none it stays empty, because a guess would skew the metrics.
- `python -m incidentbot convert-config` turns a v2 file into a v3 one and lists anything it could not carry over.
- v3 refuses a v2 config before it touches the database, and says how to convert it.
- **Way back:** run the tested downgrade from the v3 image, then start v2. Restoring a backup also works.

## Releases

Today every push to `main` publishes `latest`, and the Helm chart pulls `latest` on every restart. v3 would reach everyone without warning.

- Pushes to `main` publish `edge` and `sha-<commit>` only.
- Release tags publish `3.0.0`, `3.0` and `3`.
- `latest` stays on the last v2 release until a maintainer sets the repository variable `PUBLISH_LATEST` to `true`.

**Proposed tags:** go back to semver, starting with `v3.0.0-rc.1`. This release breaks config and API, and a date cannot say so.

## Tooling

- **Python 3.13 or newer**, instead of 3.15.2 or newer. CI tests the oldest and newest.
- **psycopg 3 replaces psycopg2.** The psycopg2 project advises against its binary package in production and only maintains the library. psycopg 3 is where development happens, and its binary package is supported in production and on Alpine.
- **Poetry stays.** Another tool would be faster, but not enough to justify changing every contributor's setup in this release.
- Unit tests run in parallel on SQLite. Migration and concurrency tests run on Postgres.

## What gets removed

- `incident/actions.py`, replaced by the core and a chat subscriber.
- Handlers that could never work, repeated block-building code, and unused settings such as `SLACK_USER_TOKEN`.
- `API_KEY`, `/api/v1` and open CORS.

No working integration is removed.
