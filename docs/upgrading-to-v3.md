# Upgrading to v3

Incidents, timelines, participants, postmortem links and tickets carry over. Config, the API and who can see incidents change.

The `latest` image stays on v2 until the maintainers move it. Choose v3 by its version.

**The web console is retired** and does not work with v3. With Helm, use version 4 of the [chart](https://github.com/incidentbot/charts), and read its README too.

## What changes for people

- **Only people you pick can see and manage incidents.** In v2 anyone could. Everyone else can report problems. There is no setting that opens incidents to everyone. For a large team, pick a Slack user group.
- **New incident channels are private,** and so are their communications channels. An owner can make ordinary ones public again under *Settings*. Existing channels stay as they are.
- **A public digest channel shows no details** unless an owner allows them.
- **Security and private incidents are never announced,** and get no automatic ticket or postmortem unless you set `include_private_incidents`.
- **On Matrix, widgets are off** until an owner sends `!incident set widgets on`.

## Before you start

Back up the database. For example:

```sh
pg_dump -Fc -h <host> -U <user> <database> > incidentbot-v2.dump
```

If v2 runs from this repository's Compose file:

```sh
docker compose exec -T db pg_dump -Fc -U incident_bot incident_bot > incidentbot-v2.dump
```

Then try the upgrade on a copy. From a checkout of v3, with Docker:

```sh
make rehearse-upgrade DUMP=incidentbot-v2.dump
```

It restores the dump into a database of its own, upgrades it, goes back to v2 and upgrades again, checks after each step that no v2 data changed, and deletes the copy. It has no internet access and only reads the dump. It does not check your config or tokens.

## Steps

1. **Stop v2.** Two versions must not run on one database.
2. **Convert the config.** This writes `config.v3.yaml` and leaves your file alone. Read the notes it prints.

   ```sh
   docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" <v3 image> \
     python -m incidentbot convert-config /work/config.yaml
   ```

   Then put it in place, and keep the old one in case you go back:

   ```sh
   mv config.yaml config.v2.yaml
   mv config.v3.yaml config.yaml
   ```

   v3 reads the file from where v2 did: `/app/config.yaml`, or `CONFIG_FILE_PATH`. With this repository's `docker-compose.yml`, uncomment the `volumes` lines of the bot. The log line at startup names the file in use.

   v3 refuses to start with a v2 config, and does so before it touches the database.
3. **Update the environment.**

   | Variable | |
   | --- | --- |
   | `SLACK_USER_TOKEN` | Remove. No longer used. |
   | `API_KEY` | Remove. Each person or automation now has a token of their own. |
   | `OWNER_USER_IDS` | Set to your Slack user ID, unless a workspace owner will set up the bot in App Home. Needed on Matrix, such as `@alice:example.com`. |
   | `SECRET_KEY` | Set to the output of `openssl rand -hex 32` if you use the API, MCP or widgets. |

4. **Update the Slack app.** Under *App Manifest*, paste the new [`manifest.yaml`](../manifest.yaml), keeping your own name and command. Reinstall the app when Slack asks.
5. **Start v3.** The image updates the database when it starts. With this repository's Compose file, run `docker compose up -d --build`, and not `docker compose down` first, because that leaves the incidents behind.
6. **Check it.** `python -m incidentbot check` names each problem and its fix.
7. **Finish setup in App Home,** or on Matrix with the [owner commands](matrix.md#commands). Choose who manages incidents and where reports go. Until you do, only owners can see incidents.

## Going back to v2

Everything v2 knew is still there, so you can return.

1. Stop v3.
2. With the v3 image, the v3 config and your settings, run `alembic downgrade eeebefcd37d6`.
3. Put the old config, environment and manifest back, and start v2.

Incidents opened in v3 stay. What only v3 records is lost: reports, proposals, access, tokens, service profiles, workarounds and whether a finding was confirmed. Or restore the backup, which loses everything since.

## Config

| v2 | v3 |
| --- | --- |
| `integrations.atlassian.jira`, `integrations.zoom` and so on | `addons.jira`, `addons.zoom` and so on |
| `matrix.access_token` | `MATRIX_ACCESS_TOKEN` in the environment. The rest of `matrix` stays as it is. |
| `api.enabled` | A switch for owners in App Home |
| `options.include_private_channels` | Gone. The bot finds private channels it is in. |
| `options.slack_items_pagination_per_page`, `options.skip_logs_for_user_agent` | Gone |
| `jobs.update_slack_cache`, `jobs.update_pagerduty_oc_data` | Gone. The bot asks when it needs to know. |
| `status_mapping: [{resolved: Done}]` | `status_mapping: [{incident_status: resolved, jira_status: Done}]` |

A misspelled or unknown setting is now an error instead of being ignored.

## API

`/api/v1` is replaced by [`/api/v3`](api-and-mcp.md). `X-Api-Key` no longer works. Websites that call the API need to be listed in `CORS_ORIGINS`.

## Images and versions

- Pushes to `main` publish `edge`. Releases publish `3.0.0`, `3.0` and `3`.
- Running from source needs Python 3.13 or newer. Client libraries for add-ons are extras: `poetry install --extras "atlassian mcp"`, or `--all-extras`.
