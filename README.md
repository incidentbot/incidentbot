# Incident Bot

<img src="./assets/logo.png" width="250" height="250"/>

![CI](https://github.com/incidentbot/incidentbot/actions/workflows/ci.yml/badge.svg)
![version](https://img.shields.io/github/v/release/incidentbot/incidentbot)
[![codecov](https://codecov.io/gh/incidentbot/incidentbot/branch/main/graph/badge.svg)](https://codecov.io/gh/incidentbot/incidentbot)

Incident Bot keeps the shared record of your incidents in Slack or Matrix: what is wrong, how to work around it, who is on it, what has been confirmed, and what other people have been told.

> [!IMPORTANT]
> **v3 changes config, the API and the default privacy.** Existing incidents carry over. Read [Upgrading to v3](docs/upgrading-to-v3.md) first. The `latest` image stays on v2 for now.

- **Anyone can report a problem.** Your team reviews it, then opens an incident or closes the report with a reply.
- **Private by default.** Only people and groups an owner picks can see or manage incidents.
- **It asks the useful questions early:** is there a workaround, and who can view logs, release and roll back?
- **Works fully from Slack,** with slash commands, buttons and forms. There is no AI in the bot.
- **Works with AI clients too,** over MCP. They can read and take notes. Opening an incident, changing it or telling people about it waits for a person's approval.
- **Reminders, automations, roles, severities and statuses** you can change to fit your team.
- **Add-ons** for Confluence, GitLab, Jira, PagerDuty, Phare, Statuspage and Zoom, plus signed webhooks and context lookup.

## Quick start

You need Docker, and permission to add an app to your Slack workspace.

1. **Create the Slack app.** Go to [Create an app](https://api.slack.com/apps?new_app=1), choose *From a manifest*, and paste [`manifest.yaml`](manifest.yaml). Install it to your workspace.
2. **Get two tokens.**
   - *Basic Information > App-Level Tokens*: create one with the `connections:write` scope. This is `SLACK_APP_TOKEN`.
   - *OAuth & Permissions*: copy the bot token. This is `SLACK_BOT_TOKEN`.
3. **Start it.**

   ```sh
   cp .env.sample .env   # then fill in the two tokens
   docker compose up --build
   ```

4. **Open Incident Bot in Slack** and go to its *Home* tab. A workspace owner can choose *Set Up Incident Bot*, and is guided from there to a first test incident. If no workspace owner is around, set `OWNER_USER_IDS` in `.env` to your own Slack user ID and run `docker compose up -d`, which reads `.env` again. A plain restart does not.

If something does not work, ask the bot what is wrong. It names each problem and its fix:

```sh
docker compose run --rm bot python -m incidentbot check
```

The bot connects to Slack from the inside, so it needs no public address. The Compose file is for trying it out: `docker compose down` leaves its incidents behind, and the next start is empty. For production, use your own Postgres and a [pinned image version](https://github.com/incidentbot/incidentbot/pkgs/container/incidentbot).

To use Matrix instead of Slack, see [Matrix](docs/matrix.md).

## Using it

| In Slack | |
| --- | --- |
| `/incidentbot report` | Report a problem. Anyone can, also from the shortcuts menu. |
| `/incidentbot open` | Open an incident. |
| `/incidentbot this` | Everything you can do with the incident in this channel. |
| `/incidentbot help` | The other commands, such as `status`, `workaround`, `finding`, `update` and `remind`. |

React with 📌 to a message in an incident's channel to keep it in the timeline.

## Who can do what

| | Report a problem | See and manage incidents | Settings and access |
| --- | --- | --- | --- |
| Everyone in the workspace | ✓ | | |
| Managers, picked by an owner by name or Slack group | ✓ | ✓ | |
| Owners | ✓ | ✓ | ✓ |
| Guests | if an owner allows it | if picked by name | |
| People from other organizations (Slack Connect) | | | |

Security incidents, and others marked private, are only visible to owners, whoever opened them, people with a role in them, and managers who are already in the channel.

**If the owner leaves:** set `OWNER_USER_IDS` to someone else's Slack user ID and start the bot again so that it reads the change. It always grants ownership. If nobody owns the bot any more, a workspace owner can also set it up again from App Home.

## More

- [API and AI clients](docs/api-and-mcp.md)
- [Add-ons](docs/addons.md): setting them up, and writing your own
- [Matrix](docs/matrix.md)
- [Upgrading to v3](docs/upgrading-to-v3.md)
- [How v3 is designed](docs/v3-design.md)
- [`config.yaml.sample`](config.yaml.sample) and [`.env.sample`](.env.sample): every setting
- [docs.incidentbot.io](https://docs.incidentbot.io)

## Contributing

Please see [contribution guidelines](https://github.com/incidentbot/incidentbot/blob/main/CONTRIBUTING.md) before opening a pull request.

## Feedback

This application is not meant to solve every problem with regard to incident management. It was created as an open-source alternative to paid solutions.

If you encounter issues with functionality or wish to see new features, please open an issue or a feature request to let us know.
