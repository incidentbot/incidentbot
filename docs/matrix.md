# Matrix

```sh
PLATFORM=matrix
MATRIX_HOMESERVER=https://matrix.example.com
MATRIX_USER_ID=@incidentbot:example.com
MATRIX_ACCESS_TOKEN=…
OWNER_USER_IDS=@alice:example.com
```

All but the token can also go under `matrix:` in `config.yaml`. The environment wins.

Matrix has no workspace owner to check, so `OWNER_USER_IDS` names the first owner. It is also the way back in when an owner leaves. Then run `python -m incidentbot check`.

The rules are the same as in Slack. Anyone on your homeserver can report a problem. People on other homeservers get no answer.

- Invite the bot to a room, or write to it directly. It only accepts invitations from your own homeserver.
- Encrypted rooms are not supported.
- A room stands in for a group. It has to be invite-only, with members only from your homeserver. If it stops being either, it gives nobody access.
- Archiving an incident's room makes it read-only.

## Commands

All start with `!incident`. In an incident's room, leave out its number. Elsewhere, put it first: `!incident resolve 12`. Start with `draft` to have someone else approve it.

**Everyone**

- `help`
- `report <text>`

**Managers**

- `list`, `oncall`
- `open <components> | <description> [| severity: sev2] [| private | security]`
- `enter`: be invited to an incident's room
- `status [new status]`, `severity <severity>`, `resolve`
- `details <description|components|impact> <text>`
- `workaround <text|none>`
- `contacts <logs|release|rollback> <who>`
- `join <role>`, `leave <role>`
- `note <text>`, `finding <confirmed|suspected|ruled_out> <text>`
- `update <message> [| confirmed: …] [| suspected: …] [| affected: …]`
- `remind <minutes> [repeat] <text>`, `snooze <reminder> <minutes>`, `stop <reminder>`
- `postmortem`, `postmortem sync`, `export`, `archive`
- `reports`, `accept <id> <components> [| description] [| severity: …]`, `close-report <id> <reply>`
- `proposals [id]`, `approve <id>`, `edit <id> <field> <text>`, `discard <id>`
- `service list [name]`
- `token list`, `token create <name> [| read, write, report]`, `token revoke <id>`

**Owners**

- `access list`, `access add|remove <@person:server|!room:server> [manager|owner]`
- `settings`, `set <setting> <on|off|room ID|none>`
- `service save <name> | contacts: … | logs: … | release: … | rollback: … | workarounds: … | notes: …`

## Widgets

A widget shows an incident beside its room. Set `MATRIX_WIDGET_BASE_URL` to the bot's HTTPS address, and have an owner send `!incident set widgets on`. People are signed in through their homeserver.

Another widget that someone signs in to could pass on their proof of who they are. Turn widgets on only if you trust the widgets in use on your homeserver.
